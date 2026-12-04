"""site_conf -- per-user values SysMate used to hard-code (Mate Browser phase 5 config audit).

File: ~/.config/sysmate/site.json (optional, not a secret: no passwords in it). Every key is
optional. Without a value, a feature that needs one (homelab report, Paperclip, ntfy phone
reminders, the default Nextcloud address) says it isn't configured instead of reaching for
someone else's server.

    {
      "owner": "Alex",                           # how mate names you in prompts and documents
      "timezone": "America/Boise",               # IANA name; empty = the system's zone
      "nextcloud_url": "https://cloud.example.com",
      "calendar_user": "alex",                   # default Nextcloud username
      "ntfy": {"url": "http://ntfy.lan", "topic": "mate-reminders",
               "user": "alex", "password_file": "~/.config/ntfy/password"},
      "paperclip": {"url": "https://clip.example.com", "company": "<company id>",
                    "agents": "Ada, Grace"},     # names shown in the tool description
      "homelab": {"brief_url": "http://10.0.0.5:8765/brief"}
    }
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

FILE = Path(os.path.expanduser("~/.config/sysmate/site.json"))

DEFAULTS = {
    "owner": "",
    "timezone": "",
    "nextcloud_url": "",
    "calendar_user": "",
    "ntfy": {"url": "", "topic": "mate-reminders", "user": "", "password_file": ""},
    "paperclip": {"url": "", "company": "", "agents": ""},
    "homelab": {"brief_url": ""},
}

_cache: dict | None = None


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load(fresh: bool = False) -> dict:
    global _cache
    if _cache is None or fresh:
        try:
            user = json.loads(FILE.read_text())
            if not isinstance(user, dict):
                user = {}
        except (OSError, ValueError):
            user = {}
        _cache = _merge(DEFAULTS, user)
    return _cache


def get(dotted: str, default=""):
    cur = load()
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur if cur not in (None, "") else default


def owner() -> str:
    """The user's name for prompts ("Alex"), or "the user" when unset."""
    return str(get("owner")).strip() or "the user"


def owner_s() -> str:
    """Possessive: "Alex's" / "the user's"."""
    return owner() + "'s"


def path(dotted: str) -> Path | None:
    v = str(get(dotted)).strip()
    return Path(os.path.expanduser(v)) if v else None


def tz():
    """Configured zone, else the system's (/etc/localtime), else UTC."""
    name = str(get("timezone")).strip() or os.environ.get("TZ", "").lstrip(":")
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            return ZoneInfo(link.split("zoneinfo/", 1)[1])
    except (OSError, ValueError):
        pass
    try:
        with open("/etc/localtime", "rb") as f:
            return ZoneInfo.from_file(f, key="localtime")
    except Exception:
        return ZoneInfo("UTC")
