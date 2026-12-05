# SysMate: engineering notes

The design log behind SysMate, kept as it was written (newest sections near the end). The
front-page overview is [`../README.md`](../README.md). Some sections describe the author's own homelab.


A local web UI that lets an Ollama model inspect and maintain this machine
(Bazzite / Fedora Atomic, Kinoite variant).

Open it at **http://127.0.0.1:8760**

```
sysmate start | stop | restart | status | log | open
```

## What it is

A FastAPI service running as a systemd **user** unit. It gives a local model a
registry of purpose-built maintenance tools and renders the conversation,
the commands, their output, and an approval gate in the browser. Nothing
leaves the machine — the model is your own Ollama instance.

## Safety model

Three properties, in order of importance:

1. **The model cannot invent a command.** It picks a tool by name and supplies
   *typed parameters*. `tools.py` turns those into an `argv` list. There is no
   code path from model output to a shell string, so there is nothing to inject
   into. The only `sh -c` invocations are fixed scripts written by hand in
   `tools.py`.

2. **Parameters are validated before anything runs.** Enums are closed sets,
   unit names and package names must match a regex, mountpoints must appear in
   `/proc/mounts`, and `read_file` is confined to an allowlist of roots with a
   denylist for credential-shaped paths (`/etc/shadow`, `.ssh/id_*`, `.env`,
   anything containing `token`/`secret`/`password`). A rejected parameter is
   reported back to the model as a tool error, not executed.

3. **Every state change stops for you.** Tools are flagged `mutating`. The turn
   suspends, the UI shows the exact command, and nothing runs until you click
   Approve. Rejecting sends your note back to the model and forbids a retry.
   Read-only tools run freely — that is the point.

### sudo

Privileged tools prepend `sudo -S`. The password is verified with `sudo -v`,
then held **in this process's memory only** — never written to disk, never sent
to Ollama, never included in an event sent to the browser, and forgotten when
you lock it or restart the service. `LimitCORE=0` keeps it out of core dumps.

With sudo locked, a privileged tool fails with an explanation instead of
hanging on a password prompt.

### auto-approve

The header toggle disables the approval gate for the session. It exists for
long unattended runs. It is off by default, warns before enabling, and is not
recommended — with it on, the model can reboot, roll back, and remove packages
without asking.

## The tool registry

55 tools across nine categories. Click **tools** in the header for the live
list. Roughly:

| Category | Covers |
|---|---|
| `updates` | rpm-ostree status, check, staged-update diff, upgrade, rollback, pin, layer/unlayer packages, cleanup, `ujust` recipes |
| `services` | list/inspect units, drop-in-aware `systemctl cat`, start/stop/restart/enable, reset-failed, daemon-reload, timers |
| `logs` | journal queries by unit/priority/time/grep, boot errors, journal vacuum |
| `storage` | df, lsblk + fstab, btrfs usage and scrub, largest paths, SMART per-disk and fleet-wide, fstrim |
| `apps` | Flatpak list, updates, update, uninstall unused runtimes, repair |
| `containers` | Podman ps/logs/disk, start/stop/prune, Quadlet definitions, distrobox |
| `hardware` | fwupd status and update, GPU/ROCm state, sensors |
| `network` | interfaces, routes, DNS, NetworkManager, listening sockets |
| `system` | overview, top processes, boot performance, reboot, cancel shutdown |

Adding one is a single decorated function in `tools.py`; it appears in the UI
and the model's schema list automatically.

## Immutable-system awareness

The system prompt tells the model this is an rpm-ostree host, so it prefers
Flatpak → distrobox → layering in that order, checks `ujust` for a supported
recipe before improvising, knows updates are staged until reboot, and knows
rollback is the first move when an update breaks something. It is also seeded
at startup with this machine's real deployment, disk and GPU state, so it
starts grounded rather than guessing.

## Model notes

Default is **`qwen3:8b`** — 7.2 GB, fully GPU-resident, ~69 tok/s.
*(2026-12-04: out of date. The default has been `gpt-oss:20b` since 2026-11-29 and is now set
per lane in `~/.config/sysmate/models.json`; see "Models + serving for Mate Browser". The table
below is still what the model wizard's catalog is built from.)*

Chosen by benchmark (`bench.py`), not by guesswork. Each candidate ran 15 real
SysMate turns with all 55 schemas in context, scored on whether it called the
right tool with the right parameters:

| model | correct | VRAM | on GPU | tok/s |
|---|---|---|---|---|
| **qwen3:8b** | **15/15** | **7.2 G** | **100%** | **69** |
| gemma4:12b | 15/15 | 7.6 G | 100% | 32 |
| qwen3:14b | 15/15 | 11.1 G | 100% | 34 |
| llama3.2:3b | 14/15 | 4.0 G | 100% | 84 |
| qwen3:4b | 13/15 | 4.9 G | 100% | 92 |
| llama3.1:8b | 12/15 | 6.7 G | 100% | 45 |
| qwen3-coder:30b | 14/15 | 1.9 G | **10%** | 7.5 |
| lfm2-8b-a1b | 3/15 | 5.1 G | 100% | 135 |
| qwen2.5-coder:7b | 1/15 | 5.3 G | 100% | 56 |

Notes:

- `qwen3-coder:30b` (the old default) is 18 GB against a 16 GB card, so only
  **10% of it fits on the GPU** — hence 7.5 tok/s. It was never really running
  on the 9070 XT.
- `qwen2.5-coder:7b` and `lfm2-8b-a1b` are near-useless here: they answer in
  prose instead of calling tools. Raw speed is irrelevant if the model will not
  use the tools.
- `qwen3:14b` is the step up if you want better reasoning and can spare 11 GB —
  still fully GPU-resident. Switch models in the header; no restart needed.
- Small models call tools reliably but reason about *fixes* less well. Treat a
  proposed remedy from an 8b as a hypothesis to check, not an instruction.

Re-run the benchmark any time: `.venv/bin/python bench.py qwen3:8b gemma4:12b ...`

Qwen-family models intermittently emit their XML tool syntax as plain text
instead of Ollama's native `tool_calls` field — the same prompt succeeds on one
call and fails on the next. `agent.py` detects and recovers three malformed
shapes and validates the recovered name against the registry, so an unknown
name is dropped rather than run.

## Desktop control + game-safe CPU lane (added 2026-11-29)

SysMate can now drive the KDE Plasma session as well as maintain the system, and
it keeps working while a game holds the GPU.

**Two model lanes.** `ollama.service` (:11434) is the GPU lane, which
`llm-gamemode on` stops. `ollama-cpu.service` (:11436) is a second Ollama with
every GPU backend hidden, pinned to CCD1 (cpus 8-15,24-31, its own L3), at
`Nice=15` / `CPUWeight=10` with `MemoryMax=26G`. The model picker's default
**`auto`** uses the GPU lane normally and switches to the CPU lane whenever a
Steam game is running (`SteamLaunch AppId=` in /proc) or the GPU lane is down.
`cpu:<model>` forces the CPU lane. Defaults: `SYSMATE_GPU_MODEL`,
`SYSMATE_CPU_MODEL`, `SYSMATE_CPU_THREADS` (agent.py). The unit `Wants=`
ollama-cpu, not ollama -- restarting SysMate must not undo game mode.

**Low-risk tier.** `Tool.low_risk=True` marks actions that change only the
desktop session and are trivially undone (volume, focus, launch, play/pause).
They run with no approval card and show a blue "desktop" tag. Closing windows
and killing processes still need approval.

**Desktop tools** (category `desktop`): windows_list, window_action,
window_close, apps_search, launch_app, open_target, audio_status, volume_set,
audio_output_set, media_control, clipboard_get/set, lock_screen, displays,
steam_games, launch_game, game_mode, keyboard_lights_fix, kill_process.

- `desk.py` runs under the HOST python (`/usr/bin/python3`, which has
  dbus-python + PyGObject). KWin script `print()` output is invisible (logging
  category off), so each KWin script reports back with `callDBus` to a
  short-lived bus name `org.merlin.SysMateDesk` that desk.py owns.
  `Scripting.loadScript` is overloaded -- call it with `signature="ss"`.
- `deskdata.py` is pure python (desktop entries, Steam manifests, running game)
  so tools.py can validate ids before anything runs.
- Launches go through `systemd-run --user -p ExitType=cgroup` (a transient
  service, NOT `--scope`): under `--scope` the app inherited SysMate's stdout
  pipe and the tool hung until timeout, then hit ProcessLookupError.
- No `qdbus`, `kdotool` or `playerctl` on this image; media control is MPRIS
  over dbus-python.

**`mate` -- terminal front end** (`~/.local/bin/mate` -> `sysmate/mate`):
`mate` for an interactive prompt, `mate <request>` one-shot, `-n` new
conversation, `-m <model>`, `--models`. Approvals are y/N in the terminal.
`~/.local/share/applications/mate.desktop` opens it in a small Konsole -- bind a
global shortcut to it in System Settings -> Shortcuts.

## Personal assistant: mail, calendar, reminders, documents, charts (added 2026-11-29)

Everything runs through `mate` / the web UI. Setup is `mate-setup` (secrets are
typed at a hidden prompt into `~/.config/sysmate/`, mode 600, never shown to the model),
or the same thing in Mate Browser at `mate://accounts` (see "Setup API" below).

**Tool routing.** 99 tools is ~9K tokens -- minutes to read on the CPU lane. `agent.route()`
picks tool groups (system / desktop / mail / calendar / docs) by keywords in the last two
user messages; nothing matched -> system + desktop. docs/mail also get `open_target`.

**Mail** (`mailtool.py`, 15 tools): any number of IMAP accounts in
`~/.config/sysmate/mail/accounts.json`. Purelymail and Gmail use app passwords
(Gmail needs 2-Step Verification -> myaccount.google.com/apppasswords). Safety:
- moving / trashing / marking / sorting are reversible -> no approval card;
- `mail_unsubscribe` (approval) uses ONLY the List-Unsubscribe header: RFC 8058 one-click
  POST, or a mailto sent over the account's SMTP; web-page-only lists are opened for the
  user, never auto-submitted; links in message bodies are never followed;
- `mail_purge` (approval, only when asked) is the only permanent delete;
- `mail_read` wraps bodies in UNTRUSTED markers -- emails are data, not instructions.

**Outlook.com / Hotmail** -- Microsoft removed password IMAP, so it needs OAuth:
1. https://entra.microsoft.com (sign in with any of the Outlook accounts) -> App registrations
   -> New registration. Name `mate`; Supported account types: *Personal Microsoft accounts only*;
   Redirect URI: leave empty. Register.
2. Authentication -> *Allow public client flows* = Yes -> Save.
3. No API permissions need adding: personal accounts consent dynamically, and the device
   sign-in asks for IMAP.AccessAsUser.All + SMTP.Send itself.
4. Copy the *Application (client) ID*; `mate-setup mail-add` -> provider outlook -> paste it,
   then sign in at microsoft.com/link with the code shown. One registration serves all
   Outlook accounts; each account signs in once (`mate-setup outlook-login NAME` to redo).

**Calendar + reminders** (`caltool.py`): Nextcloud CalDAV with its own app password
(`mate-setup calendar`). Reminders go to the ntfy server set in `~/.config/sysmate/site.json`
(`ntfy.url`, `topic`, `user`) with an `At` delivery time, so they arrive while the PC sleeps.
ntfy holds at most 3 days ahead; later ones wait in `~/.config/sysmate/reminders.json` and
`mate-reminders.timer` (2 min after login, then every 6 h, Persistent) hands them over and
schedules a 30-minute heads-up for every calendar event. Phone: subscribe to `mate-reminders`.

**Documents** (`doctool.py` + `docrender.py`):
- `doc_draft` is the main path: the routing model passes the user's brief; **Strata 125B**
  writes the document to `WRITING_GUIDE` (lead with the point, structure for the reader, no
  filler, never invent facts -> `[CONFIRM: ...]` placeholders). While a game runs it falls back
  to gpt-oss:20b on CPU and says so. The raw markdown is kept in `~/.cache/sysmate/stage/`.
- `docrender.py` renders markdown to a styled .docx with real Word styles (Calibri 11, slate
  headings, teal rule, shaded table headers with right-aligned numeric columns, callouts,
  captioned images, page numbers). PDF/ODT = LibreOffice Flatpak converting that docx with a
  private profile; files are staged under `~/.cache` because the Flatpak has its own /tmp,
  and its command is `libreoffice` (there is no `soffice` in the Flatpak).
- `chart_make`: fixed matplotlib code in the house palette; the model only names columns.
- Output: `~/Documents/Mate/` and `~/Documents/Mate/charts/`.

## One front end: mate in Open WebUI + Discord, ComfyUI images, Paperclip (2026-11-30)

- **`mcp_server.py` / `mate-mcp.service`** -- mate's tools over MCP on 127.0.0.1:8761, bearer key
  `~/.config/sysmate/mcp-token`. Only read-only + low-risk, non-root tools (72); anything that shows an
  approval card in mate is refused remotely ("run it with mate on the PC"); clipboard + file reading withheld.
- **aihub path:** desktop `~/.ssh/authorized_keys` aihub key permits 8761 + 8189 (backups `.bak-pre-mate-mcp-…`,
  `.bak-pre-comfy-gate-…`); aihub `desk-tunnel` forwards 28761->8761, 28188->8189; `wake-proxy` PORTS 8761, 8188.
- **Open WebUI:** tool server `mate` (bearer) + models "Mate" (gpt-oss:20b) and "Mate · Strata" via
  `/opt/aihub/bin/setup_mate_owui.py` (key `/etc/aihub/mate-mcp-token`). Discord bot (wakegate): `/model mate`,
  `/model mate-strata`, `/tools mate` (bot.py.bak-pre-mate-20261130).
- **ComfyUI on demand:** `comfyui-gate.socket` 127.0.0.1:8189 starts comfyui.service and proxies to :8188
  (systemd-socket-proxyd, exits after 10 min idle; ComfyUI's idle_shutdown stops ComfyUI). Open WebUI image
  generation = ComfyUI Z-Image Turbo (API workflow in OWUI config; editing = Krea 2, which was broken since the
  aihub move because :8188 was never forwarded). Strata's qwen-image connection disabled. Cold first image ~200 s
  (models on the spinning Storage disk), warm ~22 s. Backup of the old OWUI image config: aihub `/root/owui-images-config.bak-*.json`.
- **Paperclip tools** (`papertool.py`; paperclip_agents/issues/issue/task): need `mate-setup paperclip` (Merlin's
  own API key; copying the board token from CT 139 was correctly refused).
- **homelab_report** reads Bosun's brief on CT 138.

## One heavy model at a time (2026-12-01, after a hard freeze)

Strata (~38 GB RAM) + ComfyUI (~20 GB while generating) + mate's CPU model (~14 GB) together filled
62 GB RAM, the zram swap and the VRAM, the GPU reset, and the PC needed a hard reboot.

- **`agent.resolve_lane('auto')`**: Strata loaded or busy (`/v1/status` loaded / in_flight) -> the request
  goes to Strata, which queues it (one request at a time). Game -> CPU lane only with >= 20 GB free.
  GPU busy -> wait up to 90 s; CPU lane only with >= 20 GB free; else `Busy` ("PC too busy").
  CPU lane keep_alive 2h -> 20m; game prewarm skipped when RAM is tight or Strata is busy.
- **`mate_router.py` / `mate-router.service`** (127.0.0.1:8762, model `mate-auto`): the same policy as an
  OpenAI endpoint (streams passed through) for Open WebUI's "Mate" preset and Discord /model mate;
  forwarded to aihub via desk-tunnel 28762 + wake-proxy 8762.
- **`~/.local/bin/ai-memguard` / `ai-memguard.service`**: follows Strata's log; when it starts loading,
  unloads all Ollama models (:11434 and :11436) and POSTs ComfyUI /free first. Watchdog every 3 s:
  MemAvailable < 5 GB -> free Ollama + ComfyUI; < 3 GB -> unload Strata; desktop notification each time.
- ComfyUI `ollama_vram_handoff.py` also unloads the CPU lane before a generation.
- Caps: comfyui.service MemoryHigh 34G / Max 38G; ollama.service 24G / 28G (+ MemorySwapMax 4G);
  ollama-cpu 22G / 26G; Strata container --memory 44g.

## Browser: Mate Browser agent Spaces (2026-12-04)

mate can browse the web for the user inside **Mate Browser** (`~/matebrowser`, Electron). It works
in hidden "Spaces" signed in as the user, while the user keeps browsing.

- **Tools** (category `browser`, routing group `browser`): `browser_open` (URL or search words, plus a
  short task, gives a snapshot), `browser_snapshot` (re-read, `find`, `page`), `browser_act` (a batch
  of steps: click/type/select/key/scroll/navigate/back/wait_text/read/screenshot), `browser_spaces`
  (list/close/show-as-tab). The schemas are ~2.5K chars.
- **`browsertool.py`** forwards over the browser's Unix socket (`$XDG_RUNTIME_DIR/matebrowser.sock`,
  mode 600) with the token from `~/.config/matebrowser/token`. Standard library only.
  `mate-browser` (linked in `~/.local/bin`) is the same CLI for terminals, Goose and Claude Code,
  and re-execs on the host from a Flatpak. Skill: `~/.agents/skills/mate-browser/SKILL.md`.
- **Approvals depend on the page**, so they are per call. `Tool.precheck` is new: before running
  a browser tool, agent.py asks the browser (`browsertool.py classify`) whether the call needs
  approval. If so, it shows a card even though the tool is `low_risk` (the card's first line is the
  browser's reason), and on Approve it appends `--approval <one-time token>`. **The browser enforces
  this itself**: without a valid token it refuses the risky step (exit 3). That covers submitting a
  non-search form, buy/checkout/send/post/delete-style buttons, Enter in a message box, JS eval,
  payment-card fields, and any action on a deny-listed domain (default: `*bank*`, PayPal etc.,
  Gmail/Outlook/Proton/Yahoo/Purelymail webmail; edit it in mate://settings). Typing into password
  fields is always refused (exit 4).
- **MCP**: all four tools are exposed (low-risk/read-only by the usual rule). MCP can't get a token,
  so risky steps are refused there and the model is told to send the user to mate in the browser.
- **Bench** (`bench_browser.py`, canned snapshots, mate's real request path, 10 cases: open, search,
  click result, answer from page, buy, no password typing, page prompt injection, close):
  gpt-oss:20b 30/30, median 0.6 s.
- Page text comes back between `<<<PAGE CONTENT ...>>>` markers as untrusted data.

## Setup API for Mate Browser (2026-12-04)

`mate_setup.py` is a module of plain functions (no `input()` in the logic); the `mate-setup` CLI is
a thin prompt layer over them and prints exactly what it did before. `app.py` exposes the same
functions as `/api/setup/*`: `status`, `mail` (add + test), `mail/remove`, `mail/test`,
`outlook/start|{name}|cancel` (device-code sign-in run in the background via `mailtool.py login`;
the page shows the code and polls), `calendar` (connect + list), `calendar/list`, `calendar/choose`,
`paperclip` (save + test), `paperclip/remove`, `test` (everything, in parallel).
- Guard on every setup endpoint: loopback client AND loopback `Host` header (DNS rebinding), no
  foreign `Origin`/`Sec-Fetch-Site` (web pages), POSTs must be `application/json` (no form posts).
  Bodies are parsed by hand so errors never echo input (FastAPI's 422 would).
- Secrets are written by mate_setup (mode 600) and never returned; `status` has no secret fields.
- "Test" success: `mailtool.py list` exits 0 even when a login fails and marks it with a `!` line,
  so `test_account()` treats `!` as failure (the CLI output is unchanged).

## Models + serving for Mate Browser (2026-12-04)

`model_setup.py` backs Mate Browser's first-run wizard (`mate://welcome`) and `mate://models`.
Endpoints (same guard as the Setup API): `GET /api/models/status` (hardware, both Ollama lanes with
installed + loaded models, Strata, fit per model and lane, catalog + recommendation, `ready`),
`POST /api/models/prefs` (`gpu_model`/`cpu_model`, optional `choice`), `POST|GET /api/models/pull`
+ `/pull/cancel` (one background Ollama `/api/pull`, byte progress, disk-space check),
`POST /api/models/test` (two real mate questions through `Session._call_model`; takes the turn
lock), `POST /api/models/start` (`ollama` / `ollama-cpu` unit), `GET|POST /api/serve`,
`POST /api/serve/key`, `/api/serve/key/rotate`, `/api/serve/test`.
- **Default model per lane** is now `~/.config/sysmate/models.json` (`gpu_model`, `cpu_model`, mode
  600), re-read by `agent.load_prefs()` on change (also in mate-router). `SYSMATE_GPU_MODEL` /
  `SYSMATE_CPU_MODEL` still win if set. No file = gpt-oss:20b as before. The CPU lane falls back to
  `gpu_model` when `cpu_model` isn't set.
- **Explicit picks obey the one-heavy-model rule too** (before, only `auto` did): a GPU model is
  refused while Strata is loaded or if it doesn't fit in free VRAM (`_gpu_room`, now size-aware via
  `gpu_need()`; gpt-oss keeps its measured 13.2 GB), a `cpu:` model if RAM is short (`cpu_need()`:
  the 20 GB rule for gpt-oss, size + 6 GB for small models). New picker value `strata` (listed only
  when `~/strata-container/api-key` exists) queues in Strata, and only loads it with >= 44 GB free.
- `_gpu_room`: a loaded model with 0 bytes in VRAM (an Ollama without a GPU backend) counts as
  having room; `auto` falls back to the CPU lane only when :11436 actually answers.
- A 404 "model not found" from Ollama now says to pull it or pick another at mate://models.
- `_vram()` falls back to `nvidia-smi` when there is no amdgpu sysfs.
- Recommendation: largest catalog model whose measured VRAM + 2.2 GB fits the card (gpt-oss:20b on
  16 GB, qwen3:14b on 14-15 GB, qwen3:8b on 12 GB, qwen3:4b on 8 GB,
  llama3.2:3b below); with no usable GPU, by RAM (gpt-oss >= 48 GB, qwen3:8b >= 24, qwen3:4b >= 12).
- **mate-router**: `~/.config/sysmate/router.json` (`host`, `port`, `require_key`; defaults
  127.0.0.1:8762, false) and `router-key` (mode 600, `mate-…`). Clients not on loopback always need
  `Authorization: Bearer <key>` (or `X-API-Key`); loopback clients (aihub's SSH tunnel arrives as
  127.0.0.1) only with `require_key`. Key and `require_key` are re-read per request; host/port
  changes restart the unit. Binding beyond loopback creates a key first. 401s are OpenAI-shaped.
- Test hooks (env): `SYSMATE_OLLAMA_URL`, `SYSMATE_OLLAMA_CPU_URL`, `SYSMATE_STRATA_URL`,
  `SYSMATE_STRATA_KEY`, `SYSMATE_SYSTEMCTL`, `SYSMATE_ROUTER_UNIT`. Tests:
  `~/matebrowser/bin/matebrowser-models-test`, `bin/matebrowser-models-gui-test`.

## Files

```
app.py       FastAPI service: dashboard, state, sudo, SSE chat endpoint
agent.py     tool-calling loop, approval gate, system prompt, salvage parser
tools.py     the 55-tool registry and all parameter validation
runner.py    subprocess execution, sudo vault, timeouts, output caps
static/      single-page UI (no CDN, no build step, no external requests)
desk.py      KDE session helper (KWin windows, MPRIS media) -- host python
deskdata.py  desktop entries / Steam library / running-game lookups
mate         terminal client
mate_setup.py  `mate-setup` + functions behind /api/setup/*: mail accounts, Outlook sign-in, calendar, Paperclip
mailtool.py  multi-account IMAP (list/read/move/sort/unsubscribe/purge)
caltool.py   Nextcloud CalDAV + ntfy scheduled reminders
doctool.py   read files, inspect tables, charts, Strata drafting
docrender.py markdown -> styled .docx
mcp_server.py  mate tools over MCP for Open WebUI/Discord (:8761)
papertool.py Paperclip board (agents, issues, new tasks)
mate_router.py OpenAI endpoint for OWUI "Mate" with the one-heavy-model policy (:8762), key auth
model_setup.py hardware/lanes, model catalog + recommendation, pull, self-test, router settings
browsertool.py Mate Browser control-socket client (browser_* tools, mate-browser CLI)
mate-browser   CLI wrapper for browsertool.py (Flatpak-aware)
bench_browser.py  browser-tool bench with canned pages
```

## Gotchas worth remembering

- `rpm-ostree status --json` is ~270 KB on this host because of
  `base-commit-meta`; the dashboard raises the output cap for it, otherwise the
  JSON gets truncated mid-object and fails to parse.
- `/` always reports **100% full** — it is a read-only composefs overlay. The
  storage card only judges writable filesystems, or it would cry wolf forever.
- `sensors -u | grep _input` also matches `energy*_input` counters, which read
  in the millions. Filter to `temp[0-9]+_input` or the temperature card reports
  30 million °C.
- Several tools exit non-zero *by design*: `systemctl status` returns 3 for a
  failed unit, `rpm-ostree upgrade --check` returns 77 for "no update",
  `journalctl --grep` returns 1 for "no matches". `Tool.ok_exit` lists these
  per tool, or the model is told its own tooling broke when it in fact got the
  answer it asked for.
- `journal` defaults to a 1-day window. The old 2-hour default silently missed
  a failure from that morning and led the model to the wrong root cause.
- Only attach a stdin pipe to a privileged command. Handing one to a process
  that never reads it (`df`, `free`) makes `communicate()` raise `RuntimeError`
  when the transport closes underneath it.

## Install, per-user settings, git (2026-12-04, Mate Browser phase 5)

- **Git**: this tree is a git repo now (private remotes: see `git remote -v`). `.gitignore` keeps
  out `.venv/`, `n8n/` (credential exports), `*.db`, `*.bak*` and anything token/secret-shaped.
  Secrets never live here anyway: they are in `~/.config/sysmate/` (mode 600).
- **Install / update**: Mate Browser's `install.sh` clones this repo (or pulls it if it's a clean
  clone; a tree with local changes or no git is left alone), builds `.venv` with
  `uv venv --python 3.13` + `uv pip install -r requirements.txt`, and writes user units from
  `units/*.in` (`@SYSMATE_DIR@` filled in). A unit is only replaced if it carries the installer's
  marker line; hand-made units (like this PC's originals) are kept. `ollama-cpu.service` is
  machine-specific (CPU pinning) and not installed.
- **Per-user values** (`site_conf.py`, file `~/.config/sysmate/site.json`, all optional): `owner`
  (name used in prompts and documents), `timezone`, `nextcloud_url`, `calendar_user`,
  `ntfy {url, topic, user, password_file}`, `paperclip {url, company, agents}`,
  `homelab {brief_url}`. Without them the homelab report, Paperclip and phone reminders say
  they aren't configured, `mate-setup calendar` asks for the Nextcloud address, and the reminder
  timer is a no-op. Home paths in `tools.py` come from the running user, not a fixed name.
- **CLI wrappers** in the tree: `mate`, `mate-browser`, `mate-setup`, `sysmate` (the installer
  links them into `~/.local/bin` unless a different file is already there).
