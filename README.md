# 💾 Synology MCP Server

![Synology MCP Server](assets/banner.png)

A Model Context Protocol (MCP) server for Synology NAS devices. Enables AI assistants to manage files and downloads through secure authentication and session management.

**🌟 NEW: Unified server supports both Claude/Cursor (stdio) and Xiaozhi (WebSocket) simultaneously!**

## 📦 Install from PyPI

No need to clone the repository — install the package directly from PyPI:

```bash
# With pip
pip install mcp-server-synology

# Or with pipx (isolated environment)
pipx install mcp-server-synology

# Or with uv
uv tool install mcp-server-synology
```

This installs two equivalent commands: `synology-mcp` and `mcp-server-synology`.

For MCP clients, `uvx` is the simplest option — it downloads and caches the package automatically, no manual install or local clone required:

```json
{
  "mcpServers": {
    "synology": {
      "command": "uvx",
      "args": ["mcp-server-synology"]
    }
  }
}
```

Configuration lives outside the package, so it works the same as a source checkout: create `~/.config/synology-mcp/settings.json` as described in [Configuration Options](#️-configuration-options).

## 🚀 Quick Start with Docker

### 1️⃣ Setup Environment
```bash
# Clone repository
git clone https://github.com/atom2ueki/mcp-server-synology.git
cd mcp-server-synology

# Create environment file
cp env.example .env
```

### 2️⃣ Configure .env File

**Basic Configuration (Claude/Cursor only):**
```bash
# Required: Synology NAS connection
SYNOLOGY_URL=http://192.168.1.100:5000
SYNOLOGY_USERNAME=your_username
SYNOLOGY_PASSWORD=your_password

# Optional: Auto-login on startup
AUTO_LOGIN=true
VERIFY_SSL=false
```

**Extended Configuration (Both Claude/Cursor + Xiaozhi):**
```bash
# Required: Synology NAS connection
SYNOLOGY_URL=http://192.168.1.100:5000
SYNOLOGY_USERNAME=your_username
SYNOLOGY_PASSWORD=your_password

# Optional: Auto-login on startup
AUTO_LOGIN=true
VERIFY_SSL=false

# Enable Xiaozhi support
ENABLE_XIAOZHI=true
XIAOZHI_TOKEN=your_xiaozhi_token_here
XIAOZHI_MCP_ENDPOINT=wss://api.xiaozhi.me/mcp/
```

`.env` is read at **run time**, never baked into the image — `docker-compose.yml`
injects its entries as container environment variables via `env_file`, so the
file itself is not present inside the container. It is optional: if you
configure NASes with `settings.json` instead (recommended), you can skip this
file entirely.

### 3️⃣ Run with Docker

**One simple command supports both modes:**

```bash
# Claude/Cursor only mode (default if ENABLE_XIAOZHI not set)
docker-compose up -d

# Both Claude/Cursor + Xiaozhi mode (if ENABLE_XIAOZHI=true in .env)
docker-compose up -d

# Build and run
docker-compose up -d --build
```

Instead of building locally, you can pull the published image and use it in `docker-compose.yml` exactly as described for the HTTP compose file in [Pre-built image](#pre-built-image) below — replace `build: .` with `image: ghcr.io/atom2ueki/mcp-server-synology:latest` (or a pinned `X.Y.Z`).

### 4️⃣ Alternative: Local Python

```bash
# Install the package and its dependencies (from PyPI, or from a clone with 'pip install .')
pip install mcp-server-synology

# Run with environment control
python main.py
```

## 🔌 Client Setup

The examples below use Docker with a local clone of this repository. If you installed from PyPI, use the `uvx` configuration from [Install from PyPI](#-install-from-pypi) instead — it works for Claude Desktop, Cursor, Continue and Codeium alike, with no local paths to adjust.

### 🤖 Claude Desktop

Add to your Claude Desktop configuration file:

**macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
**Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "synology": {
      "command": "docker-compose",
      "args": [
        "-f", "/path/to/your/mcp-server-synology/docker-compose.yml",
        "run", "--rm", "synology-mcp"
      ],
      "cwd": "/path/to/your/mcp-server-synology"
    }
  }
}
```

### ↗️ Cursor

Add to your Cursor MCP settings:

```json
{
  "mcpServers": {
    "synology": {
      "command": "docker-compose",
      "args": [
        "-f", "/path/to/your/mcp-server-synology/docker-compose.yml",
        "run", "--rm", "synology-mcp"
      ],
      "cwd": "/path/to/your/mcp-server-synology"
    }
  }
}
```

### 🔄 Continue (VS Code Extension)

Add to your Continue configuration (`.continue/config.json`):

```json
{
  "mcpServers": {
    "synology": {
      "command": "docker-compose",
      "args": [
        "-f", "/path/to/your/mcp-server-synology/docker-compose.yml",
        "run", "--rm", "synology-mcp"
      ],
      "cwd": "/path/to/your/mcp-server-synology"
    }
  }
}
```

### 💻 Codeium

For Codeium's MCP support:

```json
{
  "mcpServers": {
    "synology": {
      "command": "docker-compose",
      "args": [
        "-f", "/path/to/your/mcp-server-synology/docker-compose.yml",
        "run", "--rm", "synology-mcp"
      ],
      "cwd": "/path/to/your/mcp-server-synology"
    }
  }
}
```

### 🐍 Alternative: Direct Python Execution

If you prefer not to use Docker:

```json
{
  "mcpServers": {
    "synology": {
      "command": "python",
      "args": ["main.py"],
      "cwd": "/path/to/your/mcp-server-synology",
      "env": {
        "SYNOLOGY_URL": "http://192.168.1.100:5000",
        "SYNOLOGY_USERNAME": "your_username",
        "SYNOLOGY_PASSWORD": "your_password",
        "AUTO_LOGIN": "true",
        "ENABLE_XIAOZHI": "false"
      }
    }
  }
}
```
## 🌐 Remote Streamable HTTP Deployment

By default the server speaks **stdio**, which means the MCP client has to spawn the process locally (or via a bridge such as SSH/docker exec). For setups where the NAS is remote (different machine from where Claude/Cursor runs), set `MCP_HTTP=true` and the server serves **native Streamable HTTP** from uvicorn in the same process — no `mcp-proxy` sidecar and no separate `/sse` endpoint. This makes it consumable by any MCP client that supports URL-based connectors — exactly like `ha-mcp` or other "remote" MCP servers.

### Architecture

```
[Claude Desktop / Cursor / ...]
        │
        │ HTTPS (URL connector)
        ▼
[Reverse proxy: DSM / Nginx / Traefik / Caddy]
        │  (TLS termination + auth)
        │ HTTP localhost:8765
        ▼
[Docker container]
  └─ python main.py
       └─ uvicorn → Streamable HTTP at /mcp
```

### Deploy

1. All dependencies come from `pyproject.toml`: `mcp>=2.0.0` ships starlette,
   uvicorn, and sse-starlette, so the same image serves both stdio and
   Streamable HTTP — no extra build arg or separate requirements file.
2. Use the provided `docker-compose.http.yml`:

```bash
# Edit credentials in docker-compose.http.yml first
docker compose -f docker-compose.http.yml up -d --build
docker logs -f synology-mcp-http
```

You should see the server log `Starting Streamable HTTP MCP server on http://0.0.0.0:8765/mcp` and the auto-login succeed. uvicorn's own `Uvicorn running on …` banner is *not* printed at the compose file's defaults — it is INFO on the `uvicorn.error` logger, which the server pins to `warning` unless `DEBUG=true`.

#### Pre-built image

Instead of building locally, you can pull the image published to GitHub Container Registry on every release (`linux/amd64` and `linux/arm64`, so it also runs on ARM-based NAS models):

```bash
docker pull ghcr.io/atom2ueki/mcp-server-synology:latest   # or pin a release tag, e.g. :X.Y.Z
```

Tags: `X.Y.Z` and `X.Y` per stable release, `latest` for the newest stable release (pre-releases only get their own version tag, never `latest`), and `edge` for manual builds from a branch. `1.9.0` is the first release with an image; earlier tags (up to `1.8.0`) have none, so build locally (above) or use `edge` for a manual build. To use it with `docker-compose.http.yml`, replace `build: .` with `image: ghcr.io/atom2ueki/mcp-server-synology:latest` (or a pinned `X.Y.Z`). Like the locally built image, it contains no credentials; pass them at run time as described above.

GHCR creates the package as **private** on first publish; the maintainer makes it public once (Packages → mcp-server-synology → Package settings → Change visibility). Until then, `docker pull` fails anonymously — you can still pull after `docker login ghcr.io` with a GitHub token that has `read:packages`.

### Reverse proxy

Most MCP clients require HTTPS, so the HTTP endpoint must be fronted by a TLS-terminating reverse proxy. For DSM users, the built-in **Login Portal → Reverse Proxy** does the job:

- **Source**: `HTTPS`, hostname `synology-mcp.example.com`, port `443`
- **Destination**: `HTTP`, `localhost`, port `8765`
- **Custom Headers**: none required — Streamable HTTP is plain POST/GET on a single endpoint, not a WebSocket upgrade. The *Create → WebSocket* preset is harmless if you already apply it elsewhere (it sets `Connection: upgrade` only for real upgrade requests), but it is not what keeps a stream open

For Nginx, the equivalent is:

```nginx
location / {
    proxy_pass http://localhost:8765;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    # Responses may stream as long-lived text/event-stream
    proxy_buffering off;
    proxy_cache off;
    proxy_read_timeout 24h;
}
```

### Client configuration

In Claude Desktop (or any MCP client that supports remote connectors), add a custom connector pointing at:

```
https://synology-mcp.example.com/mcp
```

The path is whatever `MCP_HTTP_PATH` is set to (default `/mcp`). No `command`, no `args`, no local Python — just a URL.

### Security

#### API keys

**Without an API key, anything that can reach the HTTP port can call every tool with your NAS account.** A home network is not a safe boundary for that: guests, smart devices and any infected computer are on it too. Create one key per client, in the [web portal](#️-web-portal) or on the command line:

```bash
# In Docker, prefix each command with: docker compose run --rm synology-mcp
# or: docker compose -f docker-compose.http.yml run --rm synology-mcp-http
python main.py keys add claude-mac
python main.py keys add media-bot --profile no_destructive --nas default
python main.py keys list
python main.py keys revoke media-bot
```

`keys add` prints the key once; the server stores only its SHA-256 hash. The client sends it as a header:

```
Authorization: Bearer smcp_...
```

For Claude Code: `claude mcp add --transport http synology https://synology-mcp.example.com/mcp --header "Authorization: Bearer smcp_..."`.

Once every client has its key, refuse requests that carry none:

```bash
python main.py keys require on
```

Until then the server accepts requests without a key, as it always did, and logs a warning at startup. Also set `MCP_REQUIRE_API_KEY=true` in the environment: it does the same and still holds if the key file or its volume is lost.

- `--profile` is `full` (default), `no_destructive` or `read_only`, as in [tool profiles](#least-privilege-tool-profiles). It can only narrow the server's own `MCP_TOOL_PROFILE`.
- `--nas` limits the key to named NAS units; repeat it for more. If another NAS entry has the same address, the limited key is refused there, because both would share one DSM session. The single NAS from `.env` is called `default`.
- Only an unlimited `full` key may use `synology_login` and `synology_logout`, because clients share the DSM sessions.
- Creating, revoking and requiring keys takes effect without a restart. A tool call already running is not interrupted.
- The [audit trail](#-audit-trail-and-tool-annotations) records which client made each call.
- If the key file is damaged or readable by other users, the server refuses requests instead of running open.

#### Network

- Over plain HTTP a key can be read by anyone able to capture the traffic. Put the server behind an HTTPS reverse proxy (above) where that matters, and do not expose the port to the internet.
- Leave the published port on loopback (`docker-compose.http.yml` binds `127.0.0.1:8765`) when a reverse proxy on the same host is the only client.
- `MCP_HTTP_ALLOWED_HOSTS` / `MCP_HTTP_ALLOWED_ORIGINS` protect browsers against DNS rebinding and default to loopback. Behind a reverse proxy set both, minding the differing formats — hosts are bare (`synology-mcp.example.com`), origins are scheme-qualified (`https://synology-mcp.example.com`), as in the commented examples in `docker-compose.http.yml`. They are **not** authentication.
- Use a [dedicated DSM account](#️-configuration-options) for each NAS: whatever a client may do here, DSM's own permissions still apply.

## 🖥️ Web Portal

Manage NAS units and API keys in the browser. The portal is part of the HTTP server, at `/portal` on the same port:

![NAS units in the web portal](assets/portal-nas.png)

- **NAS units** — add, edit and remove any number of them. Each login is checked before it is stored, including 2FA, and passwords are encrypted and never shown again. Changes apply without a restart.
- **API keys** — create one per client, choose what it may do and which NAS it may use, revoke it, and require a key from every client.
- **Activity** — see which client did what, and changes made in the portal.

![API keys in the web portal](assets/portal-keys.png)

### First use

1. Start the server over HTTP ([Docker](#-remote-streamable-http-deployment), or `MCP_HTTP=true python main.py`). It needs no NAS settings: remove `SYNOLOGY_URL`, `SYNOLOGY_USERNAME` and `SYNOLOGY_PASSWORD` and add the NAS in the portal instead.
2. Open `http://127.0.0.1:8765/portal` and create the portal account. This needs a setup code that only someone with access to the server can get, so nobody else on the network gets there first:

   ```bash
   docker compose -f docker-compose.http.yml exec synology-mcp-http python main.py portal setup-code
   ```

   Without Docker: `python main.py portal setup-code`. There is one account. Once it exists, nobody can register another.
3. Create an API key for each client, add it there, then choose **Require keys**. Until then, whoever reaches the port can use every NAS you add.
4. Add each NAS with [a DSM account made only for this server](#️-configuration-options).

A NAS that comes from `.env` or `settings.json` is listed too. **Import** stores it encrypted; delete the password from the file afterwards.

### Opening it from another computer

The compose file publishes the port on this computer only. Either put an [HTTPS reverse proxy](#reverse-proxy) in front, or publish it on your home network by changing the port line to `"8765:8765"`. Both need the address you type into the browser in `MCP_HTTP_ALLOWED_HOSTS`, for example `192.168.1.20:8765`. Over plain HTTP, others on the network could read the portal password and the keys; HTTPS prevents that. Do not expose the portal to the internet.

### Details

- The portal password is stored as a salted scrypt hash. After five wrong attempts each further one has to wait, up to a minute. Behind a reverse proxy everyone shares its address for this, unless you set uvicorn's `FORWARDED_ALLOW_IPS` to the proxy's address; the proxy must then set `X-Forwarded-For` itself. Until then, someone on your network who keeps guessing can block sign-in for as long as they continue; open sessions, MCP clients and the command line are not affected. A sign-in lasts 12 hours or until the server restarts.
- An API key never opens the portal, so a client cannot give itself more access.
- Forgot the password? `python main.py portal reset` removes the portal account and keeps NAS accounts and keys. Then register again with a new setup code.
- `MCP_PORTAL=false` turns the portal off. The command line does the same work: `python main.py keys` and `python main.py nas`.
- **Activity** shows the latest 200 entries of the [audit trail](#-audit-trail-and-tool-annotations), which also records portal changes.

## 🌟 Xiaozhi Integration

**New unified architecture supports both clients simultaneously!**

### How It Works

- **ENABLE_XIAOZHI=false** (default): Standard MCP server for Claude/Cursor via stdio
- **ENABLE_XIAOZHI=true**: Multi-client bridge supporting both:
  - 📡 **Xiaozhi**: WebSocket connection
  - 💻 **Claude/Cursor**: stdio connection

### Setup Steps

1. **Add to your .env file:**
```bash
ENABLE_XIAOZHI=true
XIAOZHI_TOKEN=your_xiaozhi_token_here
```

2. **Run normally:**
```bash
# Same command, different behavior based on environment
python main.py
# OR
docker-compose up
```

### Key Features
- ✅ **Zero Configuration Conflicts**: One server, multiple clients
- ✅ **Parallel Operation**: Both clients can work simultaneously  
- ✅ **All Tools Available**: Xiaozhi gets access to all Synology MCP tools
- ✅ **Backward Compatible**: Existing setups work unchanged
- ✅ **Auto-Reconnection**: Handles WebSocket connection drops
- ✅ **Environment Controlled**: Simple boolean flag to enable/disable

### Startup Messages

**Claude/Cursor only mode:**
```
🚀 Synology MCP Server
==============================
📌 Claude/Cursor only mode (ENABLE_XIAOZHI=false)
```

**Both clients mode:**
```
🚀 Synology MCP Server with Xiaozhi Bridge
==================================================
🌟 Supports BOTH Xiaozhi and Claude/Cursor simultaneously!
```

## 🧾 Audit Trail and Tool Annotations

Every tool call appends a JSON result record to `logs/audit.jsonl` — the tool, its risk class, the path it acted on, redacted arguments, the outcome and the duration. It is deliberately independent of DSM: reading Log Center needs an admin account, and the MCP account is not one (`SYNO.Core.SyslogClient.Log` returns error 105).

```json
{"ts":"2026-10-23T01:25:36.412+00:00","event":"tool_call","run":"9f3c1a2b8d4e","pid":7,
 "tool":"delete","risk":"destructive","target":"/media/library/Movies/Old/Movie.mkv",
 "args":{"path":"/media/library/Movies/Old/Movie.mkv"},"outcome":"ok","duration_ms":41}
```

- **Fail closed for destructive calls.** Before a tool classified `destructive` runs, the server persists and flushes a `tool_intent` record. If it cannot, the call is refused with `audit_unavailable` — an unrecorded destructive action is not allowed to happen. Set `MCP_AUDIT=false` only if you deliberately want no trail (and no such protection).
- **`duration_ms` is a measurement or `null`.** Records that are not timed calls carry `null`: the `tool_intent` marker, `delete_placement`, the refusals decided during validation (`unknown_tool`, `rejected_unknown_argument`, `rejected_by_profile`, the `confirmation_*` refusals), and `confirmation_requested`, which asks the client for consent rather than refusing. The `_record_audit` paths among those used to record the monotonic clock's absolute reading — a `duration_ms` of ~1.1e9 on a machine with 12.8 days of uptime — while the two direct writes used `0`, which reads as "took no time". The `ok`/`error` record of a completed call still reports a measured duration.
- **Best effort after the fact.** If the append fails after an action already ran, the loss is reported on stderr and the tool result is unchanged.
- **Secrets are masked by key name** (`password`, `passwd`, `token`, `api_key`, `session`, `sid`, `chap_password`, …); long values such as file bodies are truncated to 512 characters.
- **Rotation** is size-based: `audit.jsonl` → `.1` … `.5` by default.

Tools also carry **MCP annotations** (`readOnlyHint`, `destructiveHint`), declared on each tool's `ToolSpec` in `src/tools/` next to its description, JSON schema and handler. A spec cannot be constructed without a classification, so no tool can ship unannotated. They let a client with approval UI prompt on the calls that matter, but they are **hints**: a client may ignore them. The server separately derives its own tier from the same declared annotations with `tool_policy.risk_for` — including the `overwrite`/`password` escalations — and enforces the confirmation gate and audit preflight with that tier.

### Destructive calls need confirmation

A destructive call, including `create_file`, `copy_file`, or `move_file` with `overwrite: true`, first returns an MCP `2026-07-28` `InputRequiredResult` with a confirmation form and HMAC-signed `requestState`. The client collects consent and retries the exact call. State has a fresh nonce, expires, is consumed atomically once, and is invalidated by a server restart.

Clients without this protocol and form capability receive `confirmation_required`; there is no model-callable token issuer or legacy approval fallback. `MCP_CONFIRM=off` explicitly disables the gate. Audit records carry `confirmation: round-trip | none`. The client's UI is responsible for human consent: a server cannot distinguish an actual human response from a client that automatically accepts forms.

```json
{"event":"tool_call","tool":"delete","risk":"destructive",
 "target":"/media/library/a.mkv","outcome":"ok","confirmation":"round-trip"}
```

### Confining File Station writes

`MCP_FILESTATION_WRITE_PATHS` confines writes to chosen subtrees, and a NAS entry overrides it per device:

```bash
MCP_FILESTATION_WRITE_PATHS=/volume1/media,/volume1/backups
```

```json
{
  "synology": {
    "nas1": {
      "host": "192.168.1.10",
      "filestation_write_paths": ["/volume1/docker/app/config"]
    }
  }
}
```

It applies to `create_directory`, `create_file`, `upload_file`, `copy_file`, `move_file`, `rename_file` and `delete`; with file copies only the destination is checked, while a move checks both ends because removing the source is a write too. A structurally valid path outside the list fails with `path_outside_roots` before any NAS call. Roots are canonicalized at startup and a malformed entry aborts startup rather than silently widening access; leaving the setting empty keeps today's behaviour. Independently of the list, a write whose target is a share, volume or filesystem root is always refused.

Writes under `/homes`, which holds everyone's private folders, are refused unless the list names one home folder, for example `MCP_FILESTATION_WRITE_PATHS=/homes/alice`. That is meant for an account without administrator rights that only has access to this folder. `/homes` alone opens nothing, the home folder itself cannot be renamed or replaced, and `delete` under `/homes` is always refused. Files there can still be lost: `overwrite=true` replaces them, and a client may move them to another listed folder and delete them there.

### Least privilege: tool profiles

`MCP_TOOL_PROFILE` decides which tools exist at all: `full` (default), `no_destructive` (read-only + additive only) or `read_only`. Dispatch applies the profile a second time: a listed additive tool that a call's arguments make destructive is refused before confirmation. No shipped tool has that shape today — every tool `risk_for` can escalate is withheld at registration — so this guards future tools rather than changing any current one. Filtering happens at registration, so a withheld tool is not listed and cannot be called — stronger than a client-side deny list, and useful when an agent should monitor a NAS without changing it. The startup log names the profile and the number of withheld tools, split by which filter withheld them (`MCP_TOOL_PROFILE` or `MCP_DISABLED_TOOL_DOMAINS`), so `full` with a domain disabled does not read as a contradiction. Session tools (`synology_login`/`synology_logout`) stay available in every profile: they change no NAS data and are the only way to read anything when auto-login is off.

**`MCP_DISABLED_TOOL_DOMAINS`** drops whole domains of tools from the catalog, for a deployment that manages part of the NAS another way and does not want the client able to reach it at all. Values are `tools/<domain>.py` module names, comma-separated:

```bash
MCP_DISABLED_TOOL_DOMAINS=container,nfs
```

| Domain | Tools | Covers |
|---|---|---|
| `session` | 4 | `synology_status`, `synology_list_nas`, `synology_login`, `synology_logout` |
| `file_station` | 12 | File Station: files, folders, uploads, links (`upload_file` only with `MCP_UPLOAD_DIR`) |
| `download_station` | 8 | Download Station tasks |
| `health` | 13 | system health, storage, DSM/package status, **`synology_lun_list`/`synology_lun_get`** |
| `update_security` | 9 | DSM update and hardening settings |
| `iscsi` | 8 | LUN create/delete, and targets |
| `container` | 34 | Container Manager: containers, projects, images, registries |
| `nfs` | 4 | NFS exports |
| `shares` | 1 | shared folders |
| `reverse_proxy` | 6 | Login Portal reverse proxy |
| `users` | 11 | users and groups |

Withheld means absent from `tools/list` and uncallable, same as a profile. The two filters compose: a tool must pass both. An unknown domain name aborts startup rather than silently filtering nothing, so a typo cannot leave the domain exposed.

Two cautions. Disabling `session` also removes `synology_login`/`synology_logout`. Those are registered whenever auto-login is off **or** no credentials are stored (over HTTP with the [web portal](#️-web-portal), only when auto-login is off), so the breakage is broader than it looks: a default `AUTO_LOGIN` deployment with no stored credentials is fully bricked too. Leave `session` out unless you know you want that. And disabling a domain is not a safety measure against a destructive tool in it — that is what the profiles and the confirmation gate are for.

The case this exists for is a NAS where part of the stack is managed elsewhere and the Container Manager tools are an expensive, disruptive reach into it — see the note below.

Container details are sanitized regardless of profile: `synology_container_get` keeps environment variable **names** (`env_keys`) and drops their values, because DSM returns database passwords and tokens in `Config.Env` and `profile.env_variables`.

#### Container Manager inventory is not a cheap read

`synology_container_health_summary`, `synology_container_disk_usage` and the image-prune inventory each ask DSM for its **whole** container list (`SYNO.Docker.Container` `list`, unbounded). On a large installation that is expensive and DSM-side: against ~90 containers a report observed DSM regenerating Container Manager profiles — including for containers created outside Container Manager — for 77 seconds and continuing after the 60-second client timeout, alongside DNS timeouts on the NAS.

Three things follow.

- These tools are classified read-only and are reachable even under `MCP_TOOL_PROFILE=read_only`. Their cost does not show in their risk tier.
- The container client has a 60-second timeout and normally reissues a request once after a session-lifecycle error (106/107/119). The container and image inventories — `synology_container_list`, `synology_container_image_list`, `synology_container_health_summary`, `synology_container_disk_usage`, the image-prune inventory, and `synology_container_image_delete` via its image lookup — opt out of that **reissue** only. A relogin is still attempted, so on a healthy connection the caller gets the failure back with a live session; if the relogin itself fails — an unreachable NAS, the case in the report above — the SID stays expired and the failure is returned as-is. The small lookup lists (`list_projects`, `list_networks`, `list_registries`) keep the retry.
- If you manage containers another way (Portainer, compose on the host), disable the domain rather than relying on the model not to call it:

```bash
MCP_DISABLED_TOOL_DOMAINS=container
```

We have not established that a bounded or paginated request avoids the regeneration, so this is a warning about observed DSM behaviour rather than a fix for it. Prefer `synology_container_get` for one container over an inventory call.

### Deletes go to a trash folder when the share can host one

`delete` moves the target into `<share>/#trash/<date>/` first — a same-share move, so no extra space — and only unlinks when the share cannot host a trash folder. Nothing is assumed about the layout: `MCP_TRASH=auto` probes, falls back to a normal delete if the folder cannot be created, and records the placement (`event: "delete_placement"`, `outcome: soft|hard`) in the audit trail. `always` refuses instead of falling back; `never` deletes directly. The result reports `soft_delete`, `trash_path`, `trash_root`, and `original_path`. Use the recorded paths to restore; the trash layout does not mirror the source tree.

If the MCP account cannot write the share root, point the trash inside the library with an absolute template: `MCP_TRASH_DIR=/media/library/.trash/{share}`.

This is **not** DSM's Recycle Bin and does not require it to be enabled. Share roots and ambiguous traversal paths are always refused. Once a move has been attempted, any failure stops deletion; it never triggers a hard-delete retry. Name collisions use a unique subdirectory, preserving previous trash entries. Trash must stay in the source share. There is no automatic purge or retention schedule; remove retained items only through an explicitly approved operation.

| Env var | Default | Meaning |
|---|---|---|
| `MCP_AUDIT` | `true` | `false` disables the trail and the destructive pre-flight |
| `MCP_AUDIT_LOG` | `logs/audit.jsonl` | Trail path (`./logs` is mounted in Docker) |
| `MCP_AUDIT_MAX_BYTES` | `10485760` | Rotate at this size (`0` disables rotation) |
| `MCP_AUDIT_KEEP` | `5` | Rotated files to keep |
| `MCP_CONFIRM` | `mrtr` | `mrtr` or `off` |
| `MCP_CONFIRM_TTL_SECONDS` | `300` | Confirmation state lifetime |
| `MCP_CONFIRM_SECRET` | — | HMAC key; otherwise generated once at `logs/.confirm-secret` |
| `MCP_TRASH` | `auto` | `auto`, `always`, or `never` |
| `MCP_TRASH_DIR` | `#trash` | Folder under the share, or an absolute `{share}` template |

The same settings can live in `settings.json` under `server.audit` (`enabled`, `path`, `max_bytes`, `keep`), `server.confirm` (`mode`, `ttl_seconds`) and `server.trash` (`mode`, `dir`).

## 🛠️ Available MCP Tools

### 🔐 Authentication
- **`synology_status`** - Check authentication status and active sessions
- **`synology_list_nas`** - List all configured NAS units from settings.json
- **`synology_login`** - Authenticate with Synology NAS *(conditional)*
- **`synology_logout`** - Logout from session *(conditional)*

### 📁 File System Operations
- **`list_shares`** - List all available NAS shares
- **`list_directory`** - List directory contents with metadata
  - `path` (required): Directory path starting with `/`
- **`get_file_info`** - Get detailed file/directory information
  - `path` (required): File path starting with `/`
- **`get_file_content`** - Read strict UTF-8 text or lossless base64 content
  - `path` (required): File path starting with `/`
  - `encoding` (optional): `text` (default) or `base64`
  - `max_bytes` (optional): Maximum raw bytes to read (default 1 MiB, hard limit 8 MiB)
- **`search_files`** - Recursively search for files and folders by name
  - `path` (required): Search directory
  - `pattern` (required): Case-insensitive substring of the name (e.g., `invoice`, `.pdf`). Wildcards are not special — DSM matches `report` and `*report*` identically.
- **`create_file`** - Create new files with content
  - `path` (required): Full file path starting with `/`
  - `content` (optional): File content (default: empty string)
  - `overwrite` (optional): Overwrite existing files (default: false; an existing file is then an error)
  - `encoding` (optional): `text` (default) or strict `base64`; decoded content is limited to 8 MiB
- **`upload_file`** - Upload a file of any size from the server's own disk *(only with `MCP_UPLOAD_DIR`)*
  - `source` (required): File path relative to the upload directory
  - `path` (required): Full destination file path; missing parent folders are created
- **`create_directory`** - Create new directories
  - `folder_path` (required): Parent directory path starting with `/`
  - `name` (required): New directory name
  - `force_parent` (optional): Create parent directories if needed (default: false)
- **`delete`** - Delete files or directories (auto-detects type)
  - `path` (required): File/directory path starting with `/`
- **`rename_file`** - Rename files or directories
  - `path` (required): Current file path
  - `new_name` (required): New filename
- **`move_file`** - Move files to new location
  - `source_path` (required): Source file path
  - `destination_path` (required): Destination path
  - `overwrite` (optional): Overwrite existing files
- **`copy_file`** - Copy a regular file inside the NAS without sending its bytes through the MCP client
  - `source_path` (required): Source file path
  - `destination_folder` (required): Existing destination directory; the filename is preserved
  - `overwrite` (optional): Overwrite an existing same-named file (default: false)

#### Large uploads

`create_file` carries its content through the model, hence its 8 MiB limit. For anything
larger, set `MCP_UPLOAD_DIR` to an absolute directory the server can read, and
`upload_file` streams files from there to the NAS. With Docker, mount it read-only:

```yaml
    environment:
      - MCP_UPLOAD_DIR=/uploads
    volumes:
      - /srv/uploads:/uploads:ro
```

It never replaces a file: an existing destination is an error, and there is no overwrite
option. It checks the byte count on the NAS afterwards and never deletes the source. If an
upload fails that check, the bad file stays on the NAS for you to inspect. An upload stops
if the source changes meanwhile, but a paused download looks like a finished file, so only
put complete files there. File names with double quotes, backslashes or control characters
are refused. There is no limit on the total size: use a DSM quota if that matters. Symlinks and
`..` are refused in `source`, so whoever fills the directory cannot make the server upload
its own files, such as `settings.json`. Hard links cannot be told apart from ordinary
files, so make sure whoever fills the directory cannot link to other files the server can
read: a separate filesystem, or a container that sees only this directory. Mounting it
read-only into the server does not prevent that. Every client of the server can upload anything in
the directory, so mount a dedicated one. Not available on Windows outside Docker.

`copy_file` verifies the destination path and byte count. It is not a consistent
backup method for a live SQLite database; use SQLite's online backup mechanism
for databases that may be changing during the copy.

### 📥 Download Station Management
- **`ds_get_info`** - Get Download Station information
- **`ds_list_tasks`** - List all download tasks with status
  - `offset` (optional): Pagination offset
  - `limit` (optional): Max tasks to return
- **`ds_create_task`** - Create new download task
  - `uri` (required): Download URL or magnet link
  - `destination` (optional): Download folder path
- **`ds_pause_tasks`** - Pause download tasks
  - `task_ids` (required): Array of task IDs
- **`ds_resume_tasks`** - Resume paused tasks
  - `task_ids` (required): Array of task IDs  
- **`ds_delete_tasks`** - Delete download tasks
  - `task_ids` (required): Array of task IDs
  - `force_complete` (optional): Force delete completed
- **`ds_get_statistics`** - Get download/upload statistics

### 🏥 Health Monitoring
- **`synology_system_info`** - Get system model, serial, DSM version, uptime, temperature
- **`synology_utilization`** - Get real-time CPU, memory, swap, and disk I/O utilization
- **`synology_disk_health`** - List all physical disks with SMART status, model, temp, size
- **`synology_disk_smart`** - Get detailed SMART attributes for a specific disk
- **`synology_volume_status`** - List all volumes with status, size, usage, filesystem type
- **`synology_storage_pool`** - List RAID/storage pools with level, status, member disks
- **`synology_lun_list`** - List all iSCSI LUNs with name, UUID, size, type, status and backing volume. To see which target a LUN is attached to, use `synology_target_list` - DSM does not report mappings on the LUN side.
- **`synology_lun_get`** - Get details for a single iSCSI LUN
  - `name` (required): LUN name or UUID from `synology_lun_list` output
- **`synology_network`** - Get network interface status and transfer rates

### 🔄 DSM Updates & Security Posture
- **`synology_update_status`** - Read-only: installed DSM version, available update (version, security release, whether it reboots), download/install state, packages with pending updates, auto-update policy
- **`synology_security_posture`** - Read-only: QuickConnect, auto-block and its allow list, Telnet/SSH, HTTPS redirect, firewall, 2FA enforcement, admin/guest account state, administrators, Security Advisor findings
- **`synology_terminal_set`** - Turn Telnet/SSH on or off *(confirm=true)*
- **`synology_autoblock_set`** - Configure auto-block; enabling with an empty allow list is refused *(confirm=true)*
- **`synology_autoblock_allow_add` / `_remove`** - Manage the never-block allow list *(confirm=true)*
- **`synology_https_redirect_set`** - Toggle DSM's HTTP→HTTPS redirect; restarts the web server *(confirm=true)*
- **`synology_dsm_update_download`** - Download the available DSM update; installs nothing *(confirm=true)*
- **`synology_dsm_update_install`** - Dry-run DSM's pre-install checks, or install with blockers/warnings/EULA each explicitly accepted; the NAS may reboot *(confirm=true to install)*

### SAN Manager (iSCSI provisioning)

Wraps `SYNO.Core.ISCSI.LUN` and `SYNO.Core.ISCSI.Target`. Verified against DSM
7.3.2-86009 Update 4 on an RS1221+; other DSM builds may differ, and DSM's own
refusal is reported as given rather than second-guessed.

- **`synology_lun_create`** - Create a LUN on a volume; returns its `uuid` and `lun_id`
  - `name`, `location` (e.g. `/volume2`), `size` (**in bytes**) required
  - `type` (optional): `thin` (default, DSM `BLUN`), `advanced`, `file`, or a raw
    DSM type name. Note `thin` and `THIN` are **different**: lowercase is the
    friendly alias for `BLUN`, uppercase is DSM's distinct legacy type. Thick
    types were refused on the btrfs volume this was tested against.
  - `description` (optional)
- **`synology_lun_delete`** - **DESTRUCTIVE.** Delete a LUN and everything on it
  - `uuid` and `confirm: true` required
- **`synology_target_list`** - List targets with IQN, auth type, and the LUNs mapped to each
- **`synology_target_get`** - Get one target by `target_id`
- **`synology_target_create`** - Create a target; returns its `target_id`
  - `name` required; `iqn` defaults to `iqn.2000-01.com.synology:<name>`
  - `chap_user` + `chap_password` enable CHAP. **Supply both or neither** -
    one alone, or an empty string, is refused rather than quietly producing a
    target with no authentication. **With neither, the target accepts any
    initiator that can reach it.**
  - `max_sessions` (optional, 0 = DSM default)
- **`synology_target_map_lun`** - Map LUNs to a target (`target_id`, `lun_uuids`)
- **`synology_target_unmap_lun`** - **DESTRUCTIVE.** Unmap LUNs, disconnecting any
  initiator using them (`target_id`, `lun_uuids`, `confirm: true`)

These tools reject any argument they do not declare, rather than ignoring it: a
misspelled `chap_user` would otherwise create an unauthenticated target, and a
misspelled `type` would silently take the default.

- **`synology_ups`** - Get UPS status, battery level, power readings
- **`synology_services`** - List installed packages and their running status
- **`synology_system_log`** - Get recent system log entries
- **`synology_health_summary`** - Aggregate system info, utilization, disk health, and volume status

### 🐳 Container Manager
- **`synology_container_list`** - List Container Manager containers
  - `offset` (optional): Pagination offset
  - `limit` (optional): Maximum containers to return
  - `container_type` (optional): Container filter (default: `all`)
- **`synology_container_health_summary`** - Summarize container status, health, restart counts, and images
- **`synology_container_disk_usage`** - Show the read-only disk-usage summary available through Container Manager APIs
- **`synology_container_get`** - Get a Container Manager container
  - `name` (required): Container name
- **`synology_container_start`** - Start a Container Manager container
  - `name` (required): Container name
- **`synology_container_stop`** - Stop a Container Manager container
  - `name` (required): Container name
- **`synology_container_restart`** - Restart a Container Manager container
  - `name` (required): Container name
- **`synology_container_delete`** - Delete a Container Manager container
  - `name` (required): Container name
  - `force` (optional): Force deletion (default: false)
  - `preserve_profile` (optional): Preserve Synology container profile (default: true)
- **`synology_container_logs`** - Get Container Manager container logs
  - `name` (required): Container name
  - `since` (optional): Log start time/filter
  - `offset` (optional): Pagination offset (default: 0)
  - `limit` (optional): Maximum log lines to return (default: 1000)
- **`synology_container_resource`** - Get real-time resource usage for a Container Manager container
  - `name` (required): Container name
- **`synology_container_project_list`** - List Container Manager projects
- **`synology_container_project_get`** - Get a Container Manager project (Compose, environment, and secret fields are omitted)
  - `name` (required): Project name
- **`synology_container_project_create`** - Create and save a Container Manager project definition
  - `name` (required): Project name
  - `share_path` (required): Project folder path on the NAS
  - `content` (required): Docker Compose YAML content
  - `enable_service_portal` (optional): Enable Synology service portal (default: false)
  - `service_portal_name` (optional): Service portal name
  - `service_portal_port` (optional): Service portal port
  - `service_portal_protocol` (optional): Service portal protocol (default: `http`)
  - Saves the Compose definition; call `synology_container_project_build` to materialize it.
- **`synology_container_project_update`** - Update a Container Manager project
  - `name` (required): Project name
  - `content` (required): Docker Compose YAML content
  - `enable_service_portal` (optional): Enable Synology service portal
  - `service_portal_name` (optional): Service portal name
  - `service_portal_port` (optional): Service portal port
  - `service_portal_protocol` (optional): Service portal protocol
- **`synology_container_project_start`** - Start a Container Manager project
  - `name` (required): Project name
- **`synology_container_project_stop`** - Stop a Container Manager project
  - `name` (required): Project name
- **`synology_container_project_restart`** - Restart a Container Manager project
  - `name` (required): Project name
- **`synology_container_project_build`** - Materialize or rebuild a saved Container Manager project
  - `name` (required): Project name
- **`synology_container_project_clean`** - Clean a Container Manager project
  - `name` (required): Project name
- **`synology_container_project_delete`** - Delete a Container Manager project
  - `name` (required): Project name
- **`synology_container_image_list`** - List Container Manager images
  - `offset` (optional): Pagination offset
  - `limit` (optional): Maximum images to return
  - `show_dsm` (optional): Include DSM images (default: false)
- **`synology_container_image_get`** - Get a Container Manager image
  - `name` (required): Image repository name
  - `tag` (optional): Image tag (default: `latest`)
- **`synology_container_image_delete`** - Delete a Container Manager image
  - `name` (required): Image repository name
  - `tag` (optional): Image tag (default: `latest`)
- **`synology_container_image_prune`** - Remove images unused by any container
  - **`synology_container_image_prune_preview`** provides a read-only candidate list before cleanup
  - Uses only Container Manager APIs to delete safely identifiable unused tagged images and reports dangling images it cannot remove through DSM
  - Does not remove containers, networks, or build cache
- **`synology_container_image_pull`** - Pull a Container Manager image
  - `repository` (required): Image repository name
  - `tag` (optional): Image tag (default: `latest`)
- **`synology_container_registry_list`** - List Container Manager registries
- **`synology_container_registry_search`** - Search Container Manager registries
  - `query` (required): Image search query
  - `offset` (optional): Pagination offset
  - `limit` (optional): Maximum results to return
- **`synology_container_registry_tags`** - List tags for a registry image
  - `repository` (required): Image repository name
  - `offset` (optional): Pagination offset
  - `limit` (optional): Maximum tags to return
- **`synology_container_registry_download`** - Download a registry image
  - `repository` (required): Image repository name
  - `tag` (optional): Image tag (default: `latest`)
- **`synology_container_network_list`** - List Container Manager networks
- **`synology_container_network_get`** - Get a Container Manager network
  - `name` (required): Network name
- **`synology_container_network_create`** - Create a Container Manager network
  - `name` (required): Network name
  - `driver` (optional): Network driver (default: `bridge`)
  - `subnet` (optional): Subnet CIDR
  - `gateway` (optional): Gateway IP
  - `ip_range` (optional): Allocatable IP range CIDR
  - `enable_ipv6` (optional): Enable IPv6 (default: false)
- **`synology_container_network_delete`** - Delete a Container Manager network
  - `name` (required): Network name

### 📦 NFS Management
- **`synology_nfs_status`** - Get NFS service status and configuration
- **`synology_nfs_enable`** - Enable or disable the NFS service
- **`synology_nfs_list_shares`** - List all shared folders with their NFS permissions
- **`synology_nfs_set_permission`** - Set NFS client access permissions on a shared folder

### 🔀 Login Portal Reverse Proxy
- **`synology_reverse_proxy_list`** - List reverse proxy entries (Control Panel → Login Portal → Advanced → Reverse Proxy) with source, destination, HSTS, WebSocket, custom headers and access control profile
- **`synology_reverse_proxy_get`** - Get one entry by UUID or description
- **`synology_access_control_profile_list`** - List the access control profiles an entry can reference
- **`synology_reverse_proxy_create`** - Create an entry; refused if the description is already in use
- **`synology_reverse_proxy_update`** - Change some fields of an entry, keeping the rest
- **`synology_reverse_proxy_delete`** - **DESTRUCTIVE.** Delete an entry *(requires `confirm=true`)*
- Every write makes DSM rebuild and reload its nginx configuration, which can take a minute on small NAS models. A write that times out is reported with `outcome_unknown: true` — list before retrying.

## 🧠 Agent usage

The MCP is designed to be driven by an agent. These rules keep tool use predictable.

### Target and auth

- Start with `synology_list_nas` and `synology_status` when the NAS or the session is unclear. With one NAS configured, omit `nas_name`. With several, a call that can change something must name its NAS. A read without `nas_name` goes to the first one configured and fails when that one cannot be reached. With `AUTO_LOGIN=false`, the first call must pass a listed `nas_name` (which starts the lazy login) or call `synology_login`.
- Auto-login is on by default (`AUTO_LOGIN=true`). Don't call `synology_login` before every request — it is registered only when auto-login is off, or on with no stored credentials (then it is the way to log in from the tool's arguments). If a tool returns an auth error, check `synology_status` first. With stored credentials, fix them or the 2FA material and restart so auto-login can run; with none stored, call `synology_login`, or ask the user to add the NAS in the web portal if that tool is not listed.
- Multiple NAS units: pass `nas_name` (preferred) or `base_url`, never both. Ask which NAS when the request is ambiguous.

### Pick the aggregate tool

- "How is the NAS doing?" → `synology_health_summary` once, not `synology_system_info` + `synology_utilization` + `synology_disk_health` + `synology_volume_status`.
- `synology_health_summary` omits any section whose sub-call failed and still reports `success: true`. Check for the expected keys (`system`, `utilization`, `disks`, `volumes`, `storage_pools`, `network`, `ups`) and call the matching individual tool for a missing one.
- Use the individual tools for one specific reading.

### Paths and shares

- Paths are absolute and start with `/`; user data lives under `/volume1/` (or the next volume).
- A share is a top-level mount (`synology_create_share`); a folder inside it is `create_directory`. List the parent before using a path you did not get from a listing.

### Destructive operations

- Destructive tools require the MCP 2026-07-28 confirmation round trip (`MCP_CONFIRM=mrtr`, default). A client that cannot confirm receives `confirmation_required`; stop rather than retrying without confirmation.
- `delete` moves the target into a dated folder under the configured trash directory (`#trash` unless `MCP_TRASH_DIR` says otherwise) when the trash policy allows it, and reports `soft_delete` / `trash_path`; use the returned `trash_path` to recover. `MCP_TRASH=never` skips the trash; `always` refuses with `trash_unavailable` if the trash cannot be used; under the default `auto` any trash-unavailable condition, including a failed read of the target, falls back to a permanent delete (`soft_delete: false`, no `trash_path`). Trash is independent of the DSM Recycle Bin — check `soft_delete` before promising recovery.
- Read before deleting: `get_file_info` for a path, `ds_list_tasks` for download IDs, `synology_get_user` for accounts, `synology_reverse_proxy_get` for proxy entries, and the matching `*_get` tool before `synology_container_delete`, `synology_container_project_delete`, `synology_container_image_delete`, or `synology_container_network_delete`. These tools have no undo.
- Mounted NAS paths: `diskutil unmount` first, then remove only the empty mount directory with `rmdir`.

### Container Manager

- GHCR: confirm in `synology_container_registry_list` that GitHub Container Registry is the active (`using`) registry — an unqualified `owner/image` resolves against whichever registry is active, so it can silently pull a same-named Docker Hub image; on `2202` switch the registry in DSM. With GHCR active, try `owner/image` first and `ghcr.io/owner/image` second, then confirm with `synology_container_image_list`.
- Runtime DNS restart loops with `Temporary failure in name resolution`: for a single-port app that no other service reaches by name and whose port is free on the host, use `network_mode: host` and drop `ports:`. The app then listens directly on the host, so the `ports:` mapping no longer applies — check the app's bind address and port, because clients may need a different port and service-name resolution and port isolation are lost. Do not reach for `dns:` first.

### Recovery runbook

[`skills/synology-recovery/`](skills/synology-recovery/) is the companion runbook for **restoring files from Btrfs share snapshots** after an accidental delete, a failed bulk operation, or a runaway script. It covers inventory, diffing a snapshot against the live share, missing-only reflink restore that shares existing data blocks, verification, and the stale-mount trap that makes a damaged share look emptier than it is. Snapshot access needs an admin path (DSM UI or SSH with `sudo`); the MCP account can verify the result but cannot read `/volume1/@sharesnap`.

## ⚙️ Configuration Options

> **⚠️ Create a DSM account only for this server, on every NAS**
>
> Do not give the server your own account or an administrator. In DSM, open **Control Panel → User & Group → Create** and make one, for example `mcp-service`, then:
> - Allow only the shared folders and applications the tools you use need. File Station tools need **File Station**; Download Station tools need **Download Station**.
> - Use a different password on each NAS, so one leaked password opens one NAS.
> - Turn on 2FA if your DSM policy asks for it; see [2FA / OTP Accounts](#2fa--otp-accounts-optional).
>
> DSM then limits what the server can reach even if a client misbehaves, its log shows what the server did, and you can disable the account without locking yourself out. Some tools (Container Manager, users, system settings) work only with an administrator. If you need them, still use a separate account, and limit clients with [API keys](#api-keys) or [tool profiles](#least-privilege-tool-profiles).

### Using settings.json (Recommended)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SYNOLOGY_URL` | Yes* | - | NAS base URL (e.g., `http://192.168.1.100:5000`) |
| `SYNOLOGY_USERNAME` | Yes* | - | Username for authentication |
| `SYNOLOGY_PASSWORD` | Yes* | - | Password for authentication |
| `AUTO_LOGIN` | No | `true` | Auto-login on server start |
| `VERIFY_SSL` | No | `false` | Verify SSL certificates |
| `DEBUG` | No | `false` | Enable debug logging |
| `ENABLE_XIAOZHI` | No | `false` | Enable Xiaozhi WebSocket bridge |
| `XIAOZHI_TOKEN` | Xiaozhi only | - | Authentication token for Xiaozhi |
| `XIAOZHI_MCP_ENDPOINT` | No | `wss://api.xiaozhi.me/mcp/` | Xiaozhi WebSocket endpoint |

*Required for auto-login and default operations

### Using settings.json (Multi-NAS Support)

For managing multiple Synology NAS devices, use the XDG standard config directory (`~/.config/synology-mcp/settings.json`):

```bash
mkdir -p ~/.config/synology-mcp
touch ~/.config/synology-mcp/settings.json
chmod 600 ~/.config/synology-mcp/settings.json  # Important: secure permissions!
```

**Note:** This follows the [XDG Base Directory Specification](https://specifications.freedesktop.org/basedir-spec/basedir-spec-latest.html) - `~/.config/` is the standard location for user configuration files on Linux/macOS. You can customize the location by setting the `XDG_CONFIG_HOME` environment variable.

**With Docker:**
The docker-compose.yml automatically mounts your `~/.config/synology-mcp` directory into the container at `/home/mcpuser/.config/synology-mcp`, so multi-NAS works out of the box with Docker as well.

**settings.json format:**
```json
{
  "synology": {
    "nas1": {
      "host": "192.168.1.100",
      "port": 5000,
      "username": "mcp-service",
      "password": "your_password",
      "note": "Primary NAS at home"
    },
    "nas2": {
      "host": "192.168.1.200",
      "port": 5001,
      "username": "mcp-service",
      "password": "your_password",
      "note": "Backup NAS"
    },
    "nas3": {
      "url": "https://nas.example.com",
      "username": "mcp-service",
      "password": "your_password",
      "note": "NAS behind a reverse proxy"
    }
  },
  "xiaozhi": {
    "enabled": false,
    "token": "your_xiaozhi_token",
    "endpoint": "wss://api.xiaozhi.me/mcp/"
  },
  "server": {
    "auto_login": true,
    "verify_ssl": false,
    "session_timeout": 3600,
    "debug": false,
    "log_level": "INFO"
  }
}
```

**Configuration fields:**
| Field | Required | Description |
|-------|----------|-------------|
| `host` | Yes* | NAS hostname or IP address |
| `port` | No | API port (default: 5000 for HTTP, 5001 for HTTPS) |
| `url` | Yes* | Full base URL (e.g., `https://nas.example.com`); wins over `host`/`port` — use for a NAS behind a reverse proxy |
| `username` | Yes | NAS username |
| `password` | Yes** | NAS password |
| `password_env` | Yes** | Name of an environment variable holding the NAS password, read when settings.json is loaded, so the password is never stored in the file |
| `otp_code` | No | One-shot 6-digit 2FA code (first login only, then remove) |
| `device_id` | No | Long-lived trusted-device token from DSM (`did`); skip OTP on all future logins |
| `note` | No | Optional description for your reference |

*Either `host` or `url` is required per NAS entry.

**Password source — set exactly one of `password` or `password_env`.** An entry with both, or whose variable is unset or empty, is skipped with a warning. Use `password_env` when a launcher fetches the password from a secret manager at start (for example `"password_env": "NAS1_PASSWORD"`); under Docker, add `- NAS1_PASSWORD` under the existing `environment:` list in docker-compose.yml, or the entry is skipped at startup.

**Notes:**
- The server will use port 5001 (HTTPS) if port is 5001, otherwise defaults to HTTP (5000)
- The `host`/`port` form always appends a port and derives the scheme from it, so it cannot express `https://nas.example.com` on the default 443 — set `url` directly for reverse-proxied setups
- File permissions: `chmod 600 ~/.config/synology-mcp/settings.json` is required for security
- The server will refuse to load settings if permissions are too open
- Both .env and settings.json can be used together (settings.json takes priority)

### Storing NAS accounts encrypted

Instead of writing a password into `settings.json`, the server can store the account itself:

```bash
# In Docker, prefix each command with: docker compose run --rm synology-mcp
# or: docker compose -f docker-compose.http.yml run --rm synology-mcp-http
python main.py nas add home --url https://192.168.1.10:5001 --username mcp-service
python main.py nas add office --url https://192.168.1.20:5001 --username mcp-service --otp
python main.py nas list
python main.py nas remove office
```

`nas add` asks for the password (and with `--otp` for the 6-digit code), logs in once to check them, and stores nothing if DSM refuses. With `--otp` it keeps the trusted-device token, so later logins need no code; if DSM returns none, the command warns that the next login needs a code again. Restart the server to pick up a change. `--write-path` sets the [write limit](#confining-file-station-writes) for that NAS.

| File in `MCP_DATA_DIR` | Content |
|---|---|
| `nas.json` | Addresses and user names; passwords and device tokens encrypted with AES-256-GCM |
| `master.key` | The encryption key, created on first use. `MCP_MASTER_KEY_FILE` puts it elsewhere, for example a mounted secret made with `openssl rand -base64 32`; its permissions are then up to you |
| `api_keys.json` | [API key](#api-keys) names, limits and hashes |

`MCP_DATA_DIR` defaults to the directory of `settings.json`; the compose files use a named volume. Back up `master.key` separately from `nas.json`: together they give away the passwords, and without the key the accounts must be added again. Encryption protects a leaked file or backup. It cannot protect against someone who controls the host, because the server has to be able to read the passwords itself.

A stored NAS takes precedence over a `settings.json` entry of the same name. As with `settings.json`, `SYNOLOGY_URL` is ignored once a named NAS exists. Each address can be stored once.

These files get the same permission check as `settings.json`, including the Windows ACL check described below.

### ⚠️ Security Recommendations

**settings.json File Permissions:**
- **Linux/macOS (POSIX):** `chmod 600 ~/.config/synology-mcp/settings.json` is required. The server refuses to load the file if it is group- or world-readable/writable, or owned by another user.
- **Windows:** Access control is enforced via NTFS ACLs, not POSIX mode bits. The server audits the file's security descriptor and refuses to load unless **all three** hold: (1) the owner SID matches the current user; (2) the DACL is present (a NULL DACL — "everyone full access" — is rejected); (3) no allow-ACE grants access to a principal outside the allowlist: the current user, `NT AUTHORITY\SYSTEM`, and `BUILTIN\Administrators`. Any inherited `Everyone` / `BUILTIN\Users` / `Authenticated Users` grant fails the check.
  - Requires the optional [`pywin32`](https://pypi.org/project/pywin32/) package: `pip install pywin32`. **If pywin32 is not installed, the server fails closed and refuses to load `settings.json`.** Operators who accept the risk of an unverified file can opt back in by setting `SYNOLOGY_MCP_ALLOW_UNVERIFIED_WINDOWS_ACL=true`.
  - The server resolves the file via `XDG_CONFIG_HOME` (default `Path.home() / ".config"`), so on Windows it lives at `%USERPROFILE%\.config\synology-mcp\settings.json` unless `XDG_CONFIG_HOME` is set.
  - Lock down the file from an elevated PowerShell prompt (uses the same path the server loads):

    ```powershell
    # Resolve the path the SAME way the server does: $XDG_CONFIG_HOME if set,
    # otherwise %USERPROFILE%\.config. This honors the override documented above.
    $cfg = if ($env:XDG_CONFIG_HOME) { $env:XDG_CONFIG_HOME } else { "$env:USERPROFILE\.config" }
    $f = "$cfg\synology-mcp\settings.json"

    # The server's ACL audit requires: owner == current user, no NULL DACL, and
    # no allow-ACE outside {current user, SYSTEM, Administrators}. The steps
    # below enforce all three.
    #
    # Use the *<SID> form for every built-in principal: account names like
    # "Administrators" / "Everyone" / "Users" are localized on non-English
    # Windows (e.g. German "Administratoren") and won't resolve. The
    # locale-independent SIDs:
    #   *S-1-1-0            Everyone
    #   *S-1-5-11           Authenticated Users
    #   *S-1-5-32-545       BUILTIN\Users
    #   *S-1-5-32-544       BUILTIN\Administrators
    #
    # 1. Ensure the file is owned by the current user (the audit rejects any
    #    other owner). /setowner requires elevation.
    icacls $f /setowner "${env:USERNAME}"
    # 2. Drop inherited ACEs, then revoke the common foreign grants. /grant:r
    #    only replaces the named principal, so revoke first.
    icacls $f /inheritance:r
    icacls $f /remove:g "*S-1-1-0" "*S-1-5-11" "*S-1-5-32-545"
    # Re-run `icacls $f` here; if any principal other than your user or
    # Administrators still appears, run: icacls $f /remove:g "<that principal>"
    # 3. Grant the current user and Administrators full control.
    icacls $f /grant:r "${env:USERNAME}:(F)"
    icacls $f /grant:r "*S-1-5-32-544:(F)"   # BUILTIN\Administrators (locale-independent)
    ```
    If the file is brand new, the `/remove:g` step is a harmless no-op.
  - Verify: `icacls "$f"` — only your user and `*S-1-5-32-544` (Administrators) should appear.

**SSL Certificate Verification (VERIFY_SSL):**
- Default is `false` to support self-signed certificates on internal NAS devices
- **If your NAS has a valid SSL certificate (e.g., from Let's Encrypt or a corporate CA), set `VERIFY_SSL=true`**
- Setting `VERIFY_SSL=false` disables certificate verification and makes your connection vulnerable to man-in-the-middle (MITM) attacks
- Never disable SSL verification on untrusted networks

**Auto-Login (AUTO_LOGIN):**
- Default is `true` for convenience with settings.json
- Credentials are stored securely in `~/.config/synology-mcp/settings.json` with 0600 permissions
- If you prefer manual login, set `AUTO_LOGIN=false` and use the `synology_login` tool

#### 2FA / OTP Accounts (optional)

The MCP server supports DSM accounts with 2FA enabled. There are two ways to use it:

1. **One-shot OTP via `synology_login` tool** (interactive):
   ```json
   { "base_url": "https://nas.lan:5001", "username": "alice", "password": "…", "otp_code": "123456" }
   ```
   DSM will return a `did` (device token) in the response — copy that value into `settings.json` (below) to skip OTP on future process restarts.

2. **Persistent trusted-device token** (recommended for `AUTO_LOGIN=true`):

   Add `otp_code` (one-shot, **first login only**) and/or `device_id` (long-lived, ongoing) fields per-NAS in `settings.json`:

   ```json
   {
     "synology": {
       "nas1": {
         "host": "192.168.1.100", "port": 5001,
         "username": "alice", "password": "…",
         "otp_code": "123456",
         "note": "primary — 2FA enabled"
       }
     }
   }
   ```

   **Workflow:**
   1. Set `otp_code` to a fresh 6-digit code from your authenticator and start the server.
   2. On the first successful login, the server logs a warning line like:
      `nas1: 2FA bootstrap — copy this device_id into settings.json to skip OTP on future starts: <did>`
      Copy the `<did>` value.
   3. Paste it into `device_id` and delete `otp_code`.
   4. From now on, DSM treats this process as a trusted device — restarts, relogins after DSM error 119, and container-manager sessions all skip OTP.

   When `device_id` is present, it takes precedence over `otp_code` (trusted-device path). Legacy `.env` users can set the one-shot `SYNOLOGY_OTP_CODE` env var; for persistent `device_id`, migrate to `settings.json` (long opaque token doesn't fit an env var cleanly).

## 📖 Usage Examples

### 📁 File Operations

File Station paths are share-relative — `/photo`, `/documents/notes.txt` — not
filesystem paths like `/volume1/photo`. (Note: `delete` additionally refuses
paths under `/homes`, DSM's home-folder share.)

#### ✅ Creating Files and Directories
![File Creation](assets/add.png)

```json
// List directory
{
  "path": "/homes"
}

// Search for PDFs
{
  "path": "/documents",
  "pattern": ".pdf"
}

// Create new file
{
  "path": "/documents/notes.txt",
  "content": "My important notes\nLine 2 of notes",
  "overwrite": false
}
```

#### 🗑️ Deleting Files and Directories
![File Deletion](assets/delete.png)

```json
// Delete file or directory (auto-detects type)
{
  "path": "/temp/old-file.txt"
}

// Move file
{
  "source_path": "/temp/file.txt",
  "destination_path": "/archive/file.txt"
}
```

### ⬇️ Download Management

#### 🛠️ Creating a Download Task
![Download Sample](assets/download_sample.png)

```json
// Create download task
{
  "uri": "https://example.com/file.zip",
  "destination": "/downloads"
}

// Pause tasks
{
  "task_ids": ["dbid_123", "dbid_456"]
}
```

#### 🦦 Download Results
![Download Result](assets/download_result.png)

## ✨ Features

- ✅ **Unified Entry Point** - Single `main.py` supports both stdio and WebSocket clients
- ✅ **Environment Controlled** - Switch modes via `ENABLE_XIAOZHI` environment variable
- ✅ **Multi-Client Support** - Simultaneous Claude/Cursor + Xiaozhi access
- ✅ **Secure Authentication** - RSA encrypted password transmission
- ✅ **Session Management** - Persistent sessions across multiple NAS devices  
- ✅ **Complete File Operations** - Create, delete, list, search, rename, move files with detailed metadata
- ✅ **Directory Management** - Recursive directory operations with safety checks
- ✅ **Download Station** - Complete torrent and download management
- ✅ **Docker Support** - Easy containerized deployment
- ✅ **Backward Compatible** - Existing configurations work unchanged
- ✅ **Error Handling** - Comprehensive error reporting and recovery

## 🏗️ Architecture

### File Structure
```
mcp-server-synology/
├── main.py                    # 🎯 Unified entry point
├── src/
│   ├── mcp_server.py         # Standard MCP server
│   ├── multiclient_bridge.py # Multi-client bridge
│   ├── auth/                 # Authentication modules
│   ├── filestation/          # File operations
│   └── downloadstation/      # Download management
├── docker-compose.yml        # Single service, environment-controlled
├── Dockerfile
├── pyproject.toml            # Dependencies (single source of truth)
└── .env                      # Configuration
```

### Mode Selection
- **`ENABLE_XIAOZHI=false`** → `main.py` → `mcp_server.py` (stdio only)
- **`ENABLE_XIAOZHI=true`** → `main.py` → `multiclient_bridge.py` → `mcp_server.py` (both clients)

**Perfect for any workflow - from simple Claude/Cursor usage to advanced multi-client setups!** 🚀
