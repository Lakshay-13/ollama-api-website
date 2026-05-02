import os
import re
import signal
import subprocess
import threading
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request

from flask import Flask, jsonify, Response

app = Flask(__name__)

SERVICES = {
    "ollama": ["ollama", "serve"],
    "cloudflared": [
        "cloudflared",
        "tunnel",
        "--url",
        "http://localhost:11434",
        "--http-host-header",
        "localhost:11434",
    ],
}

_service_lock = threading.Lock()
_processes: dict[str, subprocess.Popen[Any] | None] = {name: None for name in SERVICES}
_trycloudflare_url: str | None = None
_cloudflared_reader: threading.Thread | None = None
_TRYCLOUDFLARE_URL_RE = re.compile(r"https?://[a-zA-Z0-9-]+\.trycloudflare\.com\b")
_OLLAMA_TAGS_URL = "http://localhost:11434/api/tags"
_OLLAMA_PROBE_TIMEOUT_SECONDS = 0.8


def _running(proc: subprocess.Popen[Any] | None) -> bool:
    return proc is not None and proc.poll() is None


def _ollama_reachable() -> bool:
    req = urllib_request.Request(_OLLAMA_TAGS_URL, method="GET")
    try:
        with urllib_request.urlopen(req, timeout=_OLLAMA_PROBE_TIMEOUT_SECONDS) as resp:
            return int(getattr(resp, "status", 0)) == 200
    except (urllib_error.URLError, TimeoutError, OSError, ValueError):
        return False


def _set_trycloudflare_url_locked(url: str | None) -> None:
    global _trycloudflare_url
    _trycloudflare_url = url


def _read_cloudflared_output(proc: subprocess.Popen[Any]) -> None:
    stream = proc.stdout
    if stream is None:
        return

    try:
        for line in stream:
            match = _TRYCLOUDFLARE_URL_RE.search(line)
            if match:
                with _service_lock:
                    if _processes.get("cloudflared") is proc and _running(proc):
                        _set_trycloudflare_url_locked(match.group(0))
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _start_cloudflared_reader(proc: subprocess.Popen[Any]) -> None:
    global _cloudflared_reader
    thread = threading.Thread(target=_read_cloudflared_output, args=(proc,), daemon=True)
    thread.start()
    _cloudflared_reader = thread


def _cleanup_stale_locked() -> dict[str, int]:
    global _cloudflared_reader
    exited: dict[str, int] = {}
    for name, proc in _processes.items():
        if proc is not None and proc.poll() is not None:
            exited[name] = int(proc.returncode) if proc.returncode is not None else -1
            _processes[name] = None
            if name == "cloudflared":
                _set_trycloudflare_url_locked(None)
                _cloudflared_reader = None
    return exited


def _status_locked() -> dict[str, Any]:
    services: dict[str, Any] = {}
    for name, proc in _processes.items():
        if name == "ollama":
            if _running(proc):
                services[name] = {"running": True, "pid": proc.pid, "source": "managed"}
            elif _ollama_reachable():
                services[name] = {"running": True, "source": "external"}
            else:
                services[name] = {"running": False, "source": "none"}
            continue

        if _running(proc):
            services[name] = {"running": True, "pid": proc.pid}
        else:
            services[name] = {"running": False}

    all_running = all(item["running"] for item in services.values())
    any_running = any(item["running"] for item in services.values())

    return {
        "services": services,
        "all_running": all_running,
        "any_running": any_running,
        "trycloudflare_url": _trycloudflare_url,
    }


def _start_process(name: str, cmd: list[str]) -> subprocess.Popen[Any]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if name == "cloudflared":
        kwargs.update(
            {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "bufsize": 1,
            }
        )
    if os.name != "nt":
        kwargs["preexec_fn"] = os.setsid
    return subprocess.Popen(cmd, **kwargs)


def _terminate_process_group(proc: subprocess.Popen[Any], sig: int) -> None:
    if os.name != "nt":
        os.killpg(os.getpgid(proc.pid), sig)
    else:
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()


def _stop_process_locked(name: str, timeout: float = 8.0) -> dict[str, Any]:
    global _cloudflared_reader
    proc = _processes.get(name)
    if proc is None:
        if name == "ollama" and _ollama_reachable():
            return {
                "running": True,
                "message": "external ollama detected; not stopping unmanaged instance",
                "source": "external",
            }
        if name == "cloudflared":
            _set_trycloudflare_url_locked(None)
            _cloudflared_reader = None
        return {"running": False, "message": "not running"}

    if proc.poll() is not None:
        code = proc.returncode
        _processes[name] = None
        if name == "ollama" and _ollama_reachable():
            return {
                "running": True,
                "message": "managed process already exited; external ollama still running",
                "source": "external",
                "returncode": int(code) if code is not None else None,
            }
        if name == "cloudflared":
            _set_trycloudflare_url_locked(None)
            _cloudflared_reader = None
        return {
            "running": False,
            "message": "already exited",
            "returncode": int(code) if code is not None else None,
        }

    forced = False
    try:
        _terminate_process_group(proc, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except Exception:
        # Fallback to direct process termination if pg signal fails.
        try:
            proc.terminate()
        except Exception:
            pass

    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        forced = True
        try:
            _terminate_process_group(proc, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass

    code = proc.poll()
    _processes[name] = None
    if name == "cloudflared":
        _set_trycloudflare_url_locked(None)
        _cloudflared_reader = None

    if name == "ollama" and _ollama_reachable():
        return {
            "running": True,
            "message": "managed process stopped; external ollama still running",
            "source": "external",
            "forced": forced,
            "returncode": int(code) if code is not None else None,
        }

    return {
        "running": False,
        "message": "stopped",
        "source": "none" if name == "ollama" else "managed",
        "forced": forced,
        "returncode": int(code) if code is not None else None,
    }


@app.route("/status", methods=["GET"])
def status() -> Any:
    with _service_lock:
        exited = _cleanup_stale_locked()
        payload = _status_locked()
    payload["stale_cleaned"] = exited
    return jsonify(payload), 200


@app.route("/start", methods=["POST"])
def start() -> Any:
    global _cloudflared_reader
    with _service_lock:
        _cleanup_stale_locked()

        started: list[str] = []
        skipped: dict[str, str] = {}
        external_ollama = not _running(_processes["ollama"]) and _ollama_reachable()
        for name, cmd in SERVICES.items():
            if name == "ollama" and external_ollama and not _running(_processes[name]):
                skipped[name] = "external ollama detected; skipping managed start"
                continue
            if _running(_processes[name]):
                continue
            try:
                if name == "cloudflared":
                    _set_trycloudflare_url_locked(None)
                    _cloudflared_reader = None
                _processes[name] = _start_process(name, cmd)
                if name == "cloudflared":
                    _start_cloudflared_reader(_processes[name])
                started.append(name)
            except Exception as exc:
                _stop_process_locked(name)
                for started_name in started:
                    _stop_process_locked(started_name)
                _cleanup_stale_locked()
                return (
                    jsonify(
                        {
                            "message": "failed to start all services",
                            "failed_service": name,
                            "error": str(exc),
                            "status": _status_locked(),
                        }
                    ),
                    500,
                )

        current_status = _status_locked()
        if not started:
            return (
                jsonify(
                    {
                        "message": "services already running",
                        "skipped": skipped,
                        "status": current_status,
                    }
                ),
                200,
            )

        return (
            jsonify(
                {
                    "message": "services started",
                    "started": started,
                    "skipped": skipped,
                    "status": current_status,
                }
            ),
            200,
        )


@app.route("/stop", methods=["POST"])
def stop() -> Any:
    with _service_lock:
        _cleanup_stale_locked()
        stop_results: dict[str, Any] = {}

        for name in SERVICES:
            stop_results[name] = _stop_process_locked(name)

        _cleanup_stale_locked()
        return (
            jsonify(
                {
                    "message": "stop completed",
                    "results": stop_results,
                    "status": _status_locked(),
                }
            ),
            200,
        )


@app.route("/", methods=["GET"])
def index() -> Response:
    html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Ollama Local Control</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif; margin: 2rem; }
    .row { display: flex; gap: 0.75rem; margin-bottom: 1rem; }
    button { padding: 0.6rem 1rem; font-size: 1rem; cursor: pointer; }
    #status-line { margin: 0.75rem 0; font-weight: 600; }
    pre { background: #f5f5f5; border: 1px solid #ddd; padding: 0.9rem; overflow: auto; }
  </style>
</head>
<body>
  <h1>Ollama Tunnel Control</h1>
  <div class="row">
    <button id="start-btn">Start</button>
    <button id="stop-btn">Stop</button>
    <button id="refresh-btn">Refresh</button>
  </div>
  <div id="status-line">Loading...</div>
  <pre id="status-json"></pre>

  <script>
    const statusLine = document.getElementById('status-line');
    const statusJson = document.getElementById('status-json');

    async function callApi(path, method = 'GET') {
      const resp = await fetch(path, { method });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        throw new Error(data.error || data.message || ('HTTP ' + resp.status));
      }
      return data;
    }

    function renderStatus(data) {
      const allRunning = data && data.all_running;
      statusLine.textContent = allRunning ? 'Status: running' : 'Status: not fully running';
      statusJson.textContent = JSON.stringify(data, null, 2);
    }

    async function refreshStatus() {
      try {
        const data = await callApi('/status');
        renderStatus(data);
      } catch (err) {
        statusLine.textContent = 'Status request failed: ' + err.message;
      }
    }

    async function perform(path) {
      statusLine.textContent = 'Working...';
      try {
        const data = await callApi(path, 'POST');
        renderStatus(data.status || data);
      } catch (err) {
        statusLine.textContent = path + ' failed: ' + err.message;
      }
      await refreshStatus();
    }

    document.getElementById('start-btn').addEventListener('click', () => perform('/start'));
    document.getElementById('stop-btn').addEventListener('click', () => perform('/stop'));
    document.getElementById('refresh-btn').addEventListener('click', refreshStatus);

    refreshStatus();
    setInterval(refreshStatus, 15000);
  </script>
</body>
</html>
"""
    return Response(html, mimetype="text/html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5500)
