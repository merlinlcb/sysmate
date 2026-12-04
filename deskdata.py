"""Pure-python desktop lookups shared by tools.py (validation) and desk.py (output).

No dbus/gi imports here: tools.py runs in SysMate's venv, which has neither.
"""

from __future__ import annotations

import configparser
import os
import re
from pathlib import Path

HOME = Path(os.path.expanduser("~"))

APP_DIRS = [
    HOME / ".local/share/applications",
    HOME / ".local/share/flatpak/exports/share/applications",
    Path("/var/lib/flatpak/exports/share/applications"),
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
]

STEAM_ROOT = HOME / ".local/share/Steam"
DESKTOP_ID_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,160}\.desktop$")


def desktop_apps() -> dict[str, dict]:
    """desktop-id -> {name, generic, comment, keywords}. Earlier dirs win, like XDG."""
    apps: dict[str, dict] = {}
    for d in APP_DIRS:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.desktop")):
            if f.name in apps:
                continue
            cp = configparser.RawConfigParser(strict=False, interpolation=None)
            try:
                cp.read(f, encoding="utf-8")
                e = cp["Desktop Entry"]
            except (configparser.Error, KeyError, UnicodeDecodeError, OSError):
                continue
            if e.get("Type", "Application") != "Application":
                continue
            if e.get("NoDisplay", "false").lower() == "true" or e.get("Hidden", "false").lower() == "true":
                continue
            apps[f.name] = {
                "name": e.get("Name", f.stem),
                "generic": e.get("GenericName", ""),
                "comment": e.get("Comment", ""),
                "keywords": e.get("Keywords", ""),
            }
    return apps


def search_apps(query: str, limit: int = 15) -> list[tuple[str, dict]]:
    q = query.lower().strip()
    words = q.split()
    scored = []
    for did, a in desktop_apps().items():
        hay_name = a["name"].lower()
        hay = " ".join((did.lower(), hay_name, a["generic"].lower(),
                        a["comment"].lower(), a["keywords"].lower()))
        if not q:
            score = 1
        elif hay_name == q:
            score = 100
        elif hay_name.startswith(q):
            score = 60
        elif q in hay_name:
            score = 40
        elif all(w in hay for w in words):
            score = 10
        else:
            continue
        scored.append((score, did, a))
    scored.sort(key=lambda x: (-x[0], x[2]["name"].lower()))
    return [(did, a) for _, did, a in scored[:limit]]


# ---------------------------------------------------------------- steam

_KV = re.compile(r'"([^"]+)"\s+"([^"]*)"')


def steam_libraries() -> list[Path]:
    libs = [STEAM_ROOT / "steamapps"]
    vdf = STEAM_ROOT / "steamapps/libraryfolders.vdf"
    try:
        for k, v in _KV.findall(vdf.read_text(errors="replace")):
            if k == "path":
                p = Path(v) / "steamapps"
                if p not in libs:
                    libs.append(p)
    except OSError:
        pass
    return [p for p in libs if p.is_dir()]


SKIP_GAME = re.compile(r"^(Proton|Steam Linux Runtime|Steamworks Common|SteamVR)", re.I)


def steam_games() -> dict[str, str]:
    """appid -> name for installed games (tools/runtimes filtered out)."""
    games: dict[str, str] = {}
    for lib in steam_libraries():
        for acf in lib.glob("appmanifest_*.acf"):
            try:
                kv = dict(_KV.findall(acf.read_text(errors="replace")))
            except OSError:
                continue
            appid, name = kv.get("appid"), kv.get("name", "")
            if appid and name and not SKIP_GAME.match(name) and "Soundtrack" not in name:
                games[appid] = name
    return games


def running_game() -> str | None:
    """'<appid> <name>' of a running Steam game, else None (reads /proc, no ps)."""
    pat = re.compile(rb"SteamLaunch\x00AppId=(\d+)")
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                m = pat.search(fh.read())
        except OSError:
            continue
        if m:
            appid = m.group(1).decode()
            return f"{appid} {steam_games().get(appid, '(unknown title)')}"
    return None
