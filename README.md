# xiaojin-desktop-control

A local Windows desktop-control service that merges two engines into one HTTP API:

- **Native engine** (this repo): fast screenshot / click / key / type / window focus
  via Win32 `SendInput`, plus UIA element dump. Runs elevated so it can also
  drive administrator windows.
- **GCU engine** ([Gemini-computeruse](https://github.com/Sakura-0311/Gemini-computeruse),
  MIT): background window operation that never steals the foreground, UIA
  element-level invoke/set-value, and text input that gets Chinese characters
  into Electron apps (Orca, Marvis) which swallow simulated Unicode input.

The bridge (`gcu_bridge.py`) wraps GCU's MCP server with strict lease
discipline (lease → operate → `end_desktop_session`), multi-window candidate
iteration, and a verification chain (GCU inspect → OCR observe → native UIA
readback) for background writes.

## Why merge?

| Capability | Native | GCU | Merged service |
|---|---|---|---|
| Screenshot + coordinate click | fast | slower | native |
| Foreground typing (ASCII) | fast | slower | native |
| Chinese into Electron apps | fails (swallowed) | works | GCU |
| Background write (no focus steal) | no | yes | GCU |
| UIA element invoke | read-only dump | yes | GCU |
| Administrator windows | yes (elevated) | no | native |
| Approval / audit / window leases | token only | built-in | GCU side keeps its policy |

## Quick start

```powershell
# 1. Python env
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# 2. (Optional but recommended) install the GCU engine
powershell -NoProfile -ExecutionPolicy Bypass -File gcu\setup-gcu.ps1

# 3. Start the service (config.json + random token are auto-generated)
start.bat            # foreground, for debugging
install-autostart.bat  # or: AtLogOn scheduled task, windowless
```

The service listens on `127.0.0.1:8765` only. Every request needs the token
from `config.json` in the `X-Token` header (or `Authorization: Bearer`).
For remote use, tunnel through SSH — never expose the port directly:

```bash
ssh -L 8765:127.0.0.1:8765 user@your-pc
```

## API

Coordinates for `/click`, `/move`, `/scroll` use the **screenshot scale**
returned by the most recent `/screenshot` (see `X-Scale` / `X-Origin-*`
headers, or `GET /coord`). All bodies are JSON; send UTF-8.

### Native endpoints

| Endpoint | Body | Notes |
|---|---|---|
| `GET /health` | – | service + screen info, `gcu_bridge` capability flag |
| `GET /privilege` | – | can this service inject into the foreground window (UIPI)? |
| `GET /screenshot?x&y&w&h&quality` | – | JPEG + coordinate headers |
| `GET /screenshot/meta` | – | coordinate mapping only |
| `GET /coord` | – | current coordinate basis |
| `POST /click` | `{x, y, button?, double?}` | screenshot-scale coords |
| `POST /move` | `{x, y}` | |
| `POST /scroll` | `{x, y, delta}` | delta in [-50, 50] |
| `POST /type` | `{text, method?, engine?, dry_run?}` | `engine:"gcu"` routes to GCU input (Chinese-safe); `dry_run` returns codepoints without typing |
| `POST /key` | `{keys}` | e.g. `"ctrl+a"`, `"alt+f4"` |
| `GET /windows` | – | visible windows with hwnd/title/process |
| `POST /focus` | `{hwnd}` or `{title, exact?}` | restores minimized windows |
| `GET /elements?hwnd&depth&max_nodes` | – | native UIA tree dump |

Input endpoints include `blocked_by_uipi` diagnostics when Windows UIPI
would silently drop the injection (target window runs at a higher integrity
level than this service).

### GCU bridge endpoints

Window selection: `process` (substring) and/or `title` (substring). With
several windows of one process, background write tries each candidate until
one exposes an editable control.

| Endpoint | Body | Notes |
|---|---|---|
| `GET /gcu/health` | – | GCU reachability + window count + state dir |
| `POST /gcu/background_write` | `{text, process?, title?, control_name?}` | writes into the largest Edit/Document control **without touching the foreground**; returns `foreground_changed` and `verified` (inspect → OCR → native UIA readback) |
| `POST /gcu/type` | `{text, process?, title?, foreground?}` | GCU `type_text`; Chinese enters Electron apps |
| `POST /gcu/inspect` | `{process?, title?, max_nodes?}` | background UIA elements (name/type/rect/runtime_id) + document text |
| `POST /gcu/invoke` | `{name, process?, title?}` | background-invoke a named control (exact name first) |

## Configuration

`config.json` (auto-created; see `config.example.json`):

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | loopback only, enforced |
| `port` | `8765` | |
| `token` | auto | request token; keep secret |
| `max_width` | `1280` | screenshot max width |
| `jpeg_quality` | `80` | |
| `max_text_length` | `10000` | `/type` length cap |
| `gcu_host` / `gcu_port` | `127.0.0.1` / `8001` | GCU MCP endpoint |
| `gcu_state_dir` | auto | GCU `.state` dir holding `token.dpapi`; auto-found under `~/gemini-cu/**/.state`, or set `XIAOJIN_GCU_STATE_DIR` |

The GCU token is DPAPI-decrypted in memory only — never written to disk,
never echoed in responses.

## GCU approval mode

GCU's factory default asks for interactive approval (popup, 8 s auto-reject),
which stalls unattended agents. `gcu/setup-gcu.ps1` writes
`approval_mode = "scope_only"` with `window_grants` and `app_launch`
pre-approved; destructive and sensitive scopes stay denied, and GCU's hard
policy (system dirs, `.ssh`, browser profiles, credential access) still
applies. Switch back to `interactive` in `.state/config.toml` if you prefer
per-action popups.

## Tests

```powershell
.venv\Scripts\python test_all.py
powershell -File client_encoding_selftest.ps1
```

## Security notes

- Loopback-only bind, token required on every request, constant-time compare.
- The token is equivalent to full desktop control. Treat `config.json` like
  a private key; rotate it by deleting the token value and restarting.
- GCU runs with its own policy layer; this service does not bypass it.
  Full Access mode in GCU is never enabled by the setup script.
- Locked screen and UAC secure desktop cannot be driven (by design).

## License

MIT. The GCU engine is a separate MIT project by Sakura-0311 and is not
vendored here; `gcu/setup-gcu.ps1` downloads it from its official releases.
