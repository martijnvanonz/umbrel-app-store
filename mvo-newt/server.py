#!/usr/bin/env python3
"""Newt for Umbrel: settings page + supervisor + widget endpoint.

One process (PID 1 in the container). It
  * serves the settings/status page on :8721 (only reachable through Umbrel's app_proxy),
  * runs the `newt` binary as a child process and restarts it with backoff,
  * serves the four-stats widget JSON for the Umbrel dashboard.

Routes
  GET  /                 settings + status page
  GET  /api/status       status JSON for the page (never contains the secret)
  GET  /widgets/status   four-stats JSON for the Umbrel widget
  POST /save             validate + store settings, restart newt
  POST /toggle           stop or start newt

Security notes
  * The Newt secret is written to the state dir with mode 0600 and is passed to newt
    in its environment only (never on the command line). It is never sent to the
    browser, and it is redacted from the logs shown on the page.
  * POSTs need a CSRF token (random per process) and, when the browser sends an
    Origin header, that Origin must match the Host header. Bodies are size-capped.
  * All output is HTML-escaped. After startup the process drops root (uid 10001).
"""
import collections
import hmac
import html
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_VERSION = "0.1.0"   # keep in sync with umbrel-app.yml / docker-compose.yml / workflow
STATE_DIR = os.environ.get("STATE_DIR", "/state")
CONFIG = os.path.join(STATE_DIR, "config.json")
NEWT_BIN = os.environ.get("NEWT_BIN", "/usr/local/bin/pangolin-cli")
NEWT_ARGS = ["up", "site"]   # Newt is built into the Pangolin CLI; same env vars as standalone newt
HEALTH_FILE = os.environ.get("HEALTH_FILE", "/tmp/newt/health")
NEWT_CONFIG_FILE = os.path.join(os.path.dirname(HEALTH_FILE), "newt-config.json")   # scratch copy kept by newt itself
PORT = int(os.environ.get("PORT", "8721"))
BACKOFF_MIN = float(os.environ.get("BACKOFF_MIN", "2"))
BACKOFF_MAX = float(os.environ.get("BACKOFF_MAX", "60"))   # cap
STABLE_AFTER = float(os.environ.get("STABLE_AFTER", "60"))  # a run this long resets the backoff
TICK = float(os.environ.get("TICK", "0.5"))
RUN_UID = 10001
MAX_BODY = 8192
MAX_LOG_LINES = 50
CSRF_TOKEN = os.urandom(16).hex()

ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SECRET_RE = re.compile(r"^[\x21-\x7e]{8,256}$")   # printable ASCII, no spaces


def now():
    return time.time()


# --------------------------------------------------------------------------- config
def validate_endpoint(value):
    """Return (clean_value, error). Must be a plain https URL (host[:port], no creds)."""
    value = (value or "").strip()
    if not value:
        return "", "Enter the address of your Pangolin server."
    if len(value) > 255 or re.search(r"\s", value):
        return value, "This is not a valid address."
    if not value.lower().startswith("https://"):
        return value, "The address must start with https://"
    try:
        u = urllib.parse.urlsplit(value)
        port = u.port
    except ValueError:
        return value, "This is not a valid address."
    if not u.hostname or u.username or u.password or u.query or u.fragment:
        return value, "Use only the address, like https://pangolin.example.com"
    if port is not None and not 1 <= port <= 65535:
        return value, "The port is not valid."
    if not re.fullmatch(r"[A-Za-z0-9.\-]+|[0-9A-Fa-f:.]+", u.hostname):
        return value, "This is not a valid host name."
    return value.rstrip("/"), None


def validate_id(value):
    value = (value or "").strip()
    if not value:
        return value, "Enter the Newt ID."
    if not ID_RE.match(value):
        return value, "Use letters, digits, dot, dash or underscore (max 128)."
    return value, None


def validate_secret(value):
    if not SECRET_RE.match(value or ""):
        return "Use 8 to 256 visible characters, without spaces."
    return None


def load_config():
    cfg = {"endpoint": "", "id": "", "secret": "", "enabled": True}
    try:
        with open(CONFIG) as fh:
            data = json.load(fh)
        for k in ("endpoint", "id", "secret"):
            if isinstance(data.get(k), str):
                cfg[k] = data[k]
        if isinstance(data.get("enabled"), bool):
            cfg["enabled"] = data["enabled"]
    except (OSError, ValueError, AttributeError):
        pass
    return cfg


def save_config(cfg):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = CONFIG + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({k: cfg[k] for k in ("endpoint", "id", "secret", "enabled")}, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)


def is_configured(cfg):
    return bool(cfg["endpoint"] and cfg["id"] and cfg["secret"])


# ------------------------------------------------------------------------ supervisor
class Supervisor:
    def __init__(self):
        self.lock = threading.Lock()
        self.wake = threading.Event()        # "config changed / restart now"
        self.stop_flag = threading.Event()   # process shutdown
        self.logs = collections.deque(maxlen=MAX_LOG_LINES)
        self.proc = None
        self.secret = ""                     # for log redaction
        self.state = "not_configured"
        self.detail = ""
        self.connected_since = None
        self.connect_count = 0
        self.version = "unknown"
        self.thread = None

    # --- logging
    def log(self, line, own=False):
        line = line.rstrip("\r\n")
        if self.secret and self.secret in line:
            line = line.replace(self.secret, "[redacted]")
        stamp = time.strftime("%H:%M:%S")
        with self.lock:
            self.logs.append("%s  %s%s" % (stamp, "[app] " if own else "", line))

    def _reader(self, proc):
        try:
            for raw in proc.stdout:
                self.log(raw.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass

    # --- helpers
    def _set(self, state, detail=""):
        with self.lock:
            self.state, self.detail = state, detail
            if state != "connected":
                self.connected_since = None

    def detect_version(self):
        try:
            out = subprocess.run([NEWT_BIN, "version"], capture_output=True, timeout=10,
                                 env=self._env_base()).stdout.decode("utf-8", "replace")
            # the CLI may print a banner first; the version is the last x.y.z in the output
            found = re.findall(r"(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)", out)
            if found:
                self.version = found[-1]
        except (OSError, subprocess.SubprocessError):
            pass

    @staticmethod
    def _env_base():
        return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp"}

    def _child_env(self, cfg):
        env = self._env_base()
        env.update({
            "PANGOLIN_ENDPOINT": cfg["endpoint"],
            "NEWT_ID": cfg["id"],
            "NEWT_SECRET": cfg["secret"],
            "HEALTH_FILE": HEALTH_FILE,
            "CONFIG_FILE": NEWT_CONFIG_FILE,   # wiped before each start, so env values always win
            "LOG_LEVEL": "INFO",
            "NEWT_METRICS_PROMETHEUS_ENABLED": "false",   # no admin port inside the container
            "NEWT_SYSTEM_SUBSTRATE": "CONTAINER",          # no self-update
        })
        return env

    def _remove_health(self):
        for path in (HEALTH_FILE, NEWT_CONFIG_FILE):
            try:
                os.unlink(path)
            except OSError:
                pass

    def _terminate(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        self._remove_health()

    def _healthy(self):
        return os.path.exists(HEALTH_FILE)

    # --- control (called from HTTP threads)
    def restart(self):
        self.wake.set()

    def shutdown(self):
        self.stop_flag.set()
        self.wake.set()

    # --- main loop
    def run(self):
        os.makedirs(os.path.dirname(HEALTH_FILE) or ".", exist_ok=True)
        self.detect_version()
        delay = BACKOFF_MIN
        while not self.stop_flag.is_set():
            self.wake.clear()
            cfg = load_config()
            self.secret = cfg["secret"]
            if not is_configured(cfg):
                self._set("not_configured")
                self.wake.wait()
                continue
            if not cfg["enabled"]:
                self._set("stopped")
                self.wake.wait()
                continue

            self._remove_health()
            try:
                proc = subprocess.Popen([NEWT_BIN] + NEWT_ARGS, env=self._child_env(cfg), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            except OSError as e:
                self._set("error", "Could not start newt: %s" % e.strerror)
                self.log("could not start newt: %s" % e.strerror, own=True)
                self.wake.wait(delay)
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            self.proc = proc
            started = now()
            self.log("started pangolin-cli up site (pid %d)" % proc.pid, own=True)
            self._set("connecting")
            threading.Thread(target=self._reader, args=(proc,), daemon=True).start()

            restart_requested = False
            was_healthy = False
            while True:
                if self.stop_flag.is_set() or self.wake.is_set():
                    restart_requested = True
                    break
                code = proc.poll()
                if code is not None:
                    break
                healthy = self._healthy()
                with self.lock:
                    if healthy and not was_healthy:
                        self.connect_count += 1
                        self.connected_since = now()
                        self.state, self.detail = "connected", ""
                    elif was_healthy and not healthy:
                        self.connected_since = None
                        self.state, self.detail = "connecting", "Connection lost, reconnecting."
                was_healthy = healthy
                self.wake.wait(TICK)

            if restart_requested:
                self.log("stopping newt", own=True)
                self._terminate(proc)
                self.proc = None
                delay = BACKOFF_MIN
                continue

            # newt exited by itself
            self._remove_health()
            self.proc = None
            ran = now() - started
            if ran >= STABLE_AFTER:
                delay = BACKOFF_MIN
            self._set("error", "Newt stopped (exit code %s). Restarting in %d s." % (code, round(delay)))
            self.log("newt exited with code %s, restarting in %d s" % (code, round(delay)), own=True)
            self.wake.wait(delay)
            delay = min(delay * 2, BACKOFF_MAX)

        proc = self.proc
        if proc is not None:
            self.log("shutting down", own=True)
            self._terminate(proc)
        self._set("stopped")

    def start(self):
        self.thread = threading.Thread(target=self.run, name="supervisor", daemon=False)
        self.thread.start()

    # --- snapshot for UI / widget
    def snapshot(self):
        with self.lock:
            since = self.connected_since
            snap = {
                "state": self.state,
                "detail": self.detail,
                "uptime": int(now() - since) if since else None,
                "reconnects": max(0, self.connect_count - 1),
                "version": self.version,
                "logs": list(self.logs),
            }
        return snap


SUP = Supervisor()

LABELS = {"not_configured": "Not configured", "stopped": "Stopped", "connecting": "Connecting",
          "connected": "Connected", "error": "Error"}


def fmt_uptime(seconds):
    if seconds is None:
        return "—"
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return "%dd %dh" % (d, h)
    if h:
        return "%dh %dm" % (h, m)
    if m:
        return "%dm %ds" % (m, s)
    return "%ds" % s


def status_payload():
    s = SUP.snapshot()
    cfg = load_config()
    s["label"] = LABELS.get(s["state"], s["state"])
    s["uptime_text"] = fmt_uptime(s["uptime"])
    s["configured"] = is_configured(cfg)
    s["enabled"] = cfg["enabled"]
    return s


def widget_payload():
    s = SUP.snapshot()
    return {"type": "four-stats", "refresh": "10s", "link": "", "items": [
        {"title": "Status", "text": LABELS.get(s["state"], s["state"]), "subtext": ""},
        {"title": "Uptime", "text": fmt_uptime(s["uptime"]), "subtext": ""},
        {"title": "Reconnects", "text": str(s["reconnects"]), "subtext": ""},
        {"title": "Pangolin CLI", "text": s["version"], "subtext": ""}]}


# ------------------------------------------------------------------------------ page
CSS = """
:root{color-scheme:dark;--bg:#09090b;--card:rgba(255,255,255,.055);--line:rgba(255,255,255,.09);
--text:#f4f4f5;--mute:#a1a1aa;--dim:#71717a;--accent:#7c8cff;--ok:#3ddc97;--warn:#ffb454;--bad:#ff6b6b}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;font-family:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",system-ui,sans-serif;
color:var(--text);background:radial-gradient(1100px 520px at 12% -8%,rgba(124,140,255,.16),transparent 60%),
radial-gradient(900px 480px at 100% 0,rgba(61,220,151,.07),transparent 55%),var(--bg);padding:40px 20px 56px}
.wrap{max-width:760px;margin:0 auto;display:grid;gap:18px}
header{display:flex;align-items:center;gap:16px;margin-bottom:6px}
header svg{width:56px;height:56px;flex:none;border-radius:14px;box-shadow:0 8px 24px rgba(0,0,0,.45)}
h1{font-size:28px;line-height:1.1;margin:0;letter-spacing:-.02em;font-weight:650}
.tag{color:var(--mute);font-size:14px;margin:5px 0 0}
.card{background:var(--card);border:1px solid var(--line);border-radius:24px;padding:24px;
backdrop-filter:blur(14px)}
.card h2{font-size:12px;letter-spacing:.09em;text-transform:uppercase;color:var(--dim);margin:0 0 16px;font-weight:600}
.hero{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:10px;padding:9px 18px 9px 14px;border-radius:999px;font-weight:600;
font-size:17px;background:rgba(255,255,255,.07);border:1px solid var(--line)}
.dot{width:10px;height:10px;border-radius:50%;background:var(--dim)}
.pill.connected{color:var(--ok);background:rgba(61,220,151,.1);border-color:rgba(61,220,151,.28)}
.pill.connected .dot{background:var(--ok);box-shadow:0 0 0 4px rgba(61,220,151,.18)}
.pill.connecting{color:var(--warn);background:rgba(255,180,84,.1);border-color:rgba(255,180,84,.28)}
.pill.connecting .dot{background:var(--warn);animation:pulse 1.3s ease-in-out infinite}
.pill.error{color:var(--bad);background:rgba(255,107,107,.1);border-color:rgba(255,107,107,.3)}
.pill.error .dot{background:var(--bad)}
.pill.not_configured,.pill.stopped{color:var(--mute)}
@keyframes pulse{50%{opacity:.3;transform:scale(.8)}}
.detail{color:var(--mute);font-size:14px;margin:14px 0 0}.detail:empty{display:none}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:22px}
.stat{background:rgba(0,0,0,.28);border:1px solid var(--line);border-radius:16px;padding:16px 18px}
.stat .v{font-size:24px;font-weight:650;letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.stat .l{color:var(--dim);font-size:12px;margin-top:4px}
.btn{appearance:none;border:1px solid var(--line);background:rgba(255,255,255,.07);color:var(--text);border-radius:12px;
padding:10px 18px;font:inherit;font-size:14px;font-weight:600;cursor:pointer;transition:background .15s}
.btn:hover{background:rgba(255,255,255,.12)}
.btn.primary{background:var(--accent);border-color:transparent;color:#0b0d1f;padding:13px 22px;font-size:15px}
.btn.primary:hover{filter:brightness(1.1);background:var(--accent)}
.btn:focus-visible,input:focus-visible{outline:2px solid #fff;outline-offset:2px}
form.set{display:grid;gap:18px}
label{display:grid;gap:7px;font-size:14px;font-weight:600}
input[type=text],input[type=password],input[type=url]{background:rgba(0,0,0,.35);border:1px solid var(--line);border-radius:12px;
padding:13px 14px;color:var(--text);font:inherit;font-size:15px;font-weight:400;width:100%}
input::placeholder{color:var(--dim)}
input.invalid{border-color:var(--bad)}
.hint{color:var(--mute);font-size:13px;font-weight:400;line-height:1.5}
.err{color:var(--bad);font-size:13px;font-weight:600}
.note{border-radius:14px;padding:12px 16px;font-size:14px}
.note.ok{background:rgba(61,220,151,.1);color:var(--ok);border:1px solid rgba(61,220,151,.25)}
.note.bad{background:rgba(255,107,107,.1);color:var(--bad);border:1px solid rgba(255,107,107,.28)}
.actions{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
pre{margin:0;background:rgba(0,0,0,.4);border:1px solid var(--line);border-radius:14px;padding:14px 16px;max-height:340px;
overflow:auto;font:12px/1.65 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:#d4d4d8;white-space:pre-wrap;word-break:break-word}
.row{display:flex;justify-content:space-between;align-items:center;gap:12px}
.foot{color:var(--dim);font-size:12px;text-align:center;margin-top:4px}
ol.steps{margin:0;padding-left:20px;color:var(--mute);font-size:14px;line-height:1.7}
ol.steps b{color:var(--text);font-weight:600}
@media(max-width:560px){.stats{grid-template-columns:1fr 1fr}body{padding:24px 14px 40px}.card{padding:20px;border-radius:20px}}
@media(prefers-reduced-motion:reduce){.pill.connecting .dot{animation:none}}
"""

JS = """
(function(){
  var $=function(i){return document.getElementById(i)};
  function tick(){
    fetch('/api/status',{cache:'no-store'}).then(function(r){return r.json()}).then(function(s){
      var p=$('pill');p.className='pill '+s.state;$('pilltext').textContent=s.label;
      $('detail').textContent=s.detail||'';
      $('uptime').textContent=s.uptime_text;$('reconnects').textContent=s.reconnects;
      $('version').textContent=s.version;
      var l=$('logs'),stick=l.scrollTop+l.clientHeight>=l.scrollHeight-24;
      l.textContent=s.logs.length?s.logs.join('\\n'):'No log lines yet.';
      if(stick)l.scrollTop=l.scrollHeight;
    }).catch(function(){});
  }
  setInterval(tick,3000);
  var l=$('logs');l.scrollTop=l.scrollHeight;
  if(location.search)history.replaceState({},'',location.pathname);
})();
"""

ICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="112" fill="#17181f"/>'
        '<path d="M96 300c40-84 96-126 160-126s120 42 160 126" fill="none" stroke="#7c8cff" stroke-width="30" stroke-linecap="round"/>'
        '<circle cx="256" cy="330" r="38" fill="#3ddc97"/></svg>')


def page(errors=None, form=None, saved=False):
    errors = errors or {}
    cfg = load_config()
    form = form if form is not None else {"endpoint": cfg["endpoint"], "id": cfg["id"]}
    s = status_payload()
    esc = html.escape

    def field(name, label, hint, ftype, value, placeholder, extra=""):
        err = errors.get(name)
        return ('<label>%s<input type="%s" name="%s" value="%s" placeholder="%s" autocomplete="off" '
                'spellcheck="false" autocapitalize="off"%s%s><span class="hint">%s</span>%s</label>' % (
                    esc(label), ftype, name, esc(value), esc(placeholder), ' class="invalid"' if err else "", extra,
                    esc(hint), '<span class="err">%s</span>' % esc(err) if err else ""))

    secret_ph = "set — enter a new value to replace" if cfg["secret"] else "Paste the Newt secret"
    notes = ""
    if saved:
        notes += '<div class="note ok">Saved. Newt restarts with the new settings.</div>'
    if errors:
        notes += '<div class="note bad">Some values are not valid. Please correct the marked fields.</div>'

    toggle = ""
    if s["configured"]:
        toggle = ('<form method="post" action="/toggle"><input type="hidden" name="_csrf" value="%s">'
                  '<input type="hidden" name="action" value="%s"><button class="btn" type="submit">%s</button></form>'
                  % (CSRF_TOKEN, "stop" if s["enabled"] else "start", "Stop" if s["enabled"] else "Start"))

    intro = ""
    if not s["configured"]:
        intro = ('<div class="card"><h2>Get started</h2><ol class="steps">'
                 '<li>In Pangolin, <b>create a site</b> and choose Newt.</li>'
                 '<li>Copy the <b>Newt ID</b> and <b>secret</b> that Pangolin shows you.</li>'
                 '<li>Paste them below with your Pangolin address, then save.</li>'
                 '<li>Point your Pangolin targets to the <b>Umbrel LAN IP</b>, not 127.0.0.1.</li></ol></div>')

    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Newt</title>
<style>%(css)s</style></head><body><div class="wrap">
<header>%(icon)s<div><h1>Newt</h1><p class="tag">Pangolin tunnel client for your Umbrel</p></div></header>
<div class="card"><div class="row"><div class="hero"><span id="pill" class="pill %(state)s"><span class="dot"></span><span id="pilltext">%(label)s</span></span></div>%(toggle)s</div>
<p class="detail" id="detail">%(detail)s</p>
<div class="stats">
<div class="stat"><div class="v" id="uptime">%(uptime)s</div><div class="l">Connected for</div></div>
<div class="stat"><div class="v" id="reconnects">%(reconnects)s</div><div class="l">Reconnects</div></div>
<div class="stat"><div class="v" id="version">%(version)s</div><div class="l">Pangolin CLI</div></div></div></div>
%(intro)s
<div class="card"><h2>Settings</h2>%(notes)s
<form class="set" method="post" action="/save"><input type="hidden" name="_csrf" value="%(csrf)s">
%(f_endpoint)s%(f_id)s%(f_secret)s
<div class="actions"><button class="btn primary" type="submit">Save and restart</button></div></form></div>
<div class="card"><h2>Log</h2><pre id="logs" aria-live="off">%(logs)s</pre></div>
<p class="foot">Pangolin CLI %(version)s &middot; app %(app)s &middot; the secret is stored on this Umbrel and is never shown again</p>
</div><script>%(js)s</script></body></html>""" % {
        "css": CSS, "icon": ICON, "js": JS, "csrf": CSRF_TOKEN,
        "state": esc(s["state"]), "label": esc(s["label"]), "detail": esc(s["detail"]),
        "uptime": esc(s["uptime_text"]), "reconnects": s["reconnects"], "version": esc(s["version"]),
        "toggle": toggle, "intro": intro, "notes": notes, "app": esc(APP_VERSION),
        "logs": esc("\n".join(s["logs"]) or "No log lines yet."),
        "f_endpoint": field("endpoint", "Pangolin address", "The https:// address of your Pangolin server.",
                            "text", form.get("endpoint", ""), "https://pangolin.example.com", " inputmode=\"url\""),
        "f_id": field("id", "Newt ID", "Shown by Pangolin when you create the site.", "text",
                      form.get("id", ""), "Paste the Newt ID"),
        "f_secret": field("secret", "Newt secret", "Leave empty to keep the current secret." if cfg["secret"]
                          else "Shown by Pangolin once, when you create the site.", "password", "", secret_ph),
    }


# ---------------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "newt-app"
    sys_version = ""

    def _send(self, code, body, ctype, extra=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/api/status":
            self._send(200, json.dumps(status_payload()), "application/json")
        elif u.path.startswith("/widgets"):
            self._send(200, json.dumps(widget_payload()), "application/json")
        elif u.path == "/":
            saved = "saved" in urllib.parse.parse_qs(u.query)
            self._send(200, page(saved=saved), "text/html; charset=utf-8")
        else:
            self._send(404, "not found", "text/plain")

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            return urllib.parse.urlparse(origin).netloc == (self.headers.get("Host") or "")
        except ValueError:
            return False

    def _read_form(self):
        if not self._origin_ok():
            self._send(403, "forbidden", "text/plain")
            return None
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._send(400, "bad request", "text/plain")
            return None
        if length < 0 or length > MAX_BODY:
            self._send(413, "payload too large", "text/plain")
            return None
        raw = self.rfile.read(length).decode("utf-8", "ignore")
        posted = {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}
        if not hmac.compare_digest(posted.get("_csrf", ""), CSRF_TOKEN):
            self._send(403, "forbidden", "text/plain")
            return None
        return posted

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path not in ("/save", "/toggle"):
            self._send(404, "not found", "text/plain")
            return
        posted = self._read_form()
        if posted is None:
            return
        cfg = load_config()
        if path == "/toggle":
            cfg["enabled"] = posted.get("action") == "start"
            save_config(cfg)
            SUP.restart()
            self._redirect("/")
            return

        endpoint, e_err = validate_endpoint(posted.get("endpoint", ""))
        nid, i_err = validate_id(posted.get("id", ""))
        secret = posted.get("secret", "")
        errors = {}
        if e_err:
            errors["endpoint"] = e_err
        if i_err:
            errors["id"] = i_err
        if secret == "":
            if not cfg["secret"]:
                errors["secret"] = "Enter the Newt secret."
            secret = cfg["secret"]
        else:
            s_err = validate_secret(secret)
            if s_err:
                errors["secret"] = s_err
        if errors:
            # never echo the secret, not even on a validation error
            self._send(200, page(errors=errors, form={"endpoint": endpoint, "id": nid}), "text/html; charset=utf-8")
            return
        save_config({"endpoint": endpoint, "id": nid, "secret": secret, "enabled": True})
        SUP.restart()
        self._redirect("/?saved=1")

    def _redirect(self, where):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class DualStackServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True
    timeout = 10

    def server_bind(self):
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except (AttributeError, OSError):
            pass
        super().server_bind()

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(15)  # guard against slow-loris style stalls
        return conn, addr


def drop_privileges():
    """If started as root: fix ownership of the state dir, then continue as an unprivileged user."""
    if os.geteuid() != 0:
        return
    os.makedirs(STATE_DIR, exist_ok=True)
    for root, dirs, files in os.walk(STATE_DIR):
        for name in [root] + [os.path.join(root, n) for n in dirs + files]:
            try:
                os.chown(name, RUN_UID, RUN_UID)
            except OSError:
                pass
    os.setgroups([])
    os.setgid(RUN_UID)
    os.setuid(RUN_UID)


def main():
    drop_privileges()
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        httpd = DualStackServer(("", PORT), Handler)
    except OSError:
        DualStackServer.address_family = socket.AF_INET
        httpd = DualStackServer(("", PORT), Handler)

    def on_signal(signum, _frame):
        SUP.shutdown()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    SUP.start()
    try:
        httpd.serve_forever()
    finally:
        SUP.shutdown()
        SUP.thread.join(timeout=15)
    return 0


if __name__ == "__main__":
    sys.exit(main())
