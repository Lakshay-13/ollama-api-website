# Ollama API Website

A small Flask control panel to start, stop, and monitor a local Ollama server plus a Cloudflare tunnel from one place.

It includes:
- `POST /start` to launch `ollama serve` and `cloudflared tunnel`
- `POST /stop` to gracefully shut down managed services
- `GET /status` with running state, PIDs, stale cleanup info, and detected public `trycloudflare.com` URL
- A lightweight web UI at `/` with live refresh

## Why this exists

When testing LLM apps quickly, you usually need three things:
- Local Ollama running
- Temporary public access
- One-click visibility into what is alive

This project wraps that into a single control endpoint + UI.

## Stack

- Python 3.10+
- Flask
- `ollama` CLI
- `cloudflared` CLI

## Quick Start

1. Install dependencies:

```bash
python3 -m pip install flask
```

2. Make sure these commands are available:

```bash
ollama --version
cloudflared --version
```

3. Run the app:

```bash
python3 control.py
```

4. Open:

```text
http://localhost:5500
```

## API

### `GET /status`

Returns current service health:
- Managed `ollama` process state
- External Ollama detection (if already running outside this app)
- Managed `cloudflared` process state
- Latest discovered `trycloudflare_url`

### `POST /start`

Starts missing services.  
If Ollama is already running externally, it is detected and not duplicated.

### `POST /stop`

Stops managed services and returns per-service stop results.

## Notes

- This project is designed for local/dev usage.
- It does not add auth; do not expose the control port directly to untrusted networks.
- `cloudflared` stdout is parsed to capture the generated public URL.

## Project Files

- `control.py`: Flask app, process manager, status endpoints, and embedded UI.

## License

MIT (add a `LICENSE` file if you want to publish it with an explicit license text).
