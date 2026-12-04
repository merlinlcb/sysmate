"""Model setup for Mate Browser (2026-12-04): what the PC has, which model to use, pulling it,
a tool-call self-test, and the settings of mate-router (the OpenAI endpoint other apps use).

Used by app.py's /api/models/* and /api/serve/*. Everything here obeys the one-heavy-model rule
(agent.resolve_lane): a self-test never loads a model next to Strata, into a GPU without room,
or into RAM that can't take it. Pulling only downloads; it never loads a model.

Nothing here assumes Strata exists (shareable later): without its key file it is "not installed".
"""

from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import time

import httpx

import agent

CONF_DIR = os.path.expanduser("~/.config/sysmate")
ROUTER_FILE = os.path.join(CONF_DIR, "router.json")
ROUTER_KEY_FILE = os.path.join(CONF_DIR, "router-key")
ROUTER_UNIT = os.environ.get("SYSMATE_ROUTER_UNIT", "mate-router.service")
ROUTER_DEFAULTS = {"host": "127.0.0.1", "port": 8762, "require_key": False}
ROUTER_MODEL_ID = "mate-auto"
# tests swap systemctl for a stub so they never touch the real user units
SYSTEMCTL = shlex.split(os.environ.get("SYSMATE_SYSTEMCTL", "systemctl"))
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
ALL_HOSTS = {"0.0.0.0", "::"}
STARTABLE = {"ollama": "ollama.service", "ollama-cpu": "ollama-cpu.service"}
MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}(/[a-z0-9][a-z0-9._-]{0,80})?(:[A-Za-z0-9._-]{1,60})?$")


class SetupError(Exception):
    """A problem the user can act on; the message is safe to show."""


# --------------------------------------------------------------------------
# what to recommend (from bench.py / bench_browser.py results, see README "Model notes")
# --------------------------------------------------------------------------
# vram = measured fully-on-GPU footprint at mate's 16K context; download = size of the pull.
CATALOG = [
    {"name": "gpt-oss:20b", "download": 13.8e9, "vram": 13.2e9,
     "bench": "browser bench 30/30, median 0.6 s per call; mate's default since 2026-11-29",
     "note": "Best all-round tool caller. Mixture-of-experts, so it is also usable on the CPU lane "
             "with 20 GB of free RAM."},
    {"name": "qwen3:14b", "download": 9.3e9, "vram": 11.1e9,
     "bench": "tool bench 15/15, 34 tok/s",
     "note": "Step up from 8B in reasoning, for 12 GB+ cards."},
    {"name": "qwen3:8b", "download": 5.2e9, "vram": 7.2e9,
     "bench": "tool bench 15/15, 69 tok/s",
     "note": "Reliable and fast on 8-12 GB cards. Proposed fixes from small models are hypotheses."},
    {"name": "qwen3:4b", "download": 2.5e9, "vram": 4.9e9,
     "bench": "tool bench 13/15, 92 tok/s",
     "note": "For small GPUs or CPU-only PCs."},
    {"name": "llama3.2:3b", "download": 2.0e9, "vram": 4.0e9,
     "bench": "tool bench 14/15, 84 tok/s",
     "note": "Smallest that still calls tools well; weak at reasoning."},
]
GPU_RESERVE = 2.2e9          # Ollama's GPU overhead + the desktop's own buffers (OLLAMA_GPU_OVERHEAD = 2 GiB)
NOT_RECOMMENDED = {"qwen2.5-coder:7b": "answers in prose instead of calling tools (1/15)",
                   "lfm2-8b-a1b": "answers in prose instead of calling tools (3/15)"}


def recommend(hw: dict) -> dict:
    """Pick the best catalog model for this hardware. Returns {name, lane, why}."""
    vram = hw["gpu"]["vram_total"] if hw["gpu"] else 0
    ram = hw["ram_total"]
    if vram:
        for m in CATALOG:
            if m["vram"] + GPU_RESERVE <= vram:
                return {"name": m["name"], "lane": "gpu",
                        "why": f"fits fully on your {vram / 1e9:.0f} GB GPU ({m['vram'] / 1e9:.1f} GB "
                               f"+ {GPU_RESERVE / 1e9:.1f} GB left for the desktop); {m['bench']}"}
    # CPU only (or a GPU too small for anything): pick by RAM
    if ram >= 48e9:
        pick, why = "gpt-oss:20b", "with no usable GPU, gpt-oss (a mixture-of-experts model) is the best CPU model and your RAM can hold it"
    elif ram >= 24e9:
        pick, why = "qwen3:8b", "with no usable GPU and this much RAM, 8B is the best balance on the CPU"
    elif ram >= 12e9:
        pick, why = "qwen3:4b", "small enough to run on the CPU in your RAM"
    else:
        pick, why = "llama3.2:3b", "the smallest model that still calls tools well"
    if vram:
        why += f" (your {vram / 1e9:.0f} GB GPU is too small for these models)"
    return {"name": pick, "lane": "cpu" if not vram else "gpu", "why": why}


# --------------------------------------------------------------------------
# hardware + services
# --------------------------------------------------------------------------

def _meminfo() -> dict:
    out = {}
    try:
        with open("/proc/meminfo") as fh:
            for ln in fh:
                k, v = ln.split(":", 1)
                out[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError):
        pass
    return out


def _gpu_name() -> str:
    for d in sorted(glob.glob("/sys/class/drm/card*/device")):
        try:
            name = open(f"{d}/product_name").read().strip()
            if name:
                return name
        except OSError:
            pass
    if shutil.which("nvidia-smi"):
        try:
            return subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                                  capture_output=True, text=True, timeout=5).stdout.splitlines()[0].strip()
        except (OSError, IndexError, subprocess.SubprocessError):
            pass
    if shutil.which("lspci"):
        try:
            out = subprocess.run(["lspci"], capture_output=True, text=True, timeout=5).stdout
            for ln in out.splitlines():
                if re.search(r"VGA|3D|Display", ln):
                    name = ln.split(": ", 1)[-1].strip()
                    brackets = re.findall(r"\[([^\]]+)\]", name)
                    vendor = "AMD " if "AMD" in name else "NVIDIA " if "NVIDIA" in name else ""
                    return (vendor + brackets[-1]) if brackets and not brackets[-1].startswith("AMD") else name
        except (OSError, subprocess.SubprocessError):
            pass
    return "GPU"


def hardware() -> dict:
    total, used = agent._vram()
    mi = _meminfo()
    models_dir = os.environ.get("OLLAMA_MODELS") or os.path.expanduser("~/.ollama/models")
    probe = models_dir if os.path.isdir(models_dir) else os.path.expanduser("~")
    return {
        "gpu": {"name": _gpu_name(), "vram_total": total, "vram_used": used} if total else None,
        "ram_total": mi.get("MemTotal", 0),
        "ram_available": mi.get("MemAvailable", 0),
        "cpu_threads": os.cpu_count() or 0,
        "disk_free": shutil.disk_usage(probe).free,
        "models_dir": probe,
    }


def ollama_binary() -> str:
    for c in [shutil.which("ollama") or "", os.path.expanduser("~/.local/bin/ollama"),
              *sorted(glob.glob(os.path.expanduser("~/.local/opt/ollama*/bin/ollama")), reverse=True),
              "/usr/local/bin/ollama", "/usr/bin/ollama"]:
        if c and os.access(c, os.X_OK):
            return c
    return ""


def _systemctl(*args, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run([*SYSTEMCTL, "--user", *args], capture_output=True, text=True, timeout=timeout)


def unit_state(unit: str) -> dict:
    """{exists, active, enabled} for a user unit."""
    try:
        r = _systemctl("show", unit, "-p", "LoadState,ActiveState,UnitFileState", timeout=10)
        kv = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
    except (OSError, subprocess.SubprocessError):
        kv = {}
    return {"exists": kv.get("LoadState") == "loaded",
            "active": kv.get("ActiveState") == "active",
            "enabled": kv.get("UnitFileState") == "enabled"}


async def _get(url: str, headers: dict | None = None, timeout=4):
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(url, headers=headers or {})
            r.raise_for_status()
            return r.json()
    except (httpx.HTTPError, ValueError):
        return None


async def _lane(base: str, unit: str) -> dict:
    async def no_unit():
        return {"exists": False, "active": False, "enabled": False}
    tags, ps, st = await asyncio.gather(_get(f"{base}/api/tags"), _get(f"{base}/api/ps"),
                                        asyncio.to_thread(unit_state, unit) if unit else no_unit())
    models = [] if tags is None else [
        {"name": m["name"], "size": int(m.get("size") or 0),
         "params": (m.get("details") or {}).get("parameter_size", ""),
         "tools": "tools" in (m.get("capabilities") or ["tools"])}
        for m in tags.get("models", []) if "embed" not in m.get("name", "")]
    loaded = [] if ps is None else [
        {"name": m.get("name"), "size": int(m.get("size") or 0), "size_vram": int(m.get("size_vram") or 0)}
        for m in ps.get("models", [])]
    return {"url": base, "up": tags is not None, "unit": unit, "unit_exists": st["exists"],
            "unit_active": st["active"], "models": sorted(models, key=lambda m: m["name"]), "loaded": loaded}


async def strata_status() -> dict:
    if not agent.strata_present():
        return {"present": False}
    try:
        key = open(agent.STRATA_KEY_FILE).read().strip()
    except OSError:
        return {"present": False}
    st = await _get(f"{agent.STRATA}/v1/status", {"Authorization": f"Bearer {key}"})
    if st is None:
        return {"present": True, "up": False, "loaded": False, "in_flight": 0, "model": agent.STRATA_MODEL}
    inflight = int((st.get("activity") or {}).get("in_flight") or 0)
    return {"present": True, "up": True, "loaded": bool(st.get("loaded")), "in_flight": inflight,
            "busy": bool(st.get("loaded")) or inflight > 0, "model": agent.STRATA_MODEL}


def _fit_gpu(name: str, size: int, hw: dict, gpu_lane: dict, strata: dict) -> dict:
    """Would this model run fully on the GPU now / ever? Same arithmetic as agent._gpu_room."""
    need = agent.gpu_need(name, size)
    if not hw["gpu"]:
        return {"need": need, "ever": False, "now": False, "why": "no GPU with its own memory found"}
    total = hw["gpu"]["vram_total"]
    loaded = gpu_lane["loaded"]
    mine = next((m for m in loaded if m["name"] == name), None)
    free = total - hw["gpu"]["vram_used"] + sum(m["size_vram"] for m in loaded)
    ever = need + GPU_RESERVE * 0.5 <= total
    if strata.get("busy"):
        return {"need": need, "ever": ever, "now": False, "why": "Strata is loaded (one heavy model at a time)"}
    if mine and not mine["size_vram"]:
        return {"need": need, "ever": ever, "now": True, "loaded": True,
                "why": "loaded, on the CPU (this Ollama isn't using the GPU)"}
    if mine:
        full = mine["size_vram"] >= mine["size"] * 0.98
        return {"need": need, "ever": ever, "now": full, "loaded": True,
                "why": "loaded, fully on the GPU" if full else "loaded but partly on the CPU (something else holds VRAM)"}
    if free >= need:
        return {"need": need, "ever": ever, "now": True, "why": f"{free / 1e9:.1f} GB free"}
    return {"need": need, "ever": ever, "now": False,
            "why": f"needs {need / 1e9:.1f} GB, {max(free, 0) / 1e9:.1f} GB free"
                   + ("" if ever else " (too big for this GPU)")}


def _fit_cpu(name: str, size: int, hw: dict, cpu_lane: dict, strata: dict) -> dict:
    need = agent.cpu_need(size)
    loaded = any(m["name"] == name for m in cpu_lane["loaded"])
    if strata.get("busy"):
        return {"need": need, "now": False, "why": "Strata is loaded (one heavy model at a time)"}
    if loaded:
        return {"need": need, "now": True, "loaded": True, "why": "loaded"}
    ok = hw["ram_available"] >= need
    return {"need": need, "now": ok, "why": f"needs {need / 1e9:.0f} GB free RAM, {hw['ram_available'] / 1e9:.0f} GB free"}


async def status(choice: str = "auto") -> dict:
    hw, gpu, cpu, strata, prefs = await asyncio.gather(
        asyncio.to_thread(hardware), _lane(agent.OLLAMA, "ollama.service"),
        _lane(agent.OLLAMA_CPU, "ollama-cpu.service"), strata_status(), asyncio.to_thread(agent.load_prefs))
    installed = {}
    for lane_id, lane in (("gpu", gpu), ("cpu", cpu)):
        for m in lane["models"]:
            row = installed.setdefault(m["name"], {"name": m["name"], "size": m["size"], "params": m["params"],
                                                   "tools": m["tools"], "lanes": []})
            row["lanes"].append(lane_id)
    for row in installed.values():
        if "gpu" in row["lanes"]:
            row["gpu"] = _fit_gpu(row["name"], row["size"], hw, gpu, strata)
        if "cpu" in row["lanes"]:
            row["cpu"] = _fit_cpu(row["name"], row["size"], hw, cpu, strata)
        if row["name"] in NOT_RECOMMENDED:
            row["warning"] = NOT_RECOMMENDED[row["name"]]
    rec = recommend(hw)
    catalog = []
    for m in CATALOG:
        c = dict(m, installed=m["name"] in installed, recommended=m["name"] == rec["name"])
        c["fits_gpu"] = bool(hw["gpu"]) and m["vram"] + GPU_RESERVE <= hw["gpu"]["vram_total"]
        catalog.append(c)
    usable = [r["name"] for r in installed.values() if r["tools"] and r["name"] not in NOT_RECOMMENDED]
    return {
        "hardware": hw,
        "ollama": {"binary": ollama_binary(), "gpu": gpu, "cpu": cpu},
        "strata": strata,
        "installed": sorted(installed.values(), key=lambda r: r["name"]),
        "prefs": {"gpu_model": agent.GPU_MODEL, "cpu_model": agent.CPU_MODEL,
                  "saved": bool(prefs),
                  "pinned": {k: os.environ[v] for k, v in (("gpu_model", "SYSMATE_GPU_MODEL"),
                                                           ("cpu_model", "SYSMATE_CPU_MODEL")) if os.environ.get(v)}},
        "choice": choice,
        "recommended": rec,
        "catalog": catalog,
        "ready": _ready(gpu, cpu, usable),
        "pull": PULL.snapshot(),
    }


def _ready(gpu: dict, cpu: dict, usable: list[str]) -> dict:
    """Can mate answer right now with the saved defaults? (what the first-run wizard checks)"""
    lanes = []
    if gpu["up"]:
        lanes.append(("gpu", agent.GPU_MODEL, {m["name"] for m in gpu["models"]}))
    if cpu["up"]:
        lanes.append(("cpu", agent.CPU_MODEL, {m["name"] for m in cpu["models"]}))
    if not lanes:
        return {"ok": False, "why": "Ollama isn't running"}
    for lane, model, names in lanes:
        if model in names:
            return {"ok": True, "lane": lane, "model": model}
    if usable:
        return {"ok": False, "why": f"the default model {agent.GPU_MODEL} isn't installed; pick one of yours"}
    return {"ok": False, "why": "no model is installed yet"}


# --------------------------------------------------------------------------
# preferences (which model each lane uses on 'auto')
# --------------------------------------------------------------------------

def _write_private(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def check_model_name(name) -> str:
    name = str(name or "").strip()
    if not MODEL_RE.match(name):
        raise SetupError("that isn't a valid model name (like qwen3:8b or gpt-oss:20b)")
    return name


async def save_prefs(gpu_model=None, cpu_model=None) -> dict:
    prefs = agent.load_prefs().copy()
    gpu_names = {m["name"] for m in (await _lane(agent.OLLAMA, "ollama.service"))["models"]}
    cpu_names = {m["name"] for m in (await _lane(agent.OLLAMA_CPU, "ollama-cpu.service"))["models"]}
    if gpu_model is not None:
        gpu_model = check_model_name(gpu_model)
        if gpu_names and gpu_model not in gpu_names:
            raise SetupError(f"{gpu_model} isn't installed on the main Ollama; pull it first")
        prefs["gpu_model"] = gpu_model
    if cpu_model is not None:
        cpu_model = check_model_name(cpu_model)
        if cpu_names and cpu_model not in cpu_names:
            raise SetupError(f"{cpu_model} isn't installed on the CPU lane; pull it first")
        prefs["cpu_model"] = cpu_model
    prefs["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_private(agent.PREFS_FILE, json.dumps(prefs, indent=2) + "\n")
    agent.load_prefs()
    return {"gpu_model": agent.GPU_MODEL, "cpu_model": agent.CPU_MODEL}


def start_unit(which: str) -> None:
    unit = STARTABLE.get(which)
    if not unit:
        raise SetupError("unknown service")
    if not unit_state(unit)["exists"]:
        raise SetupError(f"{unit} isn't installed for this user. Install Ollama first (see ollama.com/download).")
    r = _systemctl("start", unit)
    if r.returncode:
        raise SetupError(f"couldn't start {unit}: {(r.stderr or r.stdout).strip()[-300:]}")


# --------------------------------------------------------------------------
# pulling a model (Ollama /api/pull, streamed progress), one at a time
# --------------------------------------------------------------------------

class PullJob:
    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.state: dict = {}

    def snapshot(self) -> dict:
        return dict(self.state)

    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def start(self, model: str, lane: str) -> dict:
        if self.running():
            raise SetupError(f"already pulling {self.state.get('model')}; wait or cancel it")
        base = agent.OLLAMA_CPU if lane == "cpu" else agent.OLLAMA
        self.state = {"model": model, "lane": lane, "status": "starting", "completed": 0, "total": 0,
                      "done": False, "ok": False, "error": "", "started": time.time()}
        self.task = asyncio.create_task(self._run(model, base))
        return self.snapshot()

    def cancel(self) -> bool:
        if self.running():
            self.task.cancel()
            return True
        return False

    async def _run(self, model: str, base: str) -> None:
        st = self.state
        layers: dict[str, tuple[int, int]] = {}
        checked_disk = False
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(None, connect=10.0)) as client:
                async with client.stream("POST", f"{base}/api/pull", json={"model": model, "stream": True}) as r:
                    if r.status_code != 200:
                        body = (await r.aread()).decode(errors="replace")
                        raise SetupError(_ollama_error(body) or f"Ollama returned {r.status_code}")
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        if ev.get("error"):
                            raise SetupError(_friendly_pull_error(model, ev["error"]))
                        st["status"] = str(ev.get("status", ""))[:120]
                        if ev.get("digest") and ev.get("total"):
                            layers[ev["digest"]] = (int(ev.get("completed") or 0), int(ev["total"]))
                            st["completed"] = sum(c for c, _ in layers.values())
                            st["total"] = sum(t for _, t in layers.values())
                            if not checked_disk and st["total"] > 1e8:
                                checked_disk = True
                                free = shutil.disk_usage(hardware()["models_dir"]).free
                                if st["total"] - st["completed"] > free:
                                    raise SetupError(f"not enough disk space: {st['total'] / 1e9:.1f} GB "
                                                     f"needed, {free / 1e9:.1f} GB free")
                        if ev.get("status") == "success":
                            st["ok"] = True
            if not st["ok"]:
                raise SetupError("the download stopped before it finished")
            st["status"] = "success"
        except asyncio.CancelledError:
            st["error"] = "cancelled"
            st["status"] = "cancelled"
        except SetupError as e:
            st["error"] = str(e)
        except httpx.ConnectError:
            st["error"] = f"can't reach Ollama at {base}"
        except httpx.HTTPError as e:
            st["error"] = f"download failed: {type(e).__name__}"
        finally:
            st["done"] = True
            st["finished"] = time.time()


def _ollama_error(body: str) -> str:
    try:
        return str(json.loads(body).get("error", ""))[:300]
    except ValueError:
        return body.strip()[:300]


def _friendly_pull_error(model: str, err: str) -> str:
    if "file does not exist" in err or "not found" in err:
        return f"Ollama's library has no model called {model}"
    return str(err)[:300]


PULL = PullJob()


# --------------------------------------------------------------------------
# tool-call self-test, through mate's real request path (agent.Session._call_model)
# --------------------------------------------------------------------------

TEST_CASES = [
    ("How much disk space is left, and which filesystem is fullest?",
     {"disk_usage", "largest_paths", "block_devices"}),
    ("List the failed systemd units on this machine.", {"failed_units"}),
]


async def self_test(model: str, lane: str) -> dict:
    model = check_model_name(model)
    base = agent.OLLAMA_CPU if lane == "cpu" else agent.OLLAMA
    hw = await asyncio.to_thread(hardware)
    strata = await strata_status()
    if strata.get("busy"):
        raise SetupError("Strata is loaded right now, and only one heavy model may run at a time. "
                         "Test again once Strata is idle (mate queues in Strata meanwhile).")
    sizes = await agent.model_sizes(base)
    if not sizes and not (await _lane(base, ""))["up"]:
        raise SetupError(f"can't reach Ollama at {base}")
    if model not in sizes:
        raise SetupError(f"{model} isn't installed on that lane; pull it first")
    lane_info = await _lane(base, "")
    extra = {}
    if lane == "cpu":
        fit = _fit_cpu(model, sizes[model], hw, lane_info, strata)
        if not fit["now"]:
            raise SetupError(f"not enough free RAM to load {model} now ({fit['why']})")
        extra = {"num_gpu": 0, "num_thread": agent.CPU_THREADS}
    else:
        room, why = await agent._gpu_room(model)
        if not room:
            raise SetupError(f"{model} doesn't fit on the GPU right now: {why}")
        if not hw["gpu"] and hw["ram_available"] < agent.cpu_need(sizes[model]):
            raise SetupError(f"not enough free RAM to load {model} now")

    sess = agent.Session()
    sess.facts = "(model self-test: no host facts)"
    sess.status_line = ""
    sess.schemas = agent.schemas_for({"system"})
    results = []
    t_all = time.monotonic()
    for prompt, expected in TEST_CASES:
        convo = [await sess.system_message(), {"role": "user", "content": prompt}]
        t0 = time.monotonic()
        msg, err = await sess._call_model(convo, model, base, extra)
        secs = round(time.monotonic() - t0, 1)
        if err:
            results.append({"prompt": prompt, "ok": False, "secs": secs, "error": err[:300]})
            break
        calls = msg.get("tool_calls") or []
        name = ((calls[0].get("function") or {}).get("name") if calls else "") or ""
        results.append({"prompt": prompt, "ok": name in expected, "secs": secs, "tool": name,
                        "expected": sorted(expected),
                        "answer": "" if calls else (msg.get("content") or "")[:200]})
    passed = sum(r["ok"] for r in results)
    return {"model": model, "lane": lane, "passed": passed, "total": len(TEST_CASES),
            "ok": passed == len(TEST_CASES), "secs": round(time.monotonic() - t_all, 1), "results": results}


# --------------------------------------------------------------------------
# mate-router: the served OpenAI endpoint
# --------------------------------------------------------------------------

def router_conf() -> dict:
    conf = dict(ROUTER_DEFAULTS)
    try:
        with open(ROUTER_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            conf.update({k: data[k] for k in ROUTER_DEFAULTS if k in data})
    except (OSError, ValueError):
        pass
    return conf


def router_key(create: bool = True) -> str:
    try:
        key = open(ROUTER_KEY_FILE).read().strip()
        if key:
            return key
    except OSError:
        pass
    if not create:
        return ""
    return rotate_key()


def rotate_key() -> str:
    key = "mate-" + secrets.token_urlsafe(32)
    _write_private(ROUTER_KEY_FILE, key + "\n")
    return key


def local_addresses() -> list[str]:
    """IPv4 addresses of this machine's interfaces (bind choices besides loopback/all)."""
    out = []
    try:
        data = json.loads(subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, text=True, timeout=5).stdout)
        for iface in data:
            for a in iface.get("addr_info", []):
                ip = a.get("local")
                if ip and a.get("scope") == "global" and not iface.get("ifname", "").startswith(("veth", "docker", "podman", "br-", "virbr")):
                    out.append(ip)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return out


def _url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def serve_status() -> dict:
    conf = router_conf()
    st = unit_state(ROUTER_UNIT)
    host, port = conf["host"], conf["port"]
    lan = local_addresses()
    urls = [f"http://127.0.0.1:{port}/v1"] if host in LOOPBACK_HOSTS | ALL_HOSTS else []
    if host == "0.0.0.0":
        urls += [f"http://{ip}:{port}/v1" for ip in lan if ":" not in ip]
    elif host == "::":
        urls += [f"http://{_url_host(ip)}:{port}/v1" for ip in lan]
    elif host not in LOOPBACK_HOSTS:
        urls.append(f"http://{_url_host(host)}:{port}/v1")
    return {"unit": ROUTER_UNIT, "unit_exists": st["exists"], "active": st["active"], "enabled": st["enabled"],
            "host": host, "port": port, "require_key": bool(conf["require_key"]),
            "key_required_for": "every client" if conf["require_key"] else "clients on other machines",
            "has_key": bool(router_key(create=False)), "model": ROUTER_MODEL_ID, "urls": urls,
            "bind_choices": ["127.0.0.1", "0.0.0.0", *lan]}


def save_router(host=None, port=None, require_key=None) -> dict:
    conf = router_conf()
    if host is not None:
        host = str(host).strip()
        if host == "localhost":
            host = "127.0.0.1"
        if host not in LOOPBACK_HOSTS | ALL_HOSTS and host not in local_addresses():
            raise SetupError("bind address must be 127.0.0.1 (this computer only), 0.0.0.0 (all networks) "
                             "or one of this computer's own addresses")
        conf["host"] = host
    if port is not None:
        try:
            port = int(port)
        except (TypeError, ValueError):
            raise SetupError("port must be a number") from None
        if not 1024 <= port <= 65535 or port in (8760, 8761, 11434, 11436, 8090, 8091):
            raise SetupError("port must be 1024-65535 and not one SysMate, Ollama or Strata already uses")
        conf["port"] = port
    if require_key is not None:
        conf["require_key"] = bool(require_key)
    _write_private(ROUTER_FILE, json.dumps(conf, indent=2) + "\n")
    router_key()          # make sure a key exists before the router can be reached from outside
    return conf


def serve_set(enabled=None, **conf) -> dict:
    before = router_conf()
    after = save_router(**conf) if conf else before
    st = unit_state(ROUTER_UNIT)
    if not st["exists"]:
        raise SetupError(f"{ROUTER_UNIT} isn't installed for this user")
    if enabled is True:
        r = _systemctl("enable", "--now", ROUTER_UNIT)
        if r.returncode == 0 and st["active"] and (after["host"], after["port"]) != (before["host"], before["port"]):
            r = _systemctl("restart", ROUTER_UNIT)
    elif enabled is False:
        r = _systemctl("disable", "--now", ROUTER_UNIT)
    elif st["active"] and (after["host"], after["port"]) != (before["host"], before["port"]):
        r = _systemctl("restart", ROUTER_UNIT)
    else:
        r = None
    if r is not None and r.returncode:
        raise SetupError(f"systemctl failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return serve_status()


async def serve_test() -> dict:
    """Ask the served endpoint for its model list, the way another app would (with the key)."""
    conf = router_conf()
    host = conf["host"]
    target = "127.0.0.1" if host in ALL_HOSTS | LOOPBACK_HOSTS else host
    if host == "::":
        target = "::1"
    url = f"http://{_url_host(target)}:{conf['port']}/v1/models"
    key = router_key(create=False)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(url, headers=headers)
        ms = round((time.monotonic() - t0) * 1000)
        if r.status_code != 200:
            return {"ok": False, "url": url, "error": f"HTTP {r.status_code}: {r.text[:200]}"}
        ids = [m.get("id") for m in r.json().get("data", [])]
        return {"ok": True, "url": url, "models": ids, "ms": ms}
    except httpx.HTTPError as e:
        return {"ok": False, "url": url, "error": f"not reachable ({type(e).__name__})"}
    except ValueError:
        return {"ok": False, "url": url, "error": "answer wasn't JSON"}
