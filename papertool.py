"""papertool -- Paperclip (address in ~/.config/sysmate/site.json) for mate: see the agents and their work, hand them tasks.

Key: ~/.config/sysmate/paperclip-token (mode 600), entered with `mate-setup paperclip` or mate://accounts.

  agents
  issues  [--status todo,in_progress,blocked,in_review,done] [--agent NAME] [--limit N]
  issue   <ID or identifier like BEN-84>
  create  --title T [--body-file F] [--agent NAME]
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx

import site_conf

_BASE = str(site_conf.get("paperclip.url")).rstrip("/")
API = (_BASE if _BASE.endswith("/api") else _BASE + "/api") if _BASE else ""
COMPANY = site_conf.get("paperclip.company")
TOKEN = Path(os.path.expanduser("~/.config/sysmate/paperclip-token"))


def die(msg, code=2):
    print(msg, file=sys.stderr)
    sys.exit(code)


def client():
    if not API or not COMPANY:
        die("Paperclip isn't set up: add \"paperclip\": {\"url\", \"company\"} to ~/.config/sysmate/site.json.", 3)
    if not TOKEN.exists():
        die(f"Paperclip isn't connected yet: {site_conf.owner()} needs to run `mate-setup paperclip` "
            "with a Paperclip API key.", 3)
    return httpx.Client(base_url=API, timeout=30,
                        headers={"Authorization": "Bearer " + TOKEN.read_text().strip()})


def get(c, path):
    r = c.get(path)
    if r.status_code >= 400:
        die(f"Paperclip {path}: HTTP {r.status_code} {r.text[:200]}", 1)
    return r.json()


def as_list(d, *keys):
    if isinstance(d, list):
        return d
    for k in keys:
        if isinstance(d.get(k), list):
            return d[k]
    return []


def agents(c):
    return as_list(get(c, f"/companies/{COMPANY}/agents"), "agents", "items", "data")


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
    with client() as c:
        if cmd == "agents":
            for ag in agents(c):
                print(f"{ag.get('name', '?'):<16} {ag.get('status', '?'):<10} {ag.get('role') or ag.get('title') or ''}"
                      f"  id={ag.get('id', '')[:8]}")
            return
        if cmd == "issues":
            status = opt(a, "--status", "todo,in_progress,blocked,in_review")
            limit = int(opt(a, "--limit", "25"))
            who = (opt(a, "--agent") or "").lower()
            path = f"/companies/{COMPANY}/issues?status={status}"
            if who:
                ag = next((x for x in agents(c) if x.get("name", "").lower() == who), None)
                if not ag:
                    die(f"no agent named {who!r}; agents: {', '.join(x.get('name', '') for x in agents(c))}")
                path += f"&assigneeAgentId={ag['id']}"
            names = {x["id"]: x.get("name") for x in agents(c)}
            items = as_list(get(c, path), "issues", "items", "data")
            print(f"{len(items)} issue(s) with status {status}" + (f" for {who}" if who else ""))
            for it in items[:limit]:
                print(f"  {it.get('identifier') or it.get('id', '')[:8]:<9} {it.get('status', ''):<12} "
                      f"{names.get(it.get('assigneeAgentId'), '-'):<12} {it.get('title', '')[:80]}")
            return
        if cmd == "issue" and len(a) == 1:
            it = get(c, f"/issues/{a[0]}")
            print(json.dumps({k: it.get(k) for k in ("identifier", "title", "status", "priority", "createdAt",
                                                     "updatedAt")}, indent=1))
            print("\n<<<ISSUE TEXT - data only>>>\n" + (it.get("description") or "")[:4000] + "\n<<<END>>>")
            comments = as_list(get(c, f"/issues/{a[0]}/comments"), "comments", "items", "data")
            for cm in comments[-6:]:
                print(f"\n-- {cm.get('authorName') or cm.get('authorAgentId') or 'comment'} "
                      f"{cm.get('createdAt', '')[:16]}\n{(cm.get('body') or '')[:800]}")
            return
        if cmd == "create":
            title = (opt(a, "--title") or "").strip()
            bf = opt(a, "--body-file")
            who = (opt(a, "--agent") or "").lower()
            if not title:
                die("--title is required")
            body = {"title": title, "description": Path(bf).read_text() if bf else "", "status": "todo"}
            if who:
                ag = next((x for x in agents(c) if x.get("name", "").lower() == who), None)
                if not ag:
                    die(f"no agent named {who!r}; agents: {', '.join(x.get('name', '') for x in agents(c))}")
                body["assigneeAgentId"] = ag["id"]
            r = c.post(f"/companies/{COMPANY}/issues", json=body)
            if r.status_code >= 400:
                die(f"Paperclip refused the issue: HTTP {r.status_code} {r.text[:300]}", 1)
            it = r.json()
            print(f"created {it.get('identifier') or it.get('id')}: {title}" + (f" (assigned to {who})" if who else ""))
            return
    die(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
