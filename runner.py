"""
Command execution for SysMate.

Everything runs as an argv list -- never through a shell built from model output.
The only `sh -c` invocations are the fixed scripts written in tools.py.

The sudo password, when unlocked, lives in this process's memory only. It is
never logged, never written to disk, and never included in any event sent to
the browser.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import time
from dataclasses import dataclass

MODEL_OUTPUT_CAP = 12_000   # chars of output handed back to the model
UI_OUTPUT_CAP = 200_000     # chars kept for display


class Vault:
    """Holds the sudo password in RAM for the life of the process."""

    def __init__(self) -> None:
        self._password: str | None = None
        self._unlocked_at: float = 0.0

    @property
    def unlocked(self) -> bool:
        return self._password is not None

    @property
    def unlocked_at(self) -> float:
        return self._unlocked_at

    async def unlock(self, password: str) -> tuple[bool, str]:
        """Verify the password with `sudo -S -v` before storing it."""
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-S", "-k", "-p", "", "-v",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate((password + "\n").encode())
        if proc.returncode == 0:
            self._password = password
            self._unlocked_at = time.time()
            return True, "sudo unlocked"
        return False, (err.decode(errors="replace").strip() or "incorrect password")

    def lock(self) -> None:
        self._password = None
        self._unlocked_at = 0.0

    def secret(self) -> str | None:
        return self._password


VAULT = Vault()


@dataclass
class Result:
    ok: bool
    exit_code: int
    command: str
    output: str
    duration: float

    def for_model(self) -> str:
        body = self.output
        if len(body) > MODEL_OUTPUT_CAP:
            head = body[: MODEL_OUTPUT_CAP - 2000]
            tail = body[-2000:]
            body = (f"{head}\n\n...[{len(self.output) - MODEL_OUTPUT_CAP} chars elided "
                    f"from the middle]...\n\n{tail}")
        if self.ok:
            status = "exit 0" if self.exit_code == 0 else f"exit {self.exit_code} (expected)"
        else:
            status = f"FAILED exit {self.exit_code}"
        return f"$ {self.command}\n({status}, {self.duration:.1f}s)\n\n{body or '(no output)'}"


def _env() -> dict:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["SYSTEMD_COLORS"] = "0"
    env["SYSTEMD_PAGER"] = ""
    env["PAGER"] = "cat"
    env["TERM"] = "dumb"
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return env


async def run(argv: list[str], *, privileged: bool = False, timeout: int = 90,
              cap: int = UI_OUTPUT_CAP, ok_codes: frozenset = frozenset()) -> Result:
    """Run one argv. Returns combined stdout+stderr; never raises on non-zero exit."""
    display = " ".join(shlex.quote(p) for p in argv)
    stdin_data = b""

    if privileged:
        secret = VAULT.secret()
        if secret is None:
            return Result(False, 126, display,
                          "This action needs root, but sudo is locked. Ask the user to "
                          "unlock sudo in the SysMate header, then retry.", 0.0)
        argv = ["sudo", "-S", "-p", "", *argv]
        display = "sudo " + display
        stdin_data = (secret + "\n").encode()

    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if privileged else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_env(),
            cwd=os.path.expanduser("~"),
        )
    except FileNotFoundError:
        return Result(False, 127, display, f"command not found: {argv[0]}", 0.0)
    except OSError as exc:
        return Result(False, 126, display, f"could not start command: {exc}", 0.0)

    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(stdin_data if privileged else None), timeout=timeout)
    except RuntimeError as exc:
        # the child closed stdin before we finished writing; its output is still valid
        out = b""
        try:
            out = await asyncio.wait_for(proc.stdout.read(), timeout=5)
        except (asyncio.TimeoutError, AttributeError, ValueError):
            pass
        await proc.wait()
        if proc.returncode != 0 and not out:
            return Result(False, proc.returncode or 1, display,
                          f"command failed: {exc}", time.monotonic() - started)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # it already exited; something it spawned is holding our stdout pipe open
        await proc.wait()
        return Result(False, 124, display,
                      f"timed out after {timeout}s and was killed",
                      time.monotonic() - started)

    text = out.decode("utf-8", errors="replace")
    if privileged:
        # sudo -S echoes nothing with -p '', but strip any stray prompt remnants
        text = text.replace("[sudo] password for ", "")
    if len(text) > cap:
        text = text[:cap] + f"\n...[truncated at {cap} chars]"

    code = proc.returncode or 0
    return Result(code == 0 or code in ok_codes, code, display, text.strip(),
                  time.monotonic() - started)


async def run_all(argvs: list[list[str]], *, privileged: bool = False,
                  timeout: int = 90, cap: int = UI_OUTPUT_CAP,
                  ok_codes: frozenset = frozenset()) -> Result:
    """Run a tool's argv list in order, stopping at the first failure."""
    parts: list[str] = []
    last: Result | None = None
    for argv in argvs:
        last = await run(argv, privileged=privileged, timeout=timeout, cap=cap,
                         ok_codes=ok_codes)
        parts.append(last.for_model() if len(argvs) > 1 else last.output)
        if not last.ok:
            break
    assert last is not None
    if len(argvs) == 1:
        return last
    return Result(last.ok, last.exit_code, " && ".join(
        shlex.join(a) for a in argvs), "\n\n".join(parts), last.duration)
