#!/usr/bin/python3
"""Desktop-session helper for SysMate (KDE Plasma 6 / KWin Wayland).

Run with the HOST's system python (/usr/bin/python3), which has dbus-python
and PyGObject; SysMate's venv has neither. SysMate calls this with a fixed
argv -- every argument is validated here as well as in tools.py.

KWin scripts cannot print anywhere readable (their print() goes to a logging
category that is off by default), so each script reports back by calling
`callDBus` on a short-lived D-Bus name this process owns.

    desk.py windows
    desk.py window <internalId> focus|minimize|restore|close|fullscreen|maximize
    desk.py media status|play-pause|play|pause|next|previous|stop
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import deskdata  # noqa: E402

try:
    import dbus
    import dbus.mainloop.glib
    import dbus.service
    from gi.repository import GLib
except ImportError:  # apps/games still work without them
    dbus = None


if dbus is not None:
    class Sink(dbus.service.Object):
        def __init__(self, bus, loop):
            super().__init__(bus, "/")
            self.loop = loop
            self.payload: str | None = None

        @dbus.service.method("org.merlin.SysMateDesk", in_signature="s", out_signature="")
        def put(self, text):
            self.payload = str(text)
            self.loop.quit()

SINK_NAME = "org.merlin.SysMateDesk"
UUID_RE = re.compile(r"^\{?[0-9a-fA-F-]{36}\}?$")
WINDOW_ACTIONS = ("focus", "minimize", "restore", "close", "fullscreen", "maximize")
MEDIA_ACTIONS = ("status", "play-pause", "play", "pause", "next", "previous", "stop")


def die(msg: str, code: int = 2) -> None:
    print(msg, file=sys.stderr)
    sys.exit(code)


def run_kwin(js_body: str, timeout_ms: int = 4000) -> str:
    """Run a KWin script whose last act is report(<string>); return that string."""
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus()
    loop = GLib.MainLoop()
    name = dbus.service.BusName(SINK_NAME, bus, do_not_queue=True)  # noqa: F841 (keep alive)
    sink = Sink(bus, loop)

    script = (
        "function report(s) { callDBus('%s', '/', '%s', 'put', String(s)); }\n"
        "try {\n%s\n} catch (e) { report('ERROR ' + e); }\n" % (SINK_NAME, SINK_NAME, js_body)
    )
    tag = "sysmate-" + uuid.uuid4().hex[:8]
    fd, path = tempfile.mkstemp(prefix="sysmate-kwin-", suffix=".js")
    with os.fdopen(fd, "w") as fh:
        fh.write(script)

    kwin = bus.get_object("org.kde.KWin", "/Scripting")
    scripting = dbus.Interface(kwin, "org.kde.kwin.Scripting")
    try:
        sid = int(scripting.loadScript(path, tag, signature="ss"))
        obj = bus.get_object("org.kde.KWin", f"/Scripting/Script{sid}")
        GLib.timeout_add(timeout_ms, loop.quit)
        dbus.Interface(obj, "org.kde.kwin.Script").run()
        loop.run()
    finally:
        try:
            scripting.unloadScript(tag)
        except dbus.DBusException:
            pass
        os.unlink(path)

    if sink.payload is None:
        die("KWin did not answer (script timed out)", 1)
    if sink.payload.startswith("ERROR "):
        die("KWin script error: " + sink.payload[6:], 1)
    return sink.payload


def cmd_windows() -> None:
    raw = run_kwin("""
var out = [];
var list = workspace.windowList();
for (var i = 0; i < list.length; i++) {
  var w = list[i];
  if (!w.normalWindow || w.skipTaskbar) continue;
  out.push({id: w.internalId.toString(), title: w.caption, app: w.resourceClass,
            pid: w.pid, active: w === workspace.activeWindow, minimized: w.minimized,
            fullscreen: w.fullScreen, desktop_output: w.output ? w.output.name : ''});
}
report(JSON.stringify(out));
""")
    wins = json.loads(raw)
    if not wins:
        print("No normal windows open.")
        return
    for w in wins:
        flags = [f for f, on in (("ACTIVE", w["active"]), ("minimized", w["minimized"]),
                                 ("fullscreen", w["fullscreen"])) if on]
        print(f"{w['id']}  app={w['app']}  pid={w['pid']}  screen={w['desktop_output']}"
              f"{'  [' + ', '.join(flags) + ']' if flags else ''}\n    {w['title'][:120]}")


def cmd_window(wid: str, action: str) -> None:
    if not UUID_RE.match(wid):
        die(f"bad window id {wid!r}; take one from the windows list")
    if action not in WINDOW_ACTIONS:
        die(f"action must be one of {', '.join(WINDOW_ACTIONS)}")
    wid = wid if wid.startswith("{") else "{" + wid + "}"
    ops = {
        "focus": "w.minimized = false; workspace.activeWindow = w;",
        "minimize": "w.minimized = true;",
        "restore": "w.minimized = false; workspace.activeWindow = w;",
        "close": "w.closeWindow();",
        "fullscreen": "w.fullScreen = !w.fullScreen;",
        "maximize": "w.setMaximize(true, true); workspace.activeWindow = w;",
    }
    raw = run_kwin("""
var target = null, list = workspace.windowList();
for (var i = 0; i < list.length; i++) if (list[i].internalId.toString() === %s) target = list[i];
if (!target) { report('NOTFOUND'); } else { var w = target; %s report('OK ' + w.caption); }
""" % (json.dumps(wid), ops[action]))
    if raw == "NOTFOUND":
        die(f"no window with id {wid} (it may have closed); list windows again", 1)
    print(f"{action}: {raw[3:]}")


# ---------------------------------------------------------------- media (MPRIS)

def _players(bus):
    names = [str(n) for n in bus.list_names() if str(n).startswith("org.mpris.MediaPlayer2.")]
    out = []
    for n in names:
        try:
            props = dbus.Interface(bus.get_object(n, "/org/mpris/MediaPlayer2"),
                                   "org.freedesktop.DBus.Properties")
            status = str(props.Get("org.mpris.MediaPlayer2.Player", "PlaybackStatus"))
            meta = props.Get("org.mpris.MediaPlayer2.Player", "Metadata")
            title = str(meta.get("xesam:title", ""))
            artist = ", ".join(str(a) for a in meta.get("xesam:artist", []) or [])
            out.append((n, status, title, artist, props))
        except dbus.DBusException:
            continue
    return out


def cmd_media(action: str) -> None:
    if action not in MEDIA_ACTIONS:
        die(f"action must be one of {', '.join(MEDIA_ACTIONS)}")
    bus = dbus.SessionBus()
    players = _players(bus)
    if not players:
        print("No media players are running (nothing exposes MPRIS).")
        return
    if action == "status":
        for n, status, title, artist, _ in players:
            print(f"{n.split('.', 3)[-1]}: {status}  {title}{' — ' + artist if artist else ''}")
        return
    # act on the playing player first, else the first one
    players.sort(key=lambda p: p[1] != "Playing")
    n, status, title, artist, _ = players[0]
    method = {"play-pause": "PlayPause", "play": "Play", "pause": "Pause",
              "next": "Next", "previous": "Previous", "stop": "Stop"}[action]
    player = dbus.Interface(bus.get_object(n, "/org/mpris/MediaPlayer2"),
                            "org.mpris.MediaPlayer2.Player")
    getattr(player, method)()
    print(f"{method} sent to {n.split('.', 3)[-1]} (was {status}: {title})")


def cmd_apps(query: str) -> None:
    hits = deskdata.search_apps(query)
    if not hits:
        print(f"No installed app matches {query!r}. Try a shorter or different word.")
        return
    for did, a in hits:
        extra = a["generic"] or a["comment"]
        print(f"{did}  —  {a['name']}{'  (' + extra[:70] + ')' if extra else ''}")


def cmd_games(query: str) -> None:
    games = deskdata.steam_games()
    q = query.lower().strip()
    hits = sorted(((i, n) for i, n in games.items() if q in n.lower()), key=lambda x: x[1].lower())
    running = deskdata.running_game()
    if running:
        print(f"RUNNING NOW: {running}\n")
    if not hits:
        print(f"No installed Steam game matches {query!r} ({len(games)} installed).")
        return
    for i, n in hits[:40]:
        print(f"{i:>8}  {n}")


def main(argv: list[str]) -> None:
    if not argv:
        die(__doc__)
    cmd, rest = argv[0], argv[1:]
    if cmd == "apps" and len(rest) <= 1:
        cmd_apps(rest[0] if rest else "")
    elif cmd == "games" and len(rest) <= 1:
        cmd_games(rest[0] if rest else "")
    elif cmd == "windows" and not rest:
        cmd_windows()
    elif cmd == "window" and len(rest) == 2:
        cmd_window(rest[0], rest[1])
    elif cmd == "media" and len(rest) == 1:
        cmd_media(rest[0])
    else:
        die(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
