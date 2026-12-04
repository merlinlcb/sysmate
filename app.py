"""SysMate -- local-AI Linux maintenance console.

Binds to 127.0.0.1 only. Serves the UI, the health dashboard, and the
streaming agent endpoint.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.parse
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import agent
import mate_setup
import model_setup
import runner
import tools

HERE = Path(__file__).parent
STATIC = HERE / "static"
# 'auto' = GPU lane normally, CPU lane while a game runs or game mode is on (agent.resolve_lane)
DEFAULT_MODEL = os.environ.get("SYSMATE_MODEL", "auto")

app = FastAPI(title="SysMate", docs_url=None, redoc_url=None)
SESSION = agent.Session()
STATE = {"model": DEFAULT_MODEL, "auto_approve": False}
# One conversation, so two browser tabs must not interleave into its history.
TURN_LOCK = asyncio.Lock()


# --------------------------------------------------------------------------
# dashboard
# --------------------------------------------------------------------------

def card(cid, title, value, status="ok", detail=""):
    return {"id": cid, "title": title, "value": value, "status": status, "detail": detail}


async def _deployment_card():
    # this JSON runs to ~270 KB because of base-commit-meta, so it needs a raised cap
    r = await runner.run(["rpm-ostree", "status", "--json"], timeout=30, cap=4_000_000)
    if not r.ok:
        return card("deploy", "Deployment", "unavailable", "info", r.output[:200])
    try:
        deployments = json.loads(r.output)["deployments"]
    except (ValueError, KeyError):
        return card("deploy", "Deployment", "unparseable", "info", r.output[:200])

    booted = next((d for d in deployments if d.get("booted")), deployments[0] if deployments else {})
    staged = next((d for d in deployments if d.get("staged")), None)
    version = booted.get("version") or (booted.get("checksum") or "")[:12]
    layered = booted.get("packages") or []
    detail = f"{len(deployments)} deployments on disk"
    if layered:
        detail += f" | {len(layered)} layered: " + ", ".join(sorted(layered)[:6])
    if staged:
        return card("deploy", "Deployment", f"{version} -> {staged.get('version','staged')}",
                    "warn", "A newer image is STAGED. Reboot to activate it. " + detail)
    return card("deploy", "Deployment", version, "ok", detail)


async def _updates_card():
    r = await runner.run(["rpm-ostree", "upgrade", "--check"], timeout=180)
    out = r.output.lower()
    if "no upgrade available" in out or "no updates available" in out:
        return card("updates", "Image updates", "up to date", "ok", "rpm-ostree upgrade --check")
    if r.ok or "availableupdate" in out.replace(" ", ""):
        first = next((ln for ln in r.output.splitlines() if "Version:" in ln), "")
        return card("updates", "Image updates", "available", "warn",
                    first.strip() or "A newer Bazzite image is available.")
    return card("updates", "Image updates", "unknown", "info", r.output[:200])


async def _flatpak_card():
    r = await runner.run(["flatpak", "remote-ls", "--updates"], timeout=120)
    lines = [ln for ln in r.output.splitlines() if ln.strip()]
    if not r.ok:
        return card("flatpak", "Flatpak updates", "unknown", "info", r.output[:200])
    if not lines:
        return card("flatpak", "Flatpak updates", "up to date", "ok")
    names = [ln.split("\t")[0] for ln in lines[:8]]
    return card("flatpak", "Flatpak updates", f"{len(lines)} available", "warn", ", ".join(names))


async def _failed_card():
    sysr, usr = await asyncio.gather(
        runner.run(["systemctl", "--failed", "--no-legend", "--plain", "--no-pager"], timeout=30),
        runner.run(["systemctl", "--user", "--failed", "--no-legend", "--plain", "--no-pager"], timeout=30),
    )
    units = []
    for res, scope in ((sysr, "system"), (usr, "user")):
        for ln in res.output.splitlines():
            name = ln.split()[0] if ln.split() else ""
            if name.endswith((".service", ".mount", ".timer", ".socket", ".target", ".path")):
                units.append(f"{name} ({scope})")
    if not units:
        return card("failed", "Failed units", "none", "ok")
    status = "crit" if len(units) > 3 else "warn"
    return card("failed", "Failed units", str(len(units)), status, "; ".join(units[:8]))


async def _storage_card():
    # On an ostree system / is a read-only composefs overlay that always reports
    # 100%. Reporting that as critical would cry wolf every refresh, so only
    # writable filesystems count toward the verdict.
    r = await runner.run(
        ["sh", "-c",
         "df -PT -x tmpfs -x devtmpfs -x efivarfs | tail -n +2 | while read -r src fs a b c pct mnt; do "
         "  ro=rw; findmnt -no OPTIONS \"$mnt\" 2>/dev/null | grep -qE '(^|,)ro(,|$)' && ro=ro; "
         "  echo \"$mnt $pct $ro $fs\"; done"],
        timeout=45)
    worst, worst_pct, rows = "", 0, []
    for ln in r.output.splitlines():
        f = ln.split()
        if len(f) < 4:
            continue
        mnt, pct_s, ro = f[0], f[1], f[2]
        try:
            pct = int(pct_s.rstrip("%"))
        except ValueError:
            continue
        rows.append(f"{mnt} {pct}%" + (" (ro)" if ro == "ro" else ""))
        if ro == "rw" and pct > worst_pct:
            worst_pct, worst = pct, f"{mnt} {pct}% full"
    status = "crit" if worst_pct >= 90 else "warn" if worst_pct >= 80 else "ok"
    return card("storage", "Filesystems", worst or "n/a", status, "  ".join(rows[:12]))


async def _memory_card():
    r = await runner.run(["sh", "-c", "free -m | awk '/^Mem:/{print $2, $3, $7}'; uptime"], timeout=20)
    lines = r.output.splitlines()
    try:
        total, used, avail = (int(x) for x in lines[0].split())
        pct = round(used / total * 100)
        status = "crit" if pct >= 92 else "warn" if pct >= 80 else "ok"
        load = lines[-1].split("load average:")[-1].strip() if len(lines) > 1 else ""
        return card("memory", "Memory", f"{used//1024}/{total//1024} GiB ({pct}%)", status,
                    f"{avail//1024} GiB available | load {load}")
    except (IndexError, ValueError, ZeroDivisionError):
        return card("memory", "Memory", "unknown", "info", r.output[:120])


async def _errors_card():
    r = await runner.run(
        ["sh", "-c", "journalctl -p err -b --no-pager -q 2>/dev/null | wc -l"], timeout=60)
    try:
        n = int(r.output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return card("errors", "Boot errors", "unknown", "info")
    status = "crit" if n > 200 else "warn" if n > 0 else "ok"
    return card("errors", "Boot errors", f"{n} since boot", status,
                "journalctl -p err -b" if n else "clean boot")


async def _temp_card():
    r = await runner.run(["sh", "-c",
                          "sensors -u 2>/dev/null | grep -E '^\\s*temp[0-9]+_input' "
                          "| awk '{print $2}' | sort -rn | head -1"],
                         timeout=20)
    try:
        peak = float(r.output.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return card("temp", "Peak temperature", "n/a", "info", "lm_sensors not reporting")
    status = "crit" if peak >= 90 else "warn" if peak >= 80 else "ok"
    return card("temp", "Peak temperature", f"{peak:.0f} °C", status, "hottest sensor on the board")


async def _ai_card():
    r = await runner.run(["sh", "-c",
                          "systemctl --user is-active ollama ollama-cpu strata 2>/dev/null | tr '\\n' ' '"],
                         timeout=20)
    states = r.output.split()
    labels = ["ollama (GPU)", "ollama-cpu", "strata"]
    pairs = [f"{n}={s}" for n, s in zip(labels, states)]
    gpu = len(states) > 0 and states[0] == "active"
    cpu = len(states) > 1 and states[1] == "active"
    value = "GPU + CPU lanes" if gpu and cpu else "CPU lane only (game mode)" if cpu else \
            "GPU lane only" if gpu else "no model lane"
    return card("ai", "Local AI stack", value,
                "ok" if cpu else "warn" if gpu else "crit", "  ".join(pairs))


DASHBOARD_CHECKS = [_deployment_card, _failed_card, _storage_card, _memory_card,
                    _errors_card, _updates_card, _flatpak_card, _temp_card, _ai_card]


@app.get("/api/dashboard")
async def dashboard():
    results = await asyncio.gather(*(c() for c in DASHBOARD_CHECKS), return_exceptions=True)
    cards = []
    for chk, res in zip(DASHBOARD_CHECKS, results):
        if isinstance(res, BaseException):
            cards.append(card(chk.__name__, chk.__name__.strip("_"), "check failed",
                              "info", f"{type(res).__name__}: {res}"))
        else:
            cards.append(res)
    return {"cards": cards, "generated": time.time()}


# --------------------------------------------------------------------------
# state, sudo, tools
# --------------------------------------------------------------------------

@app.get("/api/state")
async def state():
    return {
        "model": STATE["model"],
        "models": await agent.list_models(),
        "auto_approve": STATE["auto_approve"],
        "sudo_unlocked": runner.VAULT.unlocked,
        "sudo_since": runner.VAULT.unlocked_at,
        "tool_count": len(tools.REGISTRY),
        "turns": sum(1 for m in SESSION.messages if m.get("role") == "user"),
    }


@app.post("/api/model")
async def set_model(body: dict = Body(...)):
    name = str(body.get("model", "")).strip()
    if not name:
        raise HTTPException(400, "model is required")
    STATE["model"] = name
    return {"model": name}


@app.post("/api/auto_approve")
async def set_auto(body: dict = Body(...)):
    STATE["auto_approve"] = bool(body.get("enabled"))
    return {"auto_approve": STATE["auto_approve"]}


@app.post("/api/sudo/unlock")
async def sudo_unlock(body: dict = Body(...)):
    ok, msg = await runner.VAULT.unlock(str(body.get("password", "")))
    if not ok:
        raise HTTPException(401, msg)
    return {"unlocked": True}


@app.post("/api/sudo/lock")
async def sudo_lock():
    runner.VAULT.lock()
    return {"unlocked": False}


@app.get("/api/tools")
async def tool_catalogue():
    return {"tools": tools.catalogue()}


@app.post("/api/reset")
async def reset():
    SESSION.reset()
    return {"ok": True}


@app.get("/api/history")
async def history():
    out = []
    for m in SESSION.messages:
        if m.get("role") == "user":
            out.append({"role": "user", "text": m["content"]})
        elif m.get("role") == "assistant" and (m.get("content") or "").strip():
            out.append({"role": "assistant", "text": m["content"]})
    return {"messages": out}


@app.post("/api/approve")
async def approve(body: dict = Body(...)):
    approval_id = str(body.get("id", ""))
    if not agent.resolve(approval_id, bool(body.get("approved")), str(body.get("note", ""))[:500]):
        raise HTTPException(404, "no pending approval with that id (it may have timed out)")
    return {"ok": True}


@app.post("/api/chat")
async def chat(body: dict = Body(...)):
    text = str(body.get("message", "")).strip()
    if not text:
        raise HTTPException(400, "message is required")

    if TURN_LOCK.locked():
        raise HTTPException(409, "A turn is already in progress in another tab. "
                                 "Wait for it to finish, or press Stop there.")

    async def stream():
        async with TURN_LOCK:
            yield agent.sse({"type": "start", "model": STATE["model"]})
            async for frame in SESSION.turn(text, STATE["model"], STATE["auto_approve"]):
                yield frame

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------
# setup (mail accounts, Outlook sign-in, calendar, Paperclip) for Mate Browser
# --------------------------------------------------------------------------
# Same functions as the mate-setup CLI. Secrets arrive in POST bodies from this
# machine only, are written by mate_setup with mode 600, and never come back out:
# no endpoint returns them and request bodies are never logged or echoed in errors.

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
SETUP_LOCK = asyncio.Lock()
OUTLOOK: dict[str, "mate_setup.OutlookLogin"] = {}


def _setup_guard(request: Request):
    """Localhost only, and not reachable from web pages (DNS rebinding / cross-site posts)."""
    client = request.client.host if request.client else ""
    host_hdr = request.headers.get("host", "")
    try:
        host_name = urllib.parse.urlsplit("//" + host_hdr).hostname or ""
    except ValueError:
        host_name = ""
    if client not in _LOOPBACK or host_name not in _LOOPBACK:
        raise HTTPException(403, "setup is only available from this computer")
    origin = request.headers.get("origin")
    if origin and origin != f"http://{host_hdr}":
        raise HTTPException(403, "setup can't be called from a web page")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403, "setup can't be called from a web page")


async def _setup_body(request: Request) -> dict:
    _setup_guard(request)
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise HTTPException(415, "send JSON")
    try:
        body = json.loads(await request.body() or b"{}")
    except ValueError:
        raise HTTPException(400, "body is not valid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    return body


def _last_line(text):
    """A traceback's useful line is its last one."""
    lines = [ln.strip() for ln in (text or "").strip().splitlines()
             if ln.strip() and not ln.strip().startswith("For more information")]
    return lines[-1][:400] if lines else ""


def _s(body, key, limit=500):
    v = body.get(key)
    return v[:limit] if isinstance(v, str) else ""


async def _setup_call(fn, *args, **kw):
    try:
        return await asyncio.to_thread(fn, *args, **kw)
    except mate_setup.SetupError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/api/setup/status")
async def setup_status(request: Request):
    _setup_guard(request)
    accounts = await asyncio.to_thread(mate_setup.list_accounts)
    for a in accounts:
        if a["name"] in OUTLOOK:
            a["login"] = OUTLOOK[a["name"]].status()
    return {
        "accounts": accounts,
        "providers": [{"id": p, "help": mate_setup.provider_help(p)} for p in mate_setup.PROVIDERS],
        "outlook_client_id": await asyncio.to_thread(mate_setup.previous_client_id),
        "calendar": {**await asyncio.to_thread(mate_setup.calendar_status),
                     "help": mate_setup.CAL_HELP, "default_url": mate_setup.DEFAULT_CAL_URL},
        "paperclip": {**mate_setup.paperclip_status(), "help": mate_setup.PAPERCLIP_HELP},
    }


@app.post("/api/setup/mail")
async def setup_mail_add(request: Request):
    b = await _setup_body(request)
    provider = _s(b, "provider", 20)
    async with SETUP_LOCK:
        acct = await _setup_call(mate_setup.add_account, provider, _s(b, "user", 200), _s(b, "name", 60),
                                 password=_s(b, "password", 4096), imap=_s(b, "imap", 260),
                                 smtp=_s(b, "smtp", 260), client_id=_s(b, "client_id", 60), strict=True)
    if provider == "outlook":
        return {"account": acct, "next": "outlook-login"}
    ok, detail = await asyncio.to_thread(mate_setup.test_account, acct["name"])
    return {"account": acct, "test": {"ok": ok, "detail": detail}}


@app.post("/api/setup/mail/remove")
async def setup_mail_remove(request: Request):
    name = _s(await _setup_body(request), "name", 60)
    if name in OUTLOOK:
        OUTLOOK.pop(name).cancel()
    async with SETUP_LOCK:
        if not await asyncio.to_thread(mate_setup.remove_account, name):
            raise HTTPException(404, f"no account named {name!r}")
    return {"ok": True}


@app.post("/api/setup/mail/test")
async def setup_mail_test(request: Request):
    name = _s(await _setup_body(request), "name", 60)
    if not any(a["name"] == name for a in mate_setup.list_accounts()):
        raise HTTPException(404, f"no account named {name!r}")
    ok, detail = await asyncio.to_thread(mate_setup.test_account, name)
    return {"ok": ok, "detail": detail}


@app.post("/api/setup/outlook/start")
async def setup_outlook_start(request: Request):
    name = _s(await _setup_body(request), "name", 60)
    acct = next((a for a in mate_setup.list_accounts() if a["name"] == name), None)
    if not acct or acct["provider"] != "outlook":
        raise HTTPException(404, f"no Outlook account named {name!r}")
    if name in OUTLOOK:
        OUTLOOK.pop(name).cancel()
    login = mate_setup.OutlookLogin(name)
    OUTLOOK[name] = login
    await asyncio.to_thread(login.start)
    return login.status()


@app.get("/api/setup/outlook/{name}")
async def setup_outlook_status(name: str, request: Request):
    _setup_guard(request)
    if name not in OUTLOOK:
        raise HTTPException(404, "no sign-in in progress for that account")
    return OUTLOOK[name].status()


@app.post("/api/setup/outlook/cancel")
async def setup_outlook_cancel(request: Request):
    name = _s(await _setup_body(request), "name", 60)
    if name in OUTLOOK:
        OUTLOOK.pop(name).cancel()
    return {"ok": True}


@app.post("/api/setup/calendar")
async def setup_calendar(request: Request):
    b = await _setup_body(request)
    url = await _setup_call(mate_setup.normalize_dav_url, _s(b, "url", 300) or mate_setup.DEFAULT_CAL_URL)
    async with SETUP_LOCK:
        await _setup_call(mate_setup.calendar_connect, _s(b, "user", 100), _s(b, "password", 4096),
                          url=url, strict=True)
    return await setup_calendar_list(request)


@app.get("/api/setup/calendar/list")
async def setup_calendar_list(request: Request):
    _setup_guard(request)
    if not mate_setup.calendar_status()["configured"]:
        raise HTTPException(409, "connect the calendar first")
    ok, out, cals = await asyncio.to_thread(mate_setup.calendar_list)
    return {"ok": ok, "calendars": [{"slug": s, "label": l} for s, l in cals],
            "detail": "" if ok else _last_line(out), "status": mate_setup.calendar_status()}


@app.post("/api/setup/calendar/choose")
async def setup_calendar_choose(request: Request):
    b = await _setup_body(request)
    read = b.get("read") if isinstance(b.get("read"), list) else []
    if not mate_setup.calendar_status()["configured"]:
        raise HTTPException(409, "connect the calendar first")
    async with SETUP_LOCK:
        conf = await _setup_call(mate_setup.calendar_choose, [str(x)[:100] for x in read[:50]],
                                 _s(b, "write", 100), strict=True)
    return {"calendars": conf["calendars"], "write_calendar": conf["write_calendar"]}


@app.post("/api/setup/paperclip")
async def setup_paperclip(request: Request):
    key = _s(await _setup_body(request), "key", 4096)
    async with SETUP_LOCK:
        await _setup_call(mate_setup.paperclip_save, key)
    ok, detail = await asyncio.to_thread(mate_setup.paperclip_test)
    return {"ok": ok, "detail": detail[-600:]}


@app.post("/api/setup/paperclip/remove")
async def setup_paperclip_remove(request: Request):
    await _setup_body(request)
    await asyncio.to_thread(mate_setup.paperclip_remove)
    return {"ok": True}


@app.post("/api/setup/test")
async def setup_test_all(request: Request):
    """'Test everything': every mail account, the calendar and Paperclip, in parallel."""
    await _setup_body(request)
    names = [a["name"] for a in await asyncio.to_thread(mate_setup.list_accounts)]
    jobs = [("mail", n, asyncio.to_thread(mate_setup.test_account, n)) for n in names]
    if mate_setup.calendar_status()["configured"]:
        jobs.append(("calendar", "calendar", asyncio.to_thread(mate_setup.calendar_test)))
    if mate_setup.paperclip_status()["configured"]:
        jobs.append(("paperclip", "paperclip", asyncio.to_thread(mate_setup.paperclip_test)))
    done = await asyncio.gather(*(j[2] for j in jobs), return_exceptions=True)
    results = []
    for (kind, name, _), res in zip(jobs, done):
        ok, detail = (False, f"{type(res).__name__}: {res}") if isinstance(res, BaseException) else res
        detail = (detail.strip().splitlines() or [""])[0][:300] if ok else _last_line(detail)
        results.append({"kind": kind, "name": name, "ok": ok, "detail": detail})
    return {"results": results}


# --------------------------------------------------------------------------
# models + serving, for Mate Browser's wizard and picker (mate://welcome, mate://models)
# --------------------------------------------------------------------------
# Same guard as /api/setup/*: this computer only, not callable from web pages. A self-test
# loads a model, so it takes the turn lock (409 while mate is answering) and model_setup
# refuses it whenever the one-heavy-model rule says no.

async def _models_call(coro):
    try:
        return await coro
    except model_setup.SetupError as e:
        raise HTTPException(400, str(e)) from None


async def _models_thread(fn, *args, **kw):
    return await _models_call(asyncio.to_thread(fn, *args, **kw))


@app.get("/api/models/status")
async def models_status(request: Request):
    _setup_guard(request)
    return await model_setup.status(STATE["model"])


@app.post("/api/models/prefs")
async def models_prefs(request: Request):
    body = await _setup_body(request)
    kw = {k: _s(body, k, 200) for k in ("gpu_model", "cpu_model") if isinstance(body.get(k), str)}
    if not kw:
        raise HTTPException(400, "give gpu_model and/or cpu_model")
    prefs = await _models_call(model_setup.save_prefs(**kw))
    choice = body.get("choice")
    if isinstance(choice, str) and choice in await agent.list_models():
        STATE["model"] = choice
    return {**prefs, "choice": STATE["model"]}


@app.post("/api/models/pull")
async def models_pull(request: Request):
    body = await _setup_body(request)
    model = await _models_thread(model_setup.check_model_name, body.get("model"))
    lane = "cpu" if body.get("lane") == "cpu" else "gpu"
    try:
        return model_setup.PULL.start(model, lane)    # must run on the event loop (creates the task)
    except model_setup.SetupError as e:
        raise HTTPException(400, str(e)) from None


@app.get("/api/models/pull")
async def models_pull_status(request: Request):
    _setup_guard(request)
    return model_setup.PULL.snapshot()


@app.post("/api/models/pull/cancel")
async def models_pull_cancel(request: Request):
    await _setup_body(request)
    return {"cancelled": model_setup.PULL.cancel()}


@app.post("/api/models/test")
async def models_test(request: Request):
    body = await _setup_body(request)
    lane = "cpu" if body.get("lane") == "cpu" else "gpu"
    if TURN_LOCK.locked():
        raise HTTPException(409, "mate is answering something right now; test again when it's done")
    async with TURN_LOCK:
        return await _models_call(model_setup.self_test(_s(body, "model", 200), lane))


@app.post("/api/models/start")
async def models_start(request: Request):
    body = await _setup_body(request)
    await _models_thread(model_setup.start_unit, _s(body, "service", 40))
    for _ in range(20):
        await asyncio.sleep(0.5)
        if await agent._tags(agent.OLLAMA_CPU if body.get("service") == "ollama-cpu" else agent.OLLAMA) is not None:
            break
    return await model_setup.status(STATE["model"])


@app.get("/api/serve")
async def serve_status(request: Request):
    _setup_guard(request)
    return await asyncio.to_thread(model_setup.serve_status)


@app.post("/api/serve")
async def serve_set(request: Request):
    body = await _setup_body(request)
    kw = {}
    if isinstance(body.get("host"), str):
        kw["host"] = _s(body, "host", 100)
    if "port" in body:
        kw["port"] = body["port"]
    if isinstance(body.get("require_key"), bool):
        kw["require_key"] = body["require_key"]
    enabled = body.get("enabled") if isinstance(body.get("enabled"), bool) else None
    return await _models_thread(model_setup.serve_set, enabled, **kw)


@app.post("/api/serve/key")
async def serve_key(request: Request):
    """The router's API key, for the page's Show/Copy button. POST so a page can't <img> it."""
    await _setup_body(request)
    return {"key": await asyncio.to_thread(model_setup.router_key)}


@app.post("/api/serve/key/rotate")
async def serve_key_rotate(request: Request):
    await _setup_body(request)
    return {"key": await asyncio.to_thread(model_setup.rotate_key)}


@app.post("/api/serve/test")
async def serve_test(request: Request):
    await _setup_body(request)
    return await model_setup.serve_test()


# --------------------------------------------------------------------------
# static UI
# --------------------------------------------------------------------------

async def _game_watch():
    """When a Steam game starts and SysMate is on 'auto', pre-warm the CPU lane once."""
    warmed_for = None
    while True:
        await asyncio.sleep(45)
        try:
            game = await asyncio.to_thread(agent.deskdata.running_game)
            if not game:
                warmed_for = None
                continue
            if game != warmed_for and STATE["model"] == "auto":
                warmed_for = game
                # no TURN_LOCK: a question asked meanwhile just queues behind this at
                # Ollama (NUM_PARALLEL=1) and reuses the prompt it has already read
                await SESSION.prewarm()
        except Exception as exc:  # never let the watcher die
            print(f"game watch: {type(exc).__name__}: {exc}", flush=True)


@app.on_event("startup")
async def _start_watch():
    asyncio.create_task(_game_watch())


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("SYSMATE_PORT", 8760)),
                log_level="info")
