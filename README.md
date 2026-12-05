<div align="center">

# SysMate

**mate: a local AI assistant that looks after your Linux PC, and you.**
It runs on your own model, asks before it changes anything, and never sends your data to a cloud AI.

![platform](https://img.shields.io/badge/platform-Linux%20(systemd)-informational)
![python](https://img.shields.io/badge/Python-3.13-3776AB)
![ollama](https://img.shields.io/badge/models-Ollama-black)
![tools](https://img.shields.io/badge/tools-111-success)
![license](https://img.shields.io/badge/license-MIT-blue)

</div>

---

SysMate is a small FastAPI service, running as a systemd **user** service, that gives a local model
(via [Ollama](https://ollama.com)) a set of purpose-built tools and shows every step to you. You talk
to it in a web UI, in a terminal (`mate`), or in **[Mate Browser](https://github.com/merlinlcb/matebrowser)**,
where it lives in the sidebar and can browse for you.

## What mate can do

| | |
|---|---|
| 🛠️ **System care** | Updates (rpm-ostree aware), services, logs, disks and SMART, Flatpaks, containers, firmware, GPU, network |
| 🖥️ **Desktop** | Windows, apps, volume and audio output, media, clipboard, displays, Steam games, screen lock (KDE Plasma) |
| ✉️ **Mail** | Any number of IMAP accounts (Gmail, Outlook sign-in, others): read, sort, move, safe unsubscribe |
| 📅 **Calendar & reminders** | Nextcloud CalDAV, with reminders pushed to your phone through ntfy |
| 📝 **Documents & charts** | Drafts styled Word/PDF/ODT documents and charts from your data |
| 🌐 **Web** | Browses in hidden Spaces in Mate Browser, signed in as you |
| 🔌 **Everywhere** | An OpenAI-compatible endpoint (`mate-router`) and an MCP server for Open WebUI, Discord bots and coding agents |

## Built to be safe

1. **The model can't invent a command.** It picks a tool by name and fills in *typed parameters*, and
   SysMate builds the command itself. There is no path from model output to a shell string.
2. **Parameters are checked before anything runs.** Closed lists, strict patterns, allowed folders
   only, and credential-looking files are refused.
3. **Every change waits for you.** Anything that modifies the system shows the exact command and
   runs only after you click **Approve**. If you reject it, your note goes back to the model and it
   can't retry. Read-only checks just run.
4. **sudo stays in memory.** When you unlock it, the password is verified and kept only in the
   service's memory: never on disk, never sent to the model, gone when you lock it or restart.
5. **Secrets stay put.** Account passwords and keys live in `~/.config/sysmate/` (mode 600) and are
   never shown to the model. Email and web pages reach the model marked as untrusted data, not instructions.
6. **One heavy model at a time.** mate checks free VRAM and RAM before loading anything, so it
   doesn't freeze your PC or fight a game for the GPU.

## Install

The easiest way is through Mate Browser's installer, which sets up SysMate, its services and the browser:

```bash
git clone https://github.com/merlinlcb/matebrowser.git
cd matebrowser && ./install.sh
```

> **Requirements:** Linux with systemd user services, Python 3.13 (installed for you via `uv`),
> and [Ollama](https://ollama.com) (`./install.sh --with-ollama` can install it). Many system tools
> assume an rpm-ostree desktop (Fedora Atomic / Bazzite) with KDE Plasma; on other distros some
> of them won't apply. **Windows support is planned.**

<details>
<summary><b>Run SysMate on its own</b></summary>

```bash
git clone https://github.com/merlinlcb/sysmate.git ~/sysmate
cd ~/sysmate
uv venv --python 3.13 && uv pip install -r requirements.txt
.venv/bin/python app.py          # then open http://127.0.0.1:8760
```

The unit templates in `units/` (`@SYSMATE_DIR@` = this folder) run it as systemd user services.

</details>

## Using it

| | |
|---|---|
| **Web UI** | <http://127.0.0.1:8760>: chat, live command output, approval cards, a health dashboard |
| **Terminal** | `mate` for an interactive prompt, `mate "is anything failing?"` one-shot, `-n` new chat, `-m` model |
| **Mate Browser** | The sidebar. Plus `mate://accounts` and `mate://models` for setup |
| **Setup** | `mate-setup` (mail, Outlook sign-in, calendar, Paperclip). The same steps are in Mate Browser |
| **Service** | `sysmate start \| stop \| restart \| status \| log \| open \| health` |

## Models

mate works with any Ollama model that calls tools reliably. Picks were made with SysMate's own
benchmark (`bench.py`: real turns, scored on *right tool, right parameters*):

| VRAM | Recommended | Notes |
|---|---|---|
| 16 GB | `gpt-oss:20b` | the default |
| 12 GB | `qwen3:8b` | 15/15 in the bench, ~69 tok/s on a 9070 XT |
| 8 GB | `qwen3:4b` | 13/15, fast |
| CPU only | `qwen3:4b` / `qwen3:8b` | by free RAM |

Mate Browser's first-run wizard measures your hardware and picks for you. Per-lane defaults live
in `~/.config/sysmate/models.json`. An optional second, CPU-only Ollama lane lets mate keep working
while a game has the GPU.

## Settings

All optional, in `~/.config/sysmate/site.json`: your name (`owner`), `timezone`, `nextcloud_url`,
`calendar_user`, `ntfy`, `paperclip`, `homelab`. Anything left out just reports "not configured".

<details>
<summary><b>Files</b></summary>

```
app.py          FastAPI service: dashboard, state, sudo, SSE chat, setup + models API
agent.py        tool-calling loop, routing, approval gate, model lanes
tools.py        the tool registry and all parameter validation
runner.py       subprocess execution, sudo vault, timeouts, output caps
static/         the web UI (no CDN, no build step, no external requests)
mailtool.py     multi-account IMAP          caltool.py    CalDAV + ntfy reminders
doctool.py      documents and charts        docrender.py  markdown -> styled .docx
desk.py         KDE session helper          deskdata.py   desktop entries, Steam library
browsertool.py  Mate Browser control client mate_setup.py setup logic (CLI + API)
model_setup.py  hardware, model catalog, downloads, self-test
mate_router.py  OpenAI-compatible endpoint (:8762)
mcp_server.py   MCP server (:8761)
papertool.py    Paperclip board             site_conf.py  per-user settings
mate, mate-setup, mate-browser, sysmate   command-line wrappers
units/          systemd user unit templates
docs/NOTES.md   the full engineering log: design decisions, benchmarks, gotchas
```

</details>

Adding a tool is one decorated function in `tools.py`. It shows up in the UI and the model's tool list automatically.

## License

[MIT](LICENSE). Use it, change it, share it.
