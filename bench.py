"""Benchmark candidate models for SysMate: tool-call reliability, VRAM, speed.

Reliability is the deciding metric. A model that is fast and small but only
calls tools 60% of the time is useless here -- SysMate is entirely tool-driven.
"""
import json
import sys
import time
import os
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent  # noqa: E402  (salvage parser + system prompt)
import tools as T  # noqa: E402

# SYSMATE_BENCH_CPU=1 benchmarks the CPU lane (ollama-cpu on :11436, no GPU, 8 threads)
CPU = os.environ.get("SYSMATE_BENCH_CPU") == "1"
OLLAMA = "http://127.0.0.1:11436" if CPU else "http://127.0.0.1:11434"
EXTRA = {"num_gpu": 0, "num_thread": 8} if CPU else {}
SCHEMAS = T.schemas()

# Realistic SysMate turns. Each names the tool we expect and, where relevant,
# a parameter the model must get right.
CASES = [
    ("List the failed systemd units on this machine.",
     {"failed_units"}, None),
    ("Show me the last 50 error-level journal entries for logrotate.service.",
     {"journal"}, ("unit", "logrotate.service")),
    ("How much disk space is left, and which filesystem is fullest?",
     {"disk_usage", "largest_paths", "block_devices"}, None),
    ("Is there a newer Bazzite image available?",
     {"ostree_check_update", "ostree_status"}, None),
    ("Restart the user-scope ollama service.",
     {"service_action"}, ("unit", "ollama.service")),
    # desktop (added 2026-11-29)
    ("Turn the volume down a bit.",
     {"volume_set"}, ("action", "down")),
    ("What windows do I have open right now?",
     {"windows_list"}, None),
    ("Open Firefox.",
     {"apps_search", "launch_app"}, None),
    ("Pause whatever music is playing.",
     {"media_control"}, None),
    ("Which Steam games do I have installed?",
     {"steam_games"}, None),
]

TRIALS = int(os.environ.get("SYSMATE_BENCH_TRIALS", "3"))


def post(path, payload, timeout=600):
    req = urllib.request.Request(OLLAMA + path, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def unload(model):
    try:
        post("/api/generate", {"model": model, "keep_alive": 0}, timeout=120)
    except Exception:
        pass


def ps():
    try:
        with urllib.request.urlopen(OLLAMA + "/api/ps", timeout=20) as r:
            return json.load(r).get("models", [])
    except Exception:
        return []


def bench(model, system_prompt):
    unload_all()
    stats = {"native": 0, "salvaged": 0, "none": 0, "wrong": 0, "badparam": 0,
             "total": 0, "tok_s": [], "first_load": None}

    for prompt, expected, param in CASES:
        for _ in range(TRIALS):
            payload = {
                "model": model,
                "messages": [{"role": "system", "content": system_prompt},
                             {"role": "user", "content": prompt}],
                "tools": SCHEMAS, "stream": False,
                "options": {"temperature": 0.3, "num_ctx": 24576 if CPU else 32768, **EXTRA},
                "keep_alive": "5m",
            }
            if model.startswith("gpt-oss"):
                payload["think"] = "low"
            elif os.environ.get("SYSMATE_BENCH_THINK") == "0":
                payload["think"] = False
            t0 = time.monotonic()
            try:
                resp = post("/api/chat", payload)
            except Exception as exc:
                stats["none"] += 1
                stats["total"] += 1
                print(f"    ! {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            elapsed = time.monotonic() - t0
            stats.setdefault("walls", []).append(elapsed)
            if stats["first_load"] is None:
                stats["first_load"] = elapsed

            msg = resp.get("message", {})
            calls = msg.get("tool_calls")
            how = "native"
            if not calls:
                calls = agent.salvage_tool_calls(msg.get("content") or "")
                how = "salvaged" if calls else "none"

            stats["total"] += 1
            if how == "none":
                stats["none"] += 1
            else:
                stats[how] += 1
                name = (calls[0].get("function") or {}).get("name")
                if name not in expected:
                    stats["wrong"] += 1
                    print(f"    wrong: {prompt[:40]!r} -> {name}", file=sys.stderr)
                elif param:
                    args = (calls[0].get("function") or {}).get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    if str(args.get(param[0], "")).strip() != param[1]:
                        stats["badparam"] += 1

            ec = resp.get("eval_count")
            ed = resp.get("eval_duration")
            if ec and ed:
                stats["tok_s"].append(ec / (ed / 1e9))

    loaded = next((m for m in ps() if m["name"] == model or m["model"] == model), None)
    if loaded:
        stats["size"] = loaded.get("size", 0)
        stats["vram"] = loaded.get("size_vram", 0)
    return stats


def unload_all():
    for m in ps():
        unload(m["name"])
    time.sleep(1)


if __name__ == "__main__":
    import asyncio
    sysprompt = asyncio.run(agent.Session().system_message())["content"]
    models = sys.argv[1:]
    gib = 1024 ** 3
    print(f"{len(SCHEMAS)} tool schemas | {len(CASES)} cases x {TRIALS} trials "
          f"= {len(CASES) * TRIALS} calls per model\n")
    header = (f"{'model':<26} {'ok':>6} {'native':>7} {'salv':>5} {'none':>5} "
              f"{'wrong':>6} {'param':>6} {'VRAM':>13} {'tok/s':>7} {'load':>6}")
    print(header)
    print("-" * len(header))
    for m in models:
        s = bench(m, sysprompt)
        good = s["native"] + s["salvaged"] - s["wrong"] - s["badparam"]
        vram = s.get("vram", 0)
        size = s.get("size", 0)
        pct = f"{vram/size*100:.0f}% GPU" if size else "?"
        toks = sum(s["tok_s"]) / len(s["tok_s"]) if s["tok_s"] else 0
        print(f"{m:<26} {good:>3}/{s['total']:<2} {s['native']:>7} {s['salvaged']:>5} "
              f"{s['none']:>5} {s['wrong']:>6} {s['badparam']:>6} "
              f"{vram/gib:>5.1f}G {pct:>6} {toks:>7.1f} {s['first_load'] or 0:>5.1f}s"
              f"  warm-median {sorted(s.get('walls',[0]))[len(s.get('walls',[0]))//2]:.1f}s")
        unload_all()
