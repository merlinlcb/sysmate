"""mate-setup -- connect mate to your mail accounts and calendar.

  mate-setup mail-add          add one account (asks provider, address, app password)
  mate-setup mail-list         show configured accounts (no secrets)
  mate-setup mail-remove NAME  forget an account and its stored password/token
  mate-setup outlook-login NAME   one-time Microsoft sign-in for an Outlook account
  mate-setup calendar          connect the Nextcloud calendar (app password)
  mate-setup paperclip         connect the Paperclip agent board (API key)
  mate-setup test              check every account and the calendar can log in

Passwords are read with a hidden prompt and stored in ~/.config/sysmate/ with
mode 600. They are never shown to the model.
"""

# Layout: the first half is plain functions with no input()/print() -- app.py's
# /api/setup/* endpoints (the Mate Browser settings page) call them. The CLI at the
# bottom is a thin prompt layer over the same functions and prints what it always did.

import getpass
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import site_conf  # noqa: E402

VPY = str(HERE / ".venv/bin/python")
CONF = Path(os.path.expanduser("~/.config/sysmate"))
MAIL = CONF / "mail"
ACCOUNTS = MAIL / "accounts.json"
CAL_CONF = CONF / "calendar.json"
CAL_SECRET = CONF / "calendar.secret"
PAPERCLIP_TOKEN = CONF / "paperclip-token"
_NC = str(site_conf.get("nextcloud_url")).rstrip("/")
DEFAULT_CAL_URL = (_NC if _NC.endswith("/remote.php/dav") else _NC + "/remote.php/dav") if _NC else ""

PROVIDERS = ("purelymail", "gmail", "outlook", "other")
HELP = {
    "purelymail": "Purelymail: Settings -> Security -> App passwords (or use your account password).",
    "gmail": "Gmail: needs 2-Step Verification on. Then https://myaccount.google.com/apppasswords -> "
             "create one named 'mate'. Paste the 16 letters (spaces don't matter).",
    "outlook": "Outlook.com/Hotmail: Microsoft no longer accepts passwords over IMAP. You need an "
               "Azure app registration (free, one time, shared by all your Outlook accounts) -- see "
               "the 'Outlook' section of ~/sysmate/README.md -- then paste its Application (client) ID.",
}
OTHER_HELP = "Other: you'll need the IMAP and SMTP server names."
CAL_HELP = (f"Nextcloud: open {_NC or 'your Nextcloud'} -> Settings -> Security -> 'Create new app "
            "password', name it 'mate'.")
_PC = str(site_conf.get("paperclip.url")).rstrip("/")
PAPERCLIP_HELP = (f"Paperclip: create an API key for mate in Paperclip ({_PC + ', ' if _PC else ''}your board's "
                  "API keys), then paste it here.")

EMAIL_RE = r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}"
NAME_RE = r"[A-Za-z0-9_-]{1,40}"
CLIENT_ID_RE = r"[0-9a-fA-F-]{36}"
HOST_RE = r"[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?"
SLUG_RE = r"[A-Za-z0-9_.@-]{1,100}"


class SetupError(Exception):
    """A user-fixable problem (bad input, duplicate name...). The message is safe to show."""


# --------------------------------------------------------------------------- storage

def load():
    return json.loads(ACCOUNTS.read_text()) if ACCOUNTS.exists() else {"accounts": []}


def save(d):
    MAIL.mkdir(parents=True, exist_ok=True)
    os.chmod(CONF, 0o700)
    os.chmod(MAIL, 0o700)
    ACCOUNTS.write_text(json.dumps(d, indent=2))
    os.chmod(ACCOUNTS, 0o600)


def write_secret(path: Path, value: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value.strip() + "\n")
    os.chmod(path, 0o600)  # O_CREAT's mode only applies to new files


def _run(argv, timeout=120):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout} s"


def _check(value, pattern, what):
    value = (value or "").strip()
    if not value or not re.fullmatch(pattern, value):
        raise SetupError(f"{what} doesn't look right")
    return value


def _clean_secret(value, what):
    value = value or ""
    if not value.strip():
        raise SetupError(f"no {what} given; nothing saved")
    if any(ord(ch) < 32 for ch in value.strip()) or len(value) > 4096:
        raise SetupError(f"that {what} has characters a {what} can't have")
    return value


# --------------------------------------------------------------------------- mail

def provider_help(provider):
    return HELP.get(provider, OTHER_HELP)


def suggest_name(user, provider):
    return re.sub(r"[^a-z0-9]+", "-", user.split("@")[0].lower())[:20] + "-" + provider[:5]


def previous_client_id():
    return next((a.get("client_id") for a in load()["accounts"] if a.get("client_id")), None)


def has_credentials(name):
    return (MAIL / f"{name}.secret").exists() or (MAIL / f"{name}.token.json").exists()


def list_accounts():
    """Configured accounts without secrets: name, provider, user, has_credentials (+imap/smtp for 'other')."""
    out = []
    for a in load()["accounts"]:
        row = {k: a[k] for k in ("name", "provider", "user", "imap", "smtp") if k in a}
        row["has_credentials"] = has_credentials(a["name"])
        out.append(row)
    return out


def add_account(provider, user, name, password=None, imap=None, smtp=None, client_id=None, strict=False):
    """Save one account (+ its app password). Returns the stored entry (no secret).

    strict=True (the HTTP API) also checks the free-text fields the CLI never checked.
    Outlook accounts are saved without credentials; sign in with outlook_login/OutlookLogin.
    """
    d = load()
    if provider not in PROVIDERS:
        raise SetupError("provider must be one of " + ", ".join(PROVIDERS))
    user = _check(user, EMAIL_RE, "email address")
    name = _check(name, NAME_RE, "account name (letters, digits, - and _)")
    if any(a["name"] == name for a in d["accounts"]):
        raise SetupError(f"{name} already exists; remove it first with: mate-setup mail-remove {name}")
    acct = {"name": name, "provider": provider, "user": user}
    if provider == "other":
        if strict:
            imap, smtp = _check(imap, HOST_RE, "IMAP server"), _check(smtp, HOST_RE, "SMTP server")
        acct["imap"], acct["smtp"], acct["auth"] = imap, smtp, "password"
    if provider == "outlook":
        acct["client_id"] = _check(client_id, CLIENT_ID_RE, "Azure Application (client) ID")
    else:
        pw = (_clean_secret(password, "password") if strict else password).replace(" ", "")
        write_secret(MAIL / f"{name}.secret", pw)
    d["accounts"].append(acct)
    save(d)
    return acct


def remove_account(name):
    d = load()
    found = any(a["name"] == name for a in d["accounts"])
    d["accounts"] = [a for a in d["accounts"] if a["name"] != name]
    save(d)
    for suffix in (".secret", ".token.json"):
        p = MAIL / f"{name}{suffix}"
        if p.exists():
            p.unlink()
    return found


def _test_account_raw(name):
    rc, out, err = _run([VPY, str(HERE / "mailtool.py"), "list", name, "inbox", "--limit", "1"])
    lines = (out + err).strip().splitlines()
    return rc, (" | ".join(lines[1:2]) if rc == 0 else " ".join(lines[-2:]))


def test_account(name):
    """Log in and list one inbox message. Returns (ok, one-line summary).

    mailtool exits 0 even when the login fails; it marks that account's error with '!'.
    """
    rc, line = _test_account_raw(name)
    failed = rc != 0 or line.lstrip().startswith("!")
    return not failed, line.strip().removeprefix("! ").strip()


class OutlookLogin:
    """Microsoft device-code sign-in run in the background, for the GUI.

    Runs `mailtool.py login NAME` (the same code the CLI uses), reads the code and the
    link from its first line, and lets the caller poll until it signs in or fails.
    """
    CMD = [VPY, str(HERE / "mailtool.py"), "login"]  # tests swap this

    def __init__(self, name):
        self.name = name
        self.state = "starting"     # starting -> waiting -> testing -> ok | failed
        self.code = self.url = ""
        self.message = ""
        self.detail = ""
        self.started = time.time()
        self._ready = threading.Event()
        self._proc = None

    def start(self, timeout=30):
        self._proc = subprocess.Popen(self.CMD + [self.name], stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True)
        threading.Thread(target=self._watch, daemon=True).start()
        self._ready.wait(timeout)
        if self.state == "starting":
            self.cancel()
            self.state, self.detail = "failed", "Microsoft didn't answer in time"
        return self

    def _watch(self):
        lines = []
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            lines.append(line)
            if self.state == "starting":
                m = re.search(r"(https://\S+?)[.,]?\s.*?code\s+([A-Z0-9-]{6,})", line)
                if m:
                    self.url, self.code, self.message = m.group(1), m.group(2), line
                    self.state = "waiting"
                    self._ready.set()
        rc = self._proc.wait()
        last = lines[-1] if lines else ""
        if self.state == "cancelled":
            pass
        elif rc == 0 and last.startswith("signed in"):
            self.state = "testing"
            self._ready.set()
            ok, self.detail = test_account(self.name)
            self.state = "ok" if ok else "failed"
        else:
            self.state = "failed"
            detail = last.removeprefix("failed: ").split(" Trace ID:")[0]
            self.detail = detail or f"sign-in exited with {rc}"
        self._ready.set()

    def cancel(self):
        if self._proc and self._proc.poll() is None:
            self.state = "cancelled"
            self._proc.terminate()

    def status(self):
        return {"name": self.name, "state": self.state, "code": self.code, "url": self.url,
                "message": self.message, "detail": self.detail}


# --------------------------------------------------------------------------- calendar

def calendar_status():
    conf = json.loads(CAL_CONF.read_text()) if CAL_CONF.exists() else {}
    return {"configured": CAL_CONF.exists() and CAL_SECRET.exists(), "has_secret": CAL_SECRET.exists(),
            "url": conf.get("url", ""), "user": conf.get("user", ""),
            "calendars": conf.get("calendars", []), "write_calendar": conf.get("write_calendar", "")}


def normalize_dav_url(url):
    url = (url or "").strip().rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[^\s]*)?", url):
        raise SetupError("Nextcloud address doesn't look right (it should start with https://)")
    return url if url.endswith("/remote.php/dav") else url + "/remote.php/dav"


def calendar_connect(user, password, url=DEFAULT_CAL_URL, strict=False):
    """Store the app password and a starter calendar.json (reads/writes 'personal')."""
    if strict:
        user = _check(user, r"[^\s/]{1,100}", "Nextcloud username")
        password = _clean_secret(password, "password")
    if not url:
        raise SetupError("Enter your Nextcloud address first")
    write_secret(CAL_SECRET, password)
    conf = {"url": url, "user": user, "calendars": ["personal"], "write_calendar": "personal"}
    CAL_CONF.write_text(json.dumps(conf, indent=2))
    return conf


def calendar_list():
    """Ask Nextcloud for the calendars. Returns (ok, raw output, [(slug, label)])."""
    rc, out, err = _run([VPY, str(HERE / "caltool.py"), "calendars"])
    cals = []
    for ln in out.splitlines():
        if ln.strip():
            slug, _, label = ln.partition("  —  ")
            cals.append((slug.split()[0], re.sub(r" \((read|write)\)$", "", label) or slug))
    return rc == 0, out or err, cals


def calendar_choose(read, write, strict=False):
    """Set which calendars mate reads and which one new events go into."""
    conf = json.loads(CAL_CONF.read_text())
    read = [c.strip() for c in read if c.strip()]
    if strict:
        for c in read + [write]:
            _check(c, SLUG_RE, "calendar name")
    conf["calendars"] = read
    conf["write_calendar"] = write
    CAL_CONF.write_text(json.dumps(conf, indent=2))
    return conf


def calendar_test():
    """Returns (ok, one-line summary) the same way `mate-setup test` prints it."""
    rc, out, err = _run([VPY, str(HERE / "caltool.py"), "events", "--days", "1"])
    return (True, (out.splitlines() or ["ok"])[0]) if rc == 0 else (False, err.strip())


# --------------------------------------------------------------------------- paperclip

def paperclip_status():
    return {"configured": PAPERCLIP_TOKEN.exists()}


def paperclip_save(key):
    write_secret(PAPERCLIP_TOKEN, _clean_secret(key, "API key").strip())


def paperclip_test():
    """Returns (ok, output of `papertool.py agents`)."""
    rc, out, err = _run([VPY, str(HERE / "papertool.py"), "agents"])
    return rc == 0, (out or err).strip()


def paperclip_remove():
    if PAPERCLIP_TOKEN.exists():
        PAPERCLIP_TOKEN.unlink()


# --------------------------------------------------------------------------- CLI

def ask(prompt, default=None, pattern=None):
    while True:
        v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip() or (default or "")
        if v and (not pattern or re.fullmatch(pattern, v)):
            return v
        print("  that doesn't look right, try again")


def mail_add():
    d = load()
    provider = ask("Provider (purelymail / gmail / outlook / other)", "purelymail",
                   r"purelymail|gmail|outlook|other")
    print("  " + provider_help(provider))
    user = ask("Email address", pattern=EMAIL_RE)
    name = ask("Short name for this account (letters, digits, -)", suggest_name(user, provider), NAME_RE)
    if any(a["name"] == name for a in d["accounts"]):
        print(f"  {name} already exists; remove it first with: mate-setup mail-remove {name}")
        return
    imap = smtp = client_id = pw = None
    if provider == "other":
        imap = ask("IMAP server (port 993, SSL)")
        smtp = ask("SMTP server (port 587, STARTTLS)")
    if provider == "outlook":
        client_id = ask("Azure Application (client) ID", previous_client_id(), CLIENT_ID_RE)
    else:
        pw = getpass.getpass("App password (hidden): ").replace(" ", "")
        if not pw:
            print("  no password given; nothing saved")
            return
    try:
        add_account(provider, user, name, password=pw, imap=imap, smtp=smtp, client_id=client_id)
    except SetupError as e:
        print(f"  {e}")
        return
    print(f"  saved {name}.")
    if provider == "outlook":
        print(f"  now signing in to Microsoft for {user}...")
        outlook_login(name)
    else:
        test_one(name)


def mail_list():
    for a in list_accounts():
        print(f"  {a['name']:<28} {a['provider']:<11} {a['user']:<36} "
              f"{'ok' if a['has_credentials'] else 'NO CREDENTIALS'}")


def mail_remove(name):
    remove_account(name)
    print(f"  removed {name}")


def outlook_login(name):
    subprocess.run([VPY, str(HERE / "mailtool.py"), "login", name])
    test_one(name)


def test_one(name):
    rc, line = _test_account_raw(name)
    print("  test: " + (line if rc == 0 else "FAILED: " + line))


def calendar():
    print(CAL_HELP)
    url = DEFAULT_CAL_URL or normalize_dav_url(ask("Nextcloud address (https://...)", "", r"https?://\S+"))
    user = ask("Nextcloud username", site_conf.get("calendar_user") or None)
    pw = getpass.getpass("App password (hidden): ").strip()
    if not pw:
        return print("  nothing saved")
    calendar_connect(user, pw, url)
    ok, out, cals = calendar_list()
    print(out)
    if ok:
        slugs = [s for s, _ in cals]
        read = ask("Calendars mate should READ (comma-separated)", ",".join(slugs))
        write = ask("Calendar new events go into", "personal" if "personal" in slugs else slugs[0])
        calendar_choose(read.split(","), write)
        print("  calendar connected.")


def paperclip():
    print(PAPERCLIP_HELP)
    tok = getpass.getpass("Paperclip API key (hidden): ").strip()
    if not tok:
        return print("  nothing saved")
    paperclip_save(tok)
    rc, out, err = _run([VPY, str(HERE / "papertool.py"), "agents"], timeout=None)
    print(out or err)


def test_all():
    for a in load()["accounts"]:
        print(f"{a['name']}:")
        test_one(a["name"])
    ok, line = calendar_test()
    print("calendar: " + line)


def main(argv):
    try:
        if argv[:1] == ["mail-add"]:
            mail_add()
        elif argv[:1] == ["mail-list"]:
            mail_list()
        elif argv[:1] == ["mail-remove"] and len(argv) == 2:
            mail_remove(argv[1])
        elif argv[:1] == ["outlook-login"] and len(argv) == 2:
            outlook_login(argv[1])
        elif argv[:1] == ["calendar"]:
            calendar()
        elif argv[:1] == ["paperclip"]:
            paperclip()
        elif argv[:1] == ["test"]:
            test_all()
        else:
            print(__doc__)
    except (KeyboardInterrupt, EOFError):
        print("\n  cancelled")


if __name__ == "__main__":
    main(sys.argv[1:])
