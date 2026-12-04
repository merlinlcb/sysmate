#!/usr/bin/env python3
"""Client for Mate Browser's control socket (agent Spaces).

Used by the browser_* tools in tools.py, and directly by Goose / Claude Code via the
mate-browser skill. Standard library only.

    browsertool.py open URL [--space S] [--task T] [--no-snapshot] [--approval TOKEN]
    browsertool.py snapshot [--space S] [--find TEXT] [--page N] [--approval TOKEN]
    browsertool.py act --steps JSON [--space S] [--no-snapshot] [--approval TOKEN]
    browsertool.py spaces | tabs
    browsertool.py close --space S|all
    browsertool.py show --space S
    browsertool.py classify METHOD --json PARAMS      (prints JSON; used by mate's approval gate)

Exit codes: 0 ok, 1 error, 2 Mate Browser not running, 3 needs the user's approval,
4 refused (e.g. a password field).

Risky steps (form submits, purchases, sending, JS, deny-listed sites) only run with an
approval token, which mate obtains by showing the user an approval card. Without one the
browser refuses them, so direct callers are limited to the low-risk actions.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys

CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "matebrowser")
TOKEN_FILE = os.path.join(CONFIG_DIR, "token")


def sock_path() -> str:
    return os.environ.get("MATEBROWSER_SOCK") or os.path.join(
        os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "matebrowser.sock")


class NotRunning(Exception):
    pass


class CallFailed(Exception):
    def __init__(self, msg: str, code: str):
        super().__init__(msg)
        self.code = code


def call(method: str, params: dict | None = None, timeout: float = 170.0):
    try:
        token = open(TOKEN_FILE, encoding="utf-8").read().strip()
    except OSError:
        raise NotRunning("Mate Browser has not been started yet (no control token). Start Mate Browser, then retry.")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock_path())
    except (FileNotFoundError, ConnectionRefusedError):
        raise NotRunning("Mate Browser is not running. Ask the user to open it (agent browsing runs inside it), then retry.")
    try:
        s.sendall((json.dumps({"token": token, "method": method, "params": params or {}}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except socket.timeout:
        raise CallFailed(f"Mate Browser did not answer within {int(timeout)}s", "timeout")
    finally:
        s.close()
    if not buf:
        raise CallFailed("Mate Browser closed the connection", "error")
    reply = json.loads(buf.decode("utf-8", "replace"))
    if not reply.get("ok"):
        raise CallFailed(reply.get("error") or "failed", reply.get("code") or "error")
    return reply.get("result")


def fmt(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list) and result and isinstance(result[0], dict) and "status" in result[0]:
        lines = []
        for s in result:
            lines.append(f"Space {s['id']} \"{s['name']}\" [{s['status']}{': ' + s['activity'] if s.get('activity') else ''}] "
                         f"{s.get('title') or ''} {s.get('url') or ''}" + (f" task: {s['task']}" if s.get("task") else ""))
        return "\n".join(lines)
    if isinstance(result, list) and not result:
        return "(none)"
    if isinstance(result, list) and isinstance(result[0], dict) and "active" in result[0]:
        return "\n".join(f"{'* ' if t.get('active') else '  '}{t.get('title') or ''} — {t.get('url') or ''}" for t in result)
    return json.dumps(result, indent=1)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="browsertool.py", description="Drive Mate Browser agent Spaces")
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open"); o.add_argument("url"); o.add_argument("--space"); o.add_argument("--task", default="")
    o.add_argument("--no-snapshot", action="store_true"); o.add_argument("--approval")
    sn = sub.add_parser("snapshot"); sn.add_argument("--space"); sn.add_argument("--find", default="")
    sn.add_argument("--page", type=int, default=1); sn.add_argument("--approval")
    a = sub.add_parser("act"); a.add_argument("--space"); a.add_argument("--steps", required=True)
    a.add_argument("--no-snapshot", action="store_true"); a.add_argument("--approval")
    sub.add_parser("spaces"); sub.add_parser("tabs")
    c = sub.add_parser("close"); c.add_argument("--space", required=True)
    sh = sub.add_parser("show"); sh.add_argument("--space")
    cl = sub.add_parser("classify"); cl.add_argument("method"); cl.add_argument("--json", required=True)
    args = ap.parse_args(argv)

    try:
        if args.cmd == "classify":
            try:
                print(json.dumps(call("classify", {"method": args.method, "params": json.loads(args.json)}, timeout=20)))
            except (NotRunning, CallFailed, ValueError) as exc:
                print(json.dumps({"needs": [], "error": str(exc)}))
            return 0
        if args.cmd == "open":
            res = call("open", {"url": args.url, "space": args.space, "task": args.task,
                                "snapshot": not args.no_snapshot, "approval": args.approval})
        elif args.cmd == "snapshot":
            res = call("snapshot", {"space": args.space, "find": args.find, "page": args.page, "approval": args.approval})
        elif args.cmd == "act":
            try:
                steps = json.loads(args.steps)
            except ValueError as exc:
                print(f"--steps is not valid JSON: {exc}", file=sys.stderr)
                return 1
            res = call("act", {"space": args.space, "steps": steps, "snapshot": not args.no_snapshot,
                               "approval": args.approval})
        elif args.cmd in ("spaces", "tabs"):
            res = call(args.cmd)
        elif args.cmd == "close":
            res = call("close", {"space": args.space})
        else:
            res = call("show", {"space": args.space})
    except NotRunning as exc:
        print(exc)
        return 2
    except CallFailed as exc:
        print(exc)
        return {"needs_approval": 3, "refused": 4}.get(exc.code, 1)
    print(fmt(res))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
