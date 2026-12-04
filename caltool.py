"""caltool -- Nextcloud calendar (CalDAV) + phone reminders (ntfy) for SysMate / mate.

Config:  ~/.config/sysmate/calendar.json  {"url", "user", "calendars": [...], "write_calendar"}
Secret:  ~/.config/sysmate/calendar.secret  (Nextcloud app password, mode 600)
ntfy:    server, topic, user and password file from ~/.config/sysmate/site.json (site_conf.py)

Reminders are handed to the ntfy SERVER with a delivery time (`At` header), so
they arrive even while the desktop is asleep. ntfy holds messages at most 3
days ahead, so later ones wait in ~/.config/sysmate/reminders.json until
`sync` (timer: boot, resume, every 6 h) hands them over.

  calendars
  events   [--days N] [--start YYYY-MM-DD] [--search TEXT]
  add      --title T --start ISO [--minutes N | --all-day] [--calendar C] [--location L] [--remind M]
  delete   <uid> [--calendar C]
  remind   --at ISO --text T
  reminders
  cancel   <reminder-id>
  sync                      (calendar heads-ups + due reminders -> ntfy)
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import sys
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

import site_conf

TZ = site_conf.tz()
CONF = Path(os.path.expanduser("~/.config/sysmate"))
CAL_CONF = CONF / "calendar.json"
CAL_SECRET = CONF / "calendar.secret"
REMINDERS = CONF / "reminders.json"
NTFY_URL = str(site_conf.get("ntfy.url")).rstrip("/")
NTFY_TOPIC = site_conf.get("ntfy.topic", "mate-reminders")
NTFY_USER = site_conf.get("ntfy.user")
NTFY_PASS = site_conf.path("ntfy.password_file")
NTFY_MAX_AHEAD = dt.timedelta(days=2, hours=23)   # server limit is 3 days
DEFAULT_HEADS_UP_MIN = 30


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


# ------------------------------------------------------------------ caldav

def conf():
    if not CAL_CONF.exists() or not CAL_SECRET.exists():
        die(f"Calendar not connected yet: needs {CAL_CONF} and {CAL_SECRET} (Nextcloud app password). "
            f"See README 'Calendar'.", 3)
    c = json.loads(CAL_CONF.read_text())
    if not c.get("url"):
        base = str(site_conf.get("nextcloud_url")).rstrip("/")
        if not base:
            die("Calendar has no Nextcloud address: run `mate-setup calendar` again.", 3)
        c["url"] = base if base.endswith("/remote.php/dav") else base + "/remote.php/dav"
    if not c.get("user"):
        c["user"] = site_conf.get("calendar_user") or die("Calendar has no username: run `mate-setup calendar` again.", 3)
    c.setdefault("calendars", ["personal"])
    c.setdefault("write_calendar", c["calendars"][0])
    return c


def client(c):
    return httpx.Client(timeout=25, auth=(c["user"], CAL_SECRET.read_text().strip()))


def cal_url(c, cal):
    return f"{c['url']}/calendars/{c['user']}/{cal}/"


def utc(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def parse_dt(v):
    v = v.strip()
    if len(v) == 8:
        return dt.datetime.strptime(v, "%Y%m%d").replace(tzinfo=TZ), True
    if v.endswith("Z"):
        return dt.datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).astimezone(TZ), False
    return dt.datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=TZ), False


def parse_events(ics, cal):
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", re.sub(r"\r?\n[ \t]", "", ics), re.S):
        ev = {"calendar": cal}
        for line in block.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            name = k.split(";")[0]
            if name in ("DTSTART", "DTEND"):
                t, allday = parse_dt(v)
                ev[name.lower()] = t
                ev["all_day"] = allday
            elif name in ("SUMMARY", "LOCATION", "UID"):
                ev[name.lower()] = v.replace("\\,", ",").replace("\\;", ";").replace("\\n", " ").strip()
        if "dtstart" in ev:
            out.append(ev)
    return out


def list_calendars(c):
    body = ('<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:prop><D:displayname/>'
            '<D:resourcetype/></D:prop></D:propfind>')
    with client(c) as h:
        r = h.request("PROPFIND", f"{c['url']}/calendars/{c['user']}/", content=body,
                      headers={"Depth": "1", "Content-Type": "application/xml"})
    r.raise_for_status()
    out = []
    for resp in re.findall(r"<d:response>(.*?)</d:response>", r.text, re.S | re.I):
        href = re.search(r"<d:href>(.*?)</d:href>", resp, re.I)
        if not href or "calendar" not in resp.lower().split("resourcetype", 1)[-1][:200]:
            continue
        slug = href.group(1).rstrip("/").rsplit("/", 1)[-1]
        name = re.search(r"<d:displayname>(.*?)</d:displayname>", resp, re.I)
        if slug and slug not in ("inbox", "outbox", "trashbin"):
            out.append((slug, name.group(1) if name else slug))
    return out


def events(c, start, end, cals=None):
    body = f"""<?xml version="1.0"?>
<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
 <D:prop><C:calendar-data><C:expand start="{utc(start)}" end="{utc(end)}"/></C:calendar-data></D:prop>
 <C:filter><C:comp-filter name="VCALENDAR"><C:comp-filter name="VEVENT">
  <C:time-range start="{utc(start)}" end="{utc(end)}"/></C:comp-filter></C:comp-filter></C:filter>
</C:calendar-query>"""
    found = []
    with client(c) as h:
        for cal in cals or c["calendars"]:
            r = h.request("REPORT", cal_url(c, cal), content=body,
                          headers={"Depth": "1", "Content-Type": "application/xml"})
            if r.status_code >= 400:
                die(f"calendar {cal}: HTTP {r.status_code}", 1)
            for data in re.findall(r"<(?:\w+:)?calendar-data[^>]*>(.*?)</(?:\w+:)?calendar-data>", r.text, re.S):
                found += parse_events(data.replace("&#13;", "").replace("&lt;", "<").replace("&gt;", ">")
                                      .replace("&amp;", "&"), cal)
    found.sort(key=lambda e: e["dtstart"])
    return found


def esc(s):
    return s.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;").replace("\n", "\\n")


def parse_when(s: str) -> dt.datetime:
    try:
        t = dt.datetime.fromisoformat(s.strip())
    except ValueError:
        die(f"time must be ISO like 2026-12-03T15:00 (got {s!r})")
    return t.replace(tzinfo=TZ) if t.tzinfo is None else t.astimezone(TZ)


def fmt(ev):
    if ev.get("all_day"):
        when = ev["dtstart"].strftime("%a %b %d") + "  (all day)"
    else:
        end = ev.get("dtend")
        when = ev["dtstart"].strftime("%a %b %d %H:%M") + (end.strftime("-%H:%M") if end else "")
    loc = f"  @ {ev['location']}" if ev.get("location") else ""
    return f"{when}  {ev.get('summary', '(no title)')}{loc}   [{ev['calendar']} uid={ev.get('uid', '?')}]"


# ------------------------------------------------------------------ ntfy reminders

def load_rem():
    return json.loads(REMINDERS.read_text()) if REMINDERS.exists() else {"pending": [], "sent": {}}


def save_rem(d):
    CONF.mkdir(parents=True, exist_ok=True)
    REMINDERS.write_text(json.dumps(d, indent=1, default=str))


def ntfy_ready() -> bool:
    return bool(NTFY_URL and NTFY_TOPIC)


def ntfy(text, at: dt.datetime | None, title="Reminder", tags="alarm_clock"):
    if not ntfy_ready():
        die("Phone reminders aren't set up: add an \"ntfy\" section (url, topic, user, password_file) "
            "to ~/.config/sysmate/site.json.", 3)
    headers = {"Title": title.encode("utf-8").decode("latin-1", "replace"), "Tags": tags}
    if NTFY_USER and NTFY_PASS:
        pw = NTFY_PASS.read_text().strip()
        headers["Authorization"] = "Basic " + base64.b64encode(f"{NTFY_USER}:{pw}".encode()).decode()
    if at is not None:
        headers["At"] = str(int(at.timestamp()))
    r = httpx.post(f"{NTFY_URL}/{NTFY_TOPIC}", content=text.encode(), headers=headers, timeout=15)
    if r.status_code >= 400:
        die(f"ntfy refused the reminder: HTTP {r.status_code} {r.text[:200]}", 1)


def hand_over(d, now):
    """Send every pending reminder that is due within ntfy's window."""
    sent = 0
    for r in list(d["pending"]):
        at = dt.datetime.fromisoformat(r["at"])
        if at - now <= NTFY_MAX_AHEAD:
            ntfy(r["text"], at if at > now else None, r.get("title", "Reminder"))
            d["pending"].remove(r)
            d["sent"][r["id"]] = r["at"]
            sent += 1
    return sent


def add_reminder(text, at, title="Reminder", rid=None):
    d = load_rem()
    rid = rid or "r-" + uuid.uuid4().hex[:8]
    if rid in d["sent"] or any(p["id"] == rid for p in d["pending"]):
        return rid, False
    d["pending"].append({"id": rid, "at": at.isoformat(), "text": text, "title": title})
    hand_over(d, dt.datetime.now(TZ))
    save_rem(d)
    return rid, True


# ------------------------------------------------------------------ commands

def opt(a, n, d=None):
    if n in a:
        i = a.index(n)
        v = a[i + 1]
        del a[i:i + 2]
        return v
    return d


def main(argv):
    if not argv:
        die(__doc__)
    cmd, a = argv[0], argv[1:]
    now = dt.datetime.now(TZ)

    if cmd == "remind":
        at, text = parse_when(opt(a, "--at", "")), (opt(a, "--text") or "").strip()
        if not text or len(text) > 500:
            die("--text is required (max 500 chars)")
        if at < now - dt.timedelta(minutes=1):
            die(f"{at:%Y-%m-%d %H:%M} is in the past")
        rid, _ = add_reminder(text, at)
        return print(f"reminder {rid} set for {at:%a %b %d %H:%M}; it will arrive on the phone "
                     f"(ntfy topic {NTFY_TOPIC}) even if the PC is asleep.")
    if cmd == "reminders":
        d = load_rem()
        pend = sorted(d["pending"], key=lambda r: r["at"])
        upcoming = sorted((v, k) for k, v in d["sent"].items() if v >= now.isoformat())
        if not pend and not upcoming:
            return print("No upcoming reminders.")
        for r in pend:
            print(f"{r['id']}  {r['at'][:16]}  {r['text']}   (held locally until within 3 days)")
        for at, rid in upcoming:
            print(f"{rid}  {at[:16]}  (already scheduled on the ntfy server)")
        return
    if cmd == "cancel" and len(a) == 1:
        d = load_rem()
        before = len(d["pending"])
        d["pending"] = [r for r in d["pending"] if r["id"] != a[0]]
        save_rem(d)
        if len(d["pending"]) < before:
            return print(f"cancelled {a[0]}")
        if a[0] in d["sent"]:
            die(f"{a[0]} is already scheduled on the ntfy server and cannot be recalled from here", 1)
        die(f"no reminder {a[0]}", 1)

    if cmd == "sync" and not (ntfy_ready() and CAL_CONF.exists() and CAL_SECRET.exists()):
        return print("sync: nothing to do (calendar or ntfy not set up)")
    c = conf()
    if cmd == "calendars":
        for slug, name in list_calendars(c):
            mark = " (write)" if slug == c["write_calendar"] else " (read)" if slug in c["calendars"] else ""
            print(f"{slug}  —  {name}{mark}")
        return
    if cmd == "events":
        days = int(opt(a, "--days", "7"))
        start = opt(a, "--start")
        s = parse_when(start + "T00:00") if start else now.replace(hour=0, minute=0, second=0, microsecond=0)
        term = (opt(a, "--search") or "").lower()
        evs = [e for e in events(c, s, s + dt.timedelta(days=max(1, min(days, 366))))
               if not term or term in (e.get("summary", "") + " " + e.get("location", "")).lower()]
        print(f"{len(evs)} event(s) {s:%a %b %d} .. {(s + dt.timedelta(days=days)):%a %b %d}"
              + (f" matching {term!r}" if term else ""))
        for e in evs:
            print("  " + fmt(e))
        return
    if cmd == "add":
        title = (opt(a, "--title") or "").strip()
        start = parse_when(opt(a, "--start", ""))
        allday = "--all-day" in a
        minutes = int(opt(a, "--minutes", "60"))
        cal = opt(a, "--calendar", c["write_calendar"])
        loc = opt(a, "--location")
        remind = opt(a, "--remind")
        if not title or len(title) > 200:
            die("--title is required (max 200 chars)")
        uid = f"mate-{uuid.uuid4()}"
        if allday:
            s = f"DTSTART;VALUE=DATE:{start:%Y%m%d}"
            e = f"DTEND;VALUE=DATE:{(start + dt.timedelta(days=1)):%Y%m%d}"
        else:
            s, e = f"DTSTART:{utc(start)}", f"DTEND:{utc(start + dt.timedelta(minutes=minutes))}"
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//mate//EN", "BEGIN:VEVENT", f"UID:{uid}",
                 f"DTSTAMP:{utc(now)}", s, e, f"SUMMARY:{esc(title)}"]
        if loc:
            lines.append(f"LOCATION:{esc(loc)}")
        lines += ["END:VEVENT", "END:VCALENDAR"]
        with client(c) as h:
            r = h.put(cal_url(c, cal) + uid + ".ics", content="\r\n".join(lines) + "\r\n",
                      headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"})
        if r.status_code >= 400:
            die(f"calendar {cal} refused the event: HTTP {r.status_code}", 1)
        when = start.strftime("%a %b %d") + ("" if allday else start.strftime(" %H:%M"))
        print(f"added '{title}' {when} to {cal} (uid={uid})")
        if remind is not None and not allday:
            at = start - dt.timedelta(minutes=int(remind))
            if at > now:
                rid, _ = add_reminder(f"{title} at {start:%H:%M}" + (f" — {loc}" if loc else ""), at,
                                      "Coming up", rid=f"ev-{uid}-{start:%Y%m%d%H%M}")
                print(f"phone reminder {rid} at {at:%a %H:%M}")
        return
    if cmd == "delete" and len(a) >= 1:
        uid = a[0]
        if not re.fullmatch(r"[A-Za-z0-9@._-]{1,200}", uid):
            die("bad uid")
        cal = opt(a[1:], "--calendar", c["write_calendar"])
        with client(c) as h:
            r = h.delete(cal_url(c, cal) + uid + ".ics")
        if r.status_code == 404:
            die(f"no event {uid} in {cal} (events created elsewhere may use a different file name; "
                f"delete those in the Nextcloud calendar)", 1)
        if r.status_code >= 400:
            die(f"delete failed: HTTP {r.status_code}", 1)
        return print(f"deleted {uid} from {cal}")
    if cmd == "sync":
        d = load_rem()
        new = 0
        for e in events(c, now, now + NTFY_MAX_AHEAD):
            if e.get("all_day"):
                at = e["dtstart"].replace(hour=8, minute=0) - dt.timedelta(days=0)
                text = f"Today: {e.get('summary', '')}"
            else:
                at = e["dtstart"] - dt.timedelta(minutes=DEFAULT_HEADS_UP_MIN)
                text = f"{e.get('summary', '')} at {e['dtstart']:%H:%M}" + \
                       (f" — {e['location']}" if e.get("location") else "")
            rid = f"ev-{e.get('uid', '')}-{e['dtstart']:%Y%m%d%H%M}"
            if at > now and rid not in d["sent"] and not any(p["id"] == rid for p in d["pending"]):
                d["pending"].append({"id": rid, "at": at.isoformat(), "text": text, "title": "Coming up"})
                new += 1
        sent = hand_over(d, now)
        cutoff = (now - dt.timedelta(days=14)).isoformat()
        d["sent"] = {k: v for k, v in d["sent"].items() if v >= cutoff}
        save_rem(d)
        return print(f"sync: {new} new calendar heads-up(s), {sent} handed to ntfy, "
                     f"{len(d['pending'])} held for later")
    die(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
