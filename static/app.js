'use strict';

const $ = (id) => document.getElementById(id);
const log = $('log');
let busy = false, controller = null, autoScroll = true;
let state = {};

/* ------------------------------------------------------------------ *
 * minimal markdown -> html (no CDN; everything is escaped first)
 * ------------------------------------------------------------------ */
function esc(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function mdBlocks(text) {
  const t = esc(text);
  const out = [];
  let list = null;
  const closeList = () => { if (list) { out.push('</' + list + '>'); list = null; } };

  const inline = (s) => s
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');

  for (const raw of t.split('\n')) {
    const line = raw.trimEnd();
    if (!line.trim()) { closeList(); continue; }
    let m;
    if ((m = line.match(/^(#{1,4})\s+(.*)$/))) {
      closeList();
      const h = Math.min(m[1].length + 1, 5);
      out.push('<h' + h + '>' + inline(m[2]) + '</h' + h + '>');
    } else if (/^\s*(-{3,}|\*{3,})\s*$/.test(line)) {
      closeList();
      out.push('<hr>');
    } else if ((m = line.match(/^\s*[-*+]\s+(.*)$/))) {
      if (list !== 'ul') { closeList(); out.push('<ul>'); list = 'ul'; }
      out.push('<li>' + inline(m[1]) + '</li>');
    } else if ((m = line.match(/^\s*\d+[.)]\s+(.*)$/))) {
      if (list !== 'ol') { closeList(); out.push('<ol>'); list = 'ol'; }
      out.push('<li>' + inline(m[1]) + '</li>');
    } else {
      closeList();
      out.push('<p>' + inline(line) + '</p>');
    }
  }
  closeList();
  return out.join('\n');
}

// Split on fences rather than substituting placeholders: odd-numbered segments
// are code and are only escaped, never parsed for inline markup.
function md(src) {
  const parts = String(src).split('```');
  let html = '';
  for (let i = 0; i < parts.length; i++) {
    if (i % 2 === 1) {
      const nl = parts[i].indexOf('\n');
      const lang = nl > -1 ? parts[i].slice(0, nl).trim() : '';
      const code = nl > -1 ? parts[i].slice(nl + 1) : parts[i];
      html += '<pre><code class="lang-' + esc(lang) + '">' +
              esc(code.replace(/\n$/, '')) + '</code></pre>';
    } else {
      html += mdBlocks(parts[i]);
    }
  }
  return html;
}

/* ------------------------------------------------------------------ *
 * chat log
 * ------------------------------------------------------------------ */
log.addEventListener('scroll', () => {
  autoScroll = log.scrollHeight - log.scrollTop - log.clientHeight < 120;
});
function scroll() { if (autoScroll) log.scrollTop = log.scrollHeight; }
function add(el) { log.appendChild(el); scroll(); return el; }

function bubble(role, text) {
  const d = document.createElement('div');
  d.className = 'msg ' + role;
  if (role === 'assistant') d.innerHTML = md(text);
  else d.textContent = text;
  return add(d);
}

const toolNodes = new Map();

function toolBlock(ev) {
  const d = document.createElement('div');
  d.className = 'tool';
  const tags = [];
  if (ev.mutating && ev.low_risk) tags.push('<span class="tag low">' + (ev.category === 'browser' ? 'browser' : 'desktop') + '</span>');
  else if (ev.mutating) tags.push('<span class="tag write">changes system</span>');
  if (ev.privileged) tags.push('<span class="tag root">root</span>');
  d.innerHTML =
    '<div class="head">' +
      '<span class="name">' + esc(ev.name) + '</span>' + tags.join('') +
      '<span class="spacer"></span>' +
      '<span class="dur" data-dur><span class="spin"></span>running</span>' +
      '<span class="tag" data-caret>&#9656;</span>' +
    '</div>' +
    '<div class="body hidden">' +
      '<div class="cmd">' + esc(ev.command) + '</div>' +
      '<pre data-out style="margin-top:10px"></pre>' +
    '</div>';
  const body = d.querySelector('.body');
  const caret = d.querySelector('[data-caret]');
  d.querySelector('.head').onclick = () => {
    body.classList.toggle('hidden');
    caret.innerHTML = body.classList.contains('hidden') ? '&#9656;' : '&#9662;';
  };
  toolNodes.set(ev.id, d);
  return add(d);
}

function toolDone(ev) {
  const d = toolNodes.get(ev.id);
  if (!d) return;
  const verdict = ev.ok ? 'ok' : 'exit ' + (ev.exit_code === undefined ? 1 : ev.exit_code);
  d.querySelector('[data-dur]').innerHTML =
    '<span class="tag ' + (ev.ok ? 'ok' : 'fail') + '">' + esc(verdict) + '</span> ' +
    (ev.duration || 0) + 's';
  d.querySelector('[data-out]').textContent = ev.output || '(no output)';
  if (!ev.ok) {
    d.querySelector('.body').classList.remove('hidden');
    d.querySelector('[data-caret]').innerHTML = '&#9662;';
  }
  scroll();
}

function approvalCard(ev) {
  const d = document.createElement('div');
  d.className = 'approval';
  d.innerHTML =
    '<h4>Approval required &mdash; this will change your system</h4>' +
    '<div class="why">' + esc(ev.description || '') + '</div>' +
    '<pre>' + esc(ev.command) + '</pre>' +
    '<div class="row">' +
      '<input type="text" placeholder="optional note back to the model, e.g. not now, explain first">' +
      '<button class="primary" data-yes>Approve &amp; run</button>' +
      '<button class="danger" data-no>Reject</button>' +
    '</div>';
  const note = d.querySelector('input');
  const finish = async (approved) => {
    d.querySelectorAll('button, input').forEach((b) => { b.disabled = true; });
    try {
      await fetch('/api/approve', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: ev.id, approved: approved, note: note.value }),
      });
    } catch (e) { /* the stream will surface any failure */ }
    d.classList.add('done');
    d.querySelector('.row').innerHTML =
      '<span class="verdict ' + (approved ? 'yes' : 'no') + '">' +
      (approved ? 'approved' : 'rejected') + '</span>';
  };
  d.querySelector('[data-yes]').onclick = () => finish(true);
  d.querySelector('[data-no]').onclick = () => finish(false);
  if (ev.privileged && !state.sudo_unlocked) {
    const w = document.createElement('div');
    w.className = 'why';
    w.style.color = 'var(--warn)';
    w.textContent = 'sudo is currently locked. Unlock it in the header first, or this will fail.';
    d.insertBefore(w, d.querySelector('.row'));
  }
  return add(d);
}

/* ------------------------------------------------------------------ *
 * streaming a turn
 * ------------------------------------------------------------------ */
function setBusy(v) {
  busy = v;
  $('send').disabled = v;
  $('stop').classList.toggle('hidden', !v);
  $('status').innerHTML = v ? '<span class="spin"></span>thinking...' : '';
}

async function send(text) {
  if (busy || !text.trim()) return;
  bubble('user', text);
  $('input').value = '';
  $('input').style.height = 'auto';
  autoScroll = true;
  setBusy(true);
  controller = new AbortController();

  try {
    const resp = await fetch('/api/chat', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: text }), signal: controller.signal,
    });
    if (!resp.ok) throw new Error('server returned ' + resp.status + ': ' + (await resp.text()));

    const reader = resp.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buf += dec.decode(chunk.value, { stream: true });
      const parts = buf.split('\n\n');
      buf = parts.pop();
      for (const part of parts) {
        const line = part.split('\n').find((l) => l.indexOf('data: ') === 0);
        if (!line) continue;
        try { handle(JSON.parse(line.slice(6))); }
        catch (e) { console.error('bad frame', line, e); }
      }
    }
  } catch (err) {
    if (err.name === 'AbortError') {
      bubble('error', 'Stopped. Any command already running was left to finish.');
    } else {
      bubble('error', err.message);
    }
  } finally {
    setBusy(false);
    refreshState();
    refreshDash();
  }
}

function handle(ev) {
  switch (ev.type) {
    case 'assistant': bubble('assistant', ev.text); break;
    case 'tool_call': toolBlock(ev); break;
    case 'tool_running':
      $('status').innerHTML = '<span class="spin"></span>running ' + esc(ev.name) + '...';
      break;
    case 'tool_result':
      toolDone(ev);
      $('status').innerHTML = '<span class="spin"></span>thinking...';
      break;
    case 'approval_request':
      approvalCard(ev);
      $('status').textContent = 'waiting for your approval';
      break;
    case 'lane':
      $('status').innerHTML = '<span class="spin"></span>' + esc(ev.model) + ' &middot; ' + esc(ev.why);
      break;
    case 'error': bubble('error', ev.text); break;
    default: break;
  }
}

/* ------------------------------------------------------------------ *
 * dashboard
 * ------------------------------------------------------------------ */
let lastDash = 0;
async function refreshDash() {
  $('refresh').disabled = true;
  try {
    const data = await (await fetch('/api/dashboard')).json();
    $('cards').innerHTML = '';
    for (const c of data.cards) {
      const d = document.createElement('div');
      d.className = 'card ' + c.status;
      d.innerHTML = '<div class="t">' + esc(c.title) + '</div>' +
                    '<div class="v">' + esc(c.value) + '</div>' +
                    (c.detail ? '<div class="d">' + esc(c.detail) + '</div>' : '');
      d.title = 'Ask SysMate about this';
      d.onclick = () => {
        $('input').value = ('Look into this: ' + c.title + ' = ' + c.value + '. ' + (c.detail || '')).trim();
        $('input').focus();
      };
      $('cards').appendChild(d);
    }
    lastDash = Date.now();
  } catch (e) {
    $('cards').innerHTML = '<div class="card crit"><div class="t">dashboard</div>' +
                           '<div class="v">unreachable</div></div>';
  } finally {
    $('refresh').disabled = false;
  }
}
setInterval(() => {
  if (lastDash) $('dash-age').textContent = Math.round((Date.now() - lastDash) / 1000) + 's ago';
}, 1000);

/* ------------------------------------------------------------------ *
 * state, sudo, tool catalogue
 * ------------------------------------------------------------------ */
async function refreshState() {
  try { state = await (await fetch('/api/state')).json(); }
  catch (e) { return; }

  const sel = $('model');
  if (sel.options.length !== state.models.length) {
    sel.innerHTML = state.models.map((m) => '<option>' + esc(m) + '</option>').join('');
  }
  sel.value = state.model;
  $('ollama-dot').className = 'dot' + (state.models.length ? '' : ' off');
  $('ollama-dot').title = state.models.length ? 'Ollama reachable' : 'Ollama unreachable';
  $('tool-pill').textContent = state.tool_count + ' tools';
  $('auto-approve').checked = state.auto_approve;

  const b = $('sudo-btn');
  b.textContent = state.sudo_unlocked ? 'sudo unlocked' : 'sudo locked';
  b.className = 'pill ' + (state.sudo_unlocked ? 'unlocked' : 'locked');
  b.title = state.sudo_unlocked ? 'Click to forget the password' : 'Click to unlock privileged actions';
}

function modal(html) {
  const bg = document.createElement('div');
  bg.className = 'modal-bg';
  bg.innerHTML = '<div class="modal">' + html + '</div>';
  bg.onclick = (e) => { if (e.target === bg) bg.remove(); };
  document.body.appendChild(bg);
  return bg;
}

$('sudo-btn').onclick = async () => {
  if (state.sudo_unlocked) {
    await fetch('/api/sudo/lock', { method: 'POST' });
    return refreshState();
  }
  const bg = modal(
    '<h3>Unlock sudo</h3>' +
    '<p>Privileged commands still require your click-by-click approval. The password is held ' +
    'in the SysMate process memory only &mdash; never written to disk, never sent to the model, ' +
    'and never shown in the chat. It is forgotten when you lock it or restart the service.</p>' +
    '<input type="password" id="pw" placeholder="sudo password" style="width:100%;margin-top:10px">' +
    '<div id="pw-err" style="color:var(--crit);font-size:12.5px;margin-top:8px"></div>' +
    '<div class="row"><button class="primary" id="pw-ok">Unlock</button>' +
    '<button class="ghost" id="pw-cancel">Cancel</button></div>');
  const pw = bg.querySelector('#pw');
  pw.focus();
  const go = async () => {
    bg.querySelector('#pw-err').textContent = '';
    const r = await fetch('/api/sudo/unlock', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: pw.value }),
    });
    if (r.ok) { bg.remove(); refreshState(); return; }
    const d = await r.json().catch(() => ({}));
    bg.querySelector('#pw-err').textContent = d.detail || 'incorrect password';
    pw.select();
  };
  bg.querySelector('#pw-ok').onclick = go;
  bg.querySelector('#pw-cancel').onclick = () => bg.remove();
  pw.onkeydown = (e) => { if (e.key === 'Enter') go(); };
};

$('tool-pill').onclick = async () => {
  const data = await (await fetch('/api/tools')).json();
  const groups = {};
  for (const t of data.tools) {
    if (!groups[t.category]) groups[t.category] = [];
    groups[t.category].push(t);
  }
  const body = Object.keys(groups).map((cat) =>
    '<h4 style="margin:16px 0 4px;color:var(--accent);text-transform:uppercase;' +
    'font-size:11px;letter-spacing:.08em">' + esc(cat) + '</h4>' +
    groups[cat].map((t) =>
      '<div class="tool-row"><div><code>' + esc(t.name) + '</code>' +
      (t.mutating ? ' <span class="tag write">write</span>' : '') +
      (t.privileged ? ' <span class="tag root">root</span>' : '') +
      '</div><div class="desc">' + esc(t.description) + '</div></div>').join('')).join('');
  const bg = modal(
    '<h3>' + data.tools.length + ' tools available to the model</h3>' +
    '<p>The model can only call these, with validated parameters &mdash; it cannot run an ' +
    'arbitrary shell command. Every <span class="tag write">write</span> tool stops for your ' +
    'approval before it runs.</p>' + body +
    '<div class="row"><button class="primary" id="close">Close</button></div>');
  bg.querySelector('#close').onclick = () => bg.remove();
};

$('auto-approve').onchange = async (e) => {
  if (e.target.checked && !confirm(
      'Auto-approve lets the model run system-changing commands - including reboots, ' +
      'package removal and rollbacks - with no confirmation.\n\nEnable it anyway?')) {
    e.target.checked = false;
    return;
  }
  await fetch('/api/auto_approve', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled: e.target.checked }),
  });
  refreshState();
};

$('model').onchange = async (e) => {
  await fetch('/api/model', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model: e.target.value }),
  });
};

$('reset').onclick = async () => {
  await fetch('/api/reset', { method: 'POST' });
  log.innerHTML = '';
  toolNodes.clear();
  greet();
  refreshState();
};

$('refresh').onclick = refreshDash;
$('send').onclick = () => send($('input').value);
$('stop').onclick = () => { if (controller) controller.abort(); };

const input = $('input');
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(input.value); }
});
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = Math.min(input.scrollHeight, 190) + 'px';
});

/* ------------------------------------------------------------------ *
 * startup
 * ------------------------------------------------------------------ */
const SUGGESTIONS = [
  'Give me a full health check of this machine',
  'Show me every failed unit and explain what each one means',
  'Are there updates available, and is it safe to install them?',
  'What is using the most disk space, and what can I safely reclaim?',
  'Check SMART health on all my disks',
  'What errors have happened since the last boot?',
  'Is my local AI stack (ollama, comfyui, open-webui) healthy?',
  'Audit what is listening on the network',
];

function greet() {
  const d = document.createElement('div');
  d.className = 'msg assistant';
  d.innerHTML = md(
    '### SysMate\n' +
    'I can inspect and maintain this machine directly: deployments and updates, systemd units ' +
    'and their logs, storage and SMART health, Flatpaks, Podman, firmware, GPU and network.\n\n' +
    'Read-only checks run on their own. **Anything that changes the system stops and waits for ' +
    'your approval**, showing you the exact command first.\n\n' +
    'Click a health card on the left to ask about it, or pick a starting point below.');
  add(d);
}

$('suggestions').innerHTML = SUGGESTIONS
  .map((s, i) => '<button data-i="' + i + '">' + esc(s) + '</button>').join('');
$('suggestions').onclick = (e) => {
  const b = e.target.closest('button');
  if (b) send(SUGGESTIONS[+b.dataset.i]);
};

(async function boot() {
  await refreshState();
  try {
    const h = await (await fetch('/api/history')).json();
    if (h.messages.length) h.messages.forEach((m) => bubble(m.role, m.text));
    else greet();
  } catch (e) { greet(); }
  refreshDash();
})();
