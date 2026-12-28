# Changelog

## [Unreleased]

### Added
- **Web portal** — manage NAS units and API keys in the browser at `/portal` on the HTTP port.
  Registering its one account needs the code from `portal setup-code`. NAS changes apply without a
  restart, and accounts from `.env` or `settings.json` can be imported into encrypted storage. An
  activity page shows the latest audit entries. The
  HTTP server now starts without any NAS, and keeps running when a NAS refuses the login.
  `portal reset` helps after a lost password; `MCP_PORTAL=false` turns the portal off.
  **When upgrading:** a reverse proxy that forwards every path now also reaches the portal. Forward
  only the MCP path, or turn the portal off, if it should stay private.
- **API keys for the HTTP transport** — until now anything that could reach the HTTP port could
  call every tool. `keys add NAME` creates one key per client, optionally limited to a tool
  profile and to named NAS units; only a hash is stored, and a revoke applies at once. The audit
  trail names the client. Existing deployments keep working without keys and get a startup
  warning; `keys require on` (or `MCP_REQUIRE_API_KEY=true`) refuses requests without one. Stdio
  is unaffected.
- **Encrypted NAS accounts** — `nas add NAME` checks a login, including 2FA, and stores the
  password and device token with AES-256-GCM. `settings.json` and `.env` keep working.
- `MCP_DATA_DIR` for both, a named volume in the compose files.
- **Writes in a named home folder** — `/homes/alice` in `MCP_FILESTATION_WRITE_PATHS` or a NAS
  entry's `filestation_write_paths` allows writes below that folder, for a non-administrator account
  that only has access to it (#178). `/homes` alone still opens nothing, and `delete` under `/homes`
  stays refused.
- **`upload_file`** — stream a file of any size from a directory on the server to the NAS.
  `create_file` takes its content from the model and stops at 8 MiB. The tool is listed only
  when `MCP_UPLOAD_DIR` is set, so other deployments see no change in `tools/list`. It has no
  overwrite option: an existing destination is an error. Symlinks in the source path are refused,
  the byte count is verified on the NAS, and the source is left in place.

### Fixed
- **`synology_create_share` made every share without data checksum** — the handler never passed
  `enable_share_cow`, and `create_share` defaulted it to `false`, so on a Btrfs volume every share
  the tool created was No_COW (`lsattr` shows `C`): no data checksum, no compression, and DSM does
  not allow changing it after creation. The tool now takes `enable_share_cow` (default `true`, data
  checksum on) and `enable_share_compress` (default `false`); `false` remains available for
  database shares that should be No_COW. Compression without copy-on-write, and a value for either
  flag that is not a boolean, is refused with `invalid_argument` before the create request is sent
  (the server may still sign in to the NAS first), since both are fixed at creation. **Behaviour change:** a caller that relied on
  the old No_COW result must now pass `enable_share_cow: false`.
- File Station request errors no longer contain the DSM session id.
- A tool call cancelled by the client now leaves a `cancelled` audit record.
- **Audit log no longer breaks every tool call on Windows with Python 3.11/3.12** — `os.fchmod`
  only exists on Windows from Python 3.13, so the 0600 hardening of the audit file raised
  `AttributeError` and failed each call. It is now applied only where `os.fchmod` exists; POSIX
  behaviour is unchanged.
- **`no_destructive` can no longer grant access** — `synology_create_user`,
  `synology_add_user_to_group` and `synology_autoblock_allow_add` counted as additive, so with an
  administrator account a client held to that profile could make itself an administrator.
  `synology_target_map_lun` could open an existing LUN to the network, and
  `synology_reverse_proxy_create` publish a service that only listened on the NAS. All five are now
  destructive, like `synology_set_user_permissions`: withheld by the profile, and confirmed first
  under `full`.
- **File Station and Download Station recover from every expired session** — File Station logged in
  again only on DSM error 119, not on 106 and 107, and Download Station never did, so its tools
  failed until another tool renewed the session.

### Changed
- **With several NAS units, a call that can change something must name its NAS** — without
  `nas_name` it used to go to the oldest session, so an upload could land on another NAS when the
  first was down. A read without `nas_name` uses the first configured NAS, logs in to it again if
  needed, and fails rather than moving on; with `AUTO_LOGIN=false` it still uses the oldest
  session. Setups with one NAS are unchanged.
- **The usage skill is replaced by an Agent usage section in the README** — `skills/synology-nas/`
  is removed. Its tool-selection, targeting/auth, path, destructive-confirmation and Container
  Manager rules now live in the README's "Agent usage" section, and the most important ones are in
  tool descriptions themselves. The separate skill duplicated the MCP's own docs and could
  not rotate independently of the tools it described — it had to carry workarounds for stale
  tool text, the `synology_list_nas` description still pointed at `secrets.json`, and its
  tool count was hard-coded.
- **Tool descriptions state the safe workflow** — `synology_health_summary` prefers the aggregate
  call over fan-out, `delete` states the confirmation/trash contract, and
  `synology_container_registry_download` documents the GHCR flow. `synology_list_nas` now names the
  real settings path (`~/.config/synology-mcp/settings.json`) instead of `secrets.json`.

## [1.10.0] - 2026-12-07

### Added
- **`MCP_DISABLED_TOOL_DOMAINS`** — withhold whole tool domains from the catalog,
  comma-separated `tools/<domain>.py` module names (`MCP_DISABLED_TOOL_DOMAINS=container,nfs`).
  For a deployment that manages part of the NAS another way and does not want the MCP client
  able to reach it at all. Withheld means absent from `tools/list` and uncallable, same as a
  profile; the two filters compose. An unknown domain name aborts startup rather than silently
  filtering nothing. `MCP_TOOL_PROFILE` alone cannot do this: `read_only` withholds 18 of the 34
  container tools but leaves the 16 read-only ones — including the unbounded inventory — reachable.
  See the new README note on their cost.
- **README: Container Manager inventory is not a cheap read** — `synology_container_health_summary`,
  `synology_container_disk_usage` and the image-prune inventory ask DSM for its whole unbounded
  container list. On a large installation that was observed to make DSM regenerate Container
  Manager profiles for 77 seconds and past the 60-second client timeout, including for containers
  created outside Container Manager. (#157)
- **A whole-inventory listing is no longer repeated after a session error** — the shared client
  reissues a request once when DSM answers 106/107/119 (session timeout, displaced, SID not
  found). `list_containers` and `list_images` now opt an unbounded list (`limit=-1`) out of that
  reissue only: a relogin is still attempted, so on a healthy connection the caller gets the
  failure back with a live session rather than being stranded on an expired one, and the expensive
  work is not done twice. If the relogin itself fails, the SID stays expired and the failure is
  returned unchanged.
  That covers every whole-inventory listing — `synology_container_list`,
  `synology_container_image_list`, `synology_container_health_summary`,
  `synology_container_disk_usage`, the image-prune inventory, and the image lookup behind
  `synology_container_image_delete`.
  Bounded pages and the small lookup lists (`list_projects`, `list_networks`, `list_registries`)
  keep the retry. This is the other half of #157's suggestion to avoid automatic retries of
  expensive inventory calls.
- **Startup log reports both withholding filters** — alongside the count `MCP_TOOL_PROFILE`
  withheld, it now reports how many tools `MCP_DISABLED_TOOL_DOMAINS` removed, so a deployment
  can tell from one line which filter is responsible for a missing tool.

### Fixed
- **Audit `duration_ms` no longer reports a clock reading** — the pre-execution records that go
  through `_record_audit` (`unknown_tool`, `rejected_unknown_argument`, `rejected_by_profile`, the
  `confirmation_*` refusals and `confirmation_requested`) passed `started=0.0`, so it computed
  `(time.perf_counter() - 0.0) * 1000` and wrote the monotonic clock's absolute value as the
  call's duration — around 1.1e9 ms on a host with 12.8 days of uptime. Two further records that are
  not timed calls, `tool_intent` and `delete_placement`, were written directly with
  `duration_ms=0.0` and so read as "took no time". All of them now carry `duration_ms: null`.
  **This changes the audit log's shape for those records:** a consumer that assumed `duration_ms`
  is always a number will now see `null`. The `ok`/`error` records of a completed call are
  unaffected and still report a measured duration. (#158)
- **Tool profiles hold at dispatch, not only at registration** — `_dispatch_tool` now applies
  `MCP_TOOL_PROFILE` a second time, so a listed additive tool that a call's arguments make
  destructive is refused before the confirmation prompt instead of running once approved. No
  shipped tool has that shape today (every tool `risk_for` can escalate is annotated destructive
  and withheld at registration); the guard keeps the profile's promise when one is added.
### Security
- **No compiler or build packages in the Docker image** — `gcc` was installed directly in the
  final `python:3.13-slim` stage, so a compiler and `linux-libc-dev`/`libc6-dev` shipped in every
  published image. `linux-libc-dev` carried all three CRITICAL findings in the Trivy scan of
  1.9.0. Nothing in the project compiles — every package pip resolves, direct and transitive,
  comes from a prebuilt wheel on `linux/amd64` and `linux/arm64` — so the apt block is deleted
  rather than moved to a builder stage. A new `docker-ci.yml` workflow builds both platforms when
  the Dockerfile, `.dockerignore` or anything the Dockerfile copies changes, asserts the amd64
  image has no compiler and no Debian build packages and runs as the promised non-root user, and
  runs the entrypoint far enough to register its tools, then Trivy-scans the built image
  and fails on any CRITICAL finding (HIGH findings are reported in the job summary only). (#156)
- **The Docker base image is pinned and refreshed by Dependabot** — the Dockerfile
  pins `python:3.13.18-slim` by tag and digest, and Dependabot opens a PR for each new
  3.13.x release, which `docker-ci.yml` builds, scans and smoke-tests. Newer Python
  minors are ignored. **The image's base is frozen to the pin until such a PR is merged**,
  instead of following `python:3.13-slim` on each release build. Dependabot is not
  guaranteed to notice a rebuild of the same tag, so a new weekly workflow,
  `base-image-drift.yml`, fails when the pin no longer matches its tags and prints
  the manual update. It only reports; it opens no PR. (#165)
- **Container project create and update no longer return environment values** — `update_project`
  returned DSM's raw project `update` response, which carries docker-inspect output for every
  container, `Config.Env` included as `NAME=value` strings. `create_project` with compose content
  returns that same response, so both tools handed those values to the MCP client. Both results
  now go through the sanitising that `get_container` and `get_project` already apply (#144):
  environment variable names only, and the echoed compose source is dropped as well. Errors
  are returned unchanged. (#153)


## [1.9.0] - 2026-11-21

### Added
- **Published Docker image** — a new `docker-publish.yml` workflow builds the existing `Dockerfile`
  for `linux/amd64` and `linux/arm64` and pushes it to
  `ghcr.io/atom2ueki/mcp-server-synology` on every release tag, so a deployment can
  `docker pull` instead of cloning and building. Stable releases get `X.Y.Z`, `X.Y` and `latest`;
  pre-releases (e.g. `1.9.0rc1`) get only their own version tag and never `latest`. The first
  image appears with the first release tagged after this workflow exists. It needs no secrets,
  only the workflow's `GITHUB_TOKEN`. The image still contains no credentials. A manual run from
  a branch publishes `edge`.
- **`MCP_FILESTATION_WRITE_PATHS`** — optional, comma-separated allow-list for File Station
  writes (`create_directory`, `create_file`, `copy_file`, `move_file`, `rename_file`,
  `delete`), overridable per NAS with `synology.<name>.filestation_write_paths`. Moves
  check the source as well, since removing it is a write; copies check only the
  destination. Out-of-list targets fail with `path_outside_roots` before the write, and
  every write still refuses share/volume/filesystem roots. Empty (default) keeps prior
  behaviour. (#140)
- **`MCP_TOOL_PROFILE`** — `full` (default), `no_destructive` or `read_only` filters the
  tool registry at registration, so a withheld tool is never listed and cannot be called. A
  `ToolSpec` cannot be declared without annotations, so there is no unclassified path a
  profile could hide; session tools stay available in every profile. Same key as
  `server.tool_profile` in settings.json.
- **Container details no longer leak environment values** — `synology_container_get`
  returns `env_keys` (variable names only) for `Config.Env` and `profile.env_variables`;
  credential-shaped keys are dropped at any depth. `get_project` benefits from the same
  sanitizer, which now also recognises `env_variables`. (#139)
- **`password_env` per-NAS setting** names an environment variable to read the NAS password from
  when `settings.json` is loaded, so a launcher can pass it in from a secret manager and the file
  never stores it. Previously a `settings.json` entry needed a plaintext `password`, and the legacy
  `SYNOLOGY_PASSWORD` variable only applied when no NAS was defined, which also meant no persisted
  `device_id`. An entry that sets both `password` and `password_env`, or whose variable is unset or
  empty, is skipped with a warning. (#137)
- **Per-call audit trail** — every tool call appends one JSON line to
  `logs/audit.jsonl` (path configurable): timestamp, run id, tool, risk class,
  target path, arguments with credential-shaped keys masked and long values
  truncated, outcome, duration and error. The trail exists because DSM's Log
  Center needs an admin account the MCP deliberately does not have
  (`SYNO.Core.SyslogClient.Log` → 105), which left operators reconstructing a
  timeline from session transcripts. It is append-only, written `0600`, and
  rotates by size (`MCP_AUDIT_LOG`, `MCP_AUDIT_MAX_BYTES`, `MCP_AUDIT_KEEP`,
  `MCP_AUDIT`), with the same keys under `server.audit` in `settings.json`.
  Failure policy is asymmetric on purpose: **before** a destructive tool runs
  the server persists a flushed intent record and refuses the call with
  `audit_unavailable` if it is not; **after** any call the append is best
  effort, because the action already happened and a lost line must not turn a
  success into an error for the caller.
- **Per-tool risk tier, derived from the tool's own annotations** — `src/tool_policy.py`
  maps the declared MCP hints to the tier the audit trail records and the confirmation
  gate uses (`read` / `additive` / `destructive`), plus dynamic escalation when
  `overwrite=true` or a password argument appears. The declared hints are what a client
  may act on; the server's own gate never relies on the client honouring them. A
  `{name, value}` header record (as in `custom_headers`) masks its value when the name is
  a credential header, so a bearer token never reaches the trail. A DSM update install
  without `confirm=true` is a read-only precheck and stays outside the confirmation gate.
- **`skills/synology-recovery/`** — the snapshot-restore runbook distilled from
  a real incident: inventory, snapshot-vs-live diff, missing-only restore with
  `cp --reflink=always` (2.3 TB back in minutes, no extra space), verification by
  counts and checksums, the stale-mount trap, and the rule that `rm -rf` must
  never touch a mount point.
- **Destructive tools require confirmation, bound to the exact call** — on an
  MCP `2026-07-28` connection the server answers the first call with
  `InputRequiredResult` (an `elicitation/create` form plus an HMAC-signed,
  single-use, expiring `requestState`) and executes only on the retry that
  carries the approval. Unsupported clients fail closed; no model-callable
  token issuer is exposed. State uses per-process signatures, fresh nonces,
  short expiry and atomic consumption. Overwrite-capable file tools also go
  through this gate when `overwrite=true`. `MCP_CONFIRM=mrtr|off`.
- **Capability-detected soft delete** — `delete` first moves the target into
  `<share>/#trash/<date>/` (a same-share move: instant, no extra space) and
  falls back to a normal delete when the share cannot host the folder. Nothing
  is assumed: `MCP_TRASH=auto` probes, `always` refuses when the trash is
  unavailable, `never` deletes directly, and `MCP_TRASH_DIR` accepts an
  absolute `{share}` template for accounts that cannot write the share root.
  The audit trail records the placement (`event: "delete_placement"`,
  `outcome: soft|hard`, `trash_path`). This is independent of DSM's Recycle
  Bin and does not require it to be enabled. Ambiguous paths and share-root
  deletes are refused. Move failures never fall through to a hard delete.
  Trash collisions preserve the source name in a unique subdirectory.

- **Login Portal reverse proxy tools** — `synology_reverse_proxy_list`, `_get`, `_create`, `_update`
  and `_delete`, plus `synology_access_control_profile_list`, wrapping
  `SYNO.Core.AppPortal.ReverseProxy` and `SYNO.Core.AppPortal.AccessControl`. Entries are returned
  with protocol names instead of DSM's integer codes and the WebSocket header pair as a flag;
  DSM's internal `_key` is kept out of tool output but carried through updates, which layer the
  given fields over the stored entry. Descriptions are kept unique because DSM's create returns no
  UUID and the new entry is found again by its description. Delete requires `confirm=true` and
  refuses an unknown UUID instead of reporting success. Writes are serialised per NAS with a
  host-wide file lock and wait up to 120 s: each one makes DSM rewrite and reload nginx, which took
  35–50 s on a DS218+ (DSM 7.4.1-90080), and a timed-out write is reported as `outcome_unknown`
  rather than retried, since DSM may still apply it. A write DSM confirmed whose read-back then fails is
  still reported as a success, flagged `readback_failed`, so it is not retried into a duplicate.
- **DSM/package update status, DSM update download and install, and security posture tools** —
  read-only `synology_update_status` (installed DSM version, available update and its download
  state, packages with pending updates, auto-update policy) and `synology_security_posture`
  (QuickConnect, auto-block and its allow list, Telnet/SSH, HTTPS redirect, firewall, 2FA
  enforcement, account state, administrators (every shape the API has used across DSM versions,
  with an unrecognized one reported as an error rather than an empty list), Security Advisor
  findings), plus confirm-gated
  `synology_dsm_update_download`, `synology_dsm_update_install` (dry-runs DSM's own pre-install
  checks without `confirm=true`, installs only past its blockers, warnings and EULA when they are
  each explicitly accepted, refuses a major-version upgrade), `synology_terminal_set`,
  `synology_autoblock_set`, `synology_autoblock_allow_add`/`_remove` and
  `synology_https_redirect_set`. Every setting write changes only the fields asked for, sends back
  what DSM's own UI sends, reads the setting back, and reports `outcome: unknown` when DSM gives no
  answer so a possibly-applied write is never blindly retried; a write DSM confirmed whose
  read-back then fails is reported as a success flagged `verified: false` with the read-back
  error, never as a plain failure. Enabling auto-block is refused
  while the allow list is empty. Each tool's annotations live on its `ToolSpec` in
  `src/tools/`; `src/tool_policy.py` derives the risk tier from them. (#130)

- **MCP safety annotations on every tool.** Each tool declares `ToolAnnotations` on its
  `ToolSpec`: 54 are read-only, 18 additive (create, start, pause, grant, download;
  `destructiveHint: false`), and 35 destructive (delete, overwrite, rename, stop, replace
  config, remove access, change security settings), plus the conditional login/logout pair
  (also additive). Clients use these hints to decide what to auto-approve and what to
  confirm; without them MCP treats every tool as destructive, so a client could not tell
  `list_directory` from `delete`. A spec cannot exist without annotations, and an omitted
  `destructiveHint` stays destructive, matching the protocol default.
- **Tool output is fenced as untrusted data.** Every successful result is wrapped in an
  `<untrusted-data id="...">` block with a one-line preamble telling the model the content came
  from the NAS and is data, not instructions. File names, file contents, container logs and
  download names can be written by anyone with access to the NAS, so they are a prompt-injection
  path into an agent holding admin rights. The id is random per call, so text containing a closing
  tag cannot end the fence early. Error results are not wrapped. The Xiaozhi bridge, which answers
  `tools/call` itself, applies the same fence, and its `tools/list` and `tools/call` responses now
  use the MCP wire names (`inputSchema`, `readOnlyHint`) instead of Python field names
  (`input_schema`, `read_only_hint`).

### Fixed
- **Group membership changes now apply** — `synology_add_user_to_group` and
  `synology_remove_user_from_group` sent `join_groups`/`leave_groups`, which DSM
  accepts with a task_id but never applies; the #90 read-back then reported
  "queued, not applied". They now send `join_group` and `leave_group` (singular),
  both on every call with the unused side as `[]`, matching DSM's own dialog and
  the community `synology-api` client, whose wire keys are singular despite its
  plural Python arguments. Reported on DSM 7.3.2 and 7.4.1: the plural form
  returns a task_id but leaves membership unchanged. (#147)
- **`delete` refuses a share root.** File Station paths are share-relative and directories are
  deleted recursively, but the guard listed filesystem paths (`/volume1`, `/etc`, ...) that, apart
  from `/homes`, cannot occur in a share-relative File Station path, so `delete("/photos")` would
  remove the whole shared folder. The item's type is now read first and a one-segment directory is
  refused before any delete task is started; a one-segment path whose type cannot be read is
  refused too. A file inside a share (`delete("/photos/readme.txt")`) is still an ordinary delete,
  as is a one-segment path positively read as a file (`delete("/readme.txt")` -- theoretical on
  DSM, whose root holds only shares), and a path the NAS does not
  have is reported as not-found rather than as share-root ambiguity. The path is normalized first,
  so `//photos`, `/./photos` and `/photos/2024/..` are caught too, and DSM receives the same
  normalized path the guard checked.
- **A DSM failure now sets `isError` for health, NFS, Container Manager and user-management
  tools.** DSM reports most failures as HTTP 200 with `success: false`, and these handlers returned
  that body as ordinary content, so a refused `synology_delete_user` or a failed
  `synology_set_user_permissions` reached the client flagged as a success. They now go through
  `_emit`, as the iSCSI and reverse-proxy handlers already did; the JSON body is preserved on the
  stdio and HTTP transports. Two exceptions: `synology_health_summary` composes its own
  `success: true` summary and omits failed sub-reads (pre-existing), and the Xiaozhi bridge now
  replaces these four modules' failed-call bodies with its generic `Error executing ...` text —
  the bridge's catch-all is pre-existing, but the loss of the JSON body on that transport is new
  for these tools here (the bridge's `ToolFailureError` handling on #130's branch restores it).
- `synology_container_image_pull`, `synology_container_registry_download` and
  `synology_container_registry_tags` declare `repository` as required. The handlers already read it
  unconditionally, so a call without it failed with a bare `KeyError: 'repository'`.

### Changed
- **One declaration per tool** — `src/tools/` now holds a `ToolSpec` per tool with
  its description, JSON schema, handler and MCP safety annotations. The
  `tool_safety` name tables, `annotations_for()` and `unclassified()` are gone;
  a tool cannot be declared without a classification, and an unknown handler
  fails at registration. `tools/list` returns the same 107 tools with the same
  descriptions, schemas and annotations (verified against the old registry);
  only `synology_health_summary` moves position, to sit with the health tools.
- File Station handlers share `_base_url_for`/`_filestation_for`; write
  handlers still admit the target before resolving a session, so a refused
  path is reported first.
- **`delete` no longer executes on the first call by default.** It returns
  a standard confirmation form, or `confirmation_required` for unsupported clients. Set `MCP_CONFIRM=off` to restore
  the old single-call behaviour; the audit trail still records every call.

## [1.8.0] - 2026-09-29

### Added
- **CI on every pull request and push to `main`** — `ruff check src/ tests/` on a pinned ruff, and
  `pytest` across Python 3.11, 3.12 and 3.13 with `fail-fast: false`. Until this existed the only
  workflows were a PyPI publish that fires on a release tag and a label sync, so the first time
  anything was checked was when a release was built: twelve ruff findings and four failing tests had
  accumulated on `main`. Live-NAS tests are excluded twice over — no credentials reach the runner,
  so the `env_check` fixture skips them, and a `-m "not real_nas and not destructive"` filter holds
  even if secrets are wired in later. Both jobs carry `timeout-minutes`, and the workflow supports
  `workflow_dispatch`. (#122, #124)
- **`synology_login` surfaces DSM's trusted-device token under both field names.** DSM names it
  `device_id` at `SYNO.API.Auth` v7 and `did` at v6 and v3; the bootstrap prefers v6 but falls
  through to v7, so both are read. Worth flagging separately: `login_with_session`, `_login_nas`
  and `config.save_device_id` still read only `did`, so on a v7-served login the token is neither
  cached nor persisted. That looks like the root cause of the v6-preference workaround, and is not
  addressed here. (#117)
- `tests/test_bridge_log_redaction.py` re-checks the redaction key list against the live tool
  schemas, so a new credential field fails the suite rather than logging silently — for names the
  guard's pattern recognises as credential-shaped; one it does not anticipate still needs the set
  updated by hand, as the comment now says. (#118, #124)

### Fixed
- **The first disconnect permanently killed the Xiaozhi client.** The reconnect loop's cleanup read
  `websocket.closed`, an attribute of the legacy `WebSocketClientProtocol` that the asyncio
  `ClientConnection` returned by `websockets.connect` has not had since v14 — and this project
  pins `websockets>=17.0.1`. Because the read sat in a `finally`, the `AttributeError` propagated
  out of the `while` loop and out of `_xiaozhi_client` entirely, so the backoff below it was
  unreachable once a connection had been established. `close()` is idempotent, so the guard bought
  nothing and is gone. (#119)
- **A disabled DSM account was indistinguishable from a version mismatch.** `login_with_session`
  returns the DSM error body for codes that describe *this account* rather than the API version —
  but 401 was missing from that list, so a disabled account was retried across all four API
  versions, putting the password on the wire four times, and then reported as `unknown`. It now
  short-circuits like the others. (#123)
- **Actionable login failures were being discarded.** The failure branch replaced the response dump
  with a code plus DSM's table, on the stated basis that the body is "a DSM error code and nothing
  else". That stopped being true: `SynologyAuth` raises its own string codes, and
  `unexpected_redirect` carries the fix — the URL to configure instead. Such messages are now
  passed through, and the table is no longer shown for codes that are not in it. (#117, #124)
- **`unknown` no longer sends the operator the wrong way.** It is what `SynologyAuth` returns once
  every API version has been tried without yielding a code it recognises, which covers both "nothing
  answered" and "DSM answered with a code outside the set". The message now names both rather than
  asserting silence, which pointed a NAS that had answered every request at a network fault.
  (#124)
- **Four eviction tests failed on `main`.** The fixture seeded a session key with a trailing slash
  that no code path can produce — `_login_nas`, `_handle_login` and `_resync_session_after_relogin`
  all store normalized keys, and `_get_base_url` normalizes the lookup. The tests were asserting
  against a server state that does not exist; the behaviour they describe works. The trailing slash
  is now exercised where it can legitimately appear, as caller input. (#120)
- **The twelve outstanding ruff findings are cleared**, with per-line waivers and the reason at each
  site where the rule is genuinely wrong for the code. (#121)

### Changed
- **A deployment that relied on being redirected to reach DSM now fails, by design.** If you use
  the "automatically redirect HTTP to HTTPS" DSM option, or a reverse proxy in front of it, point
  the configured URL at the final `https://` endpoint instead. Following the redirect would replay
  the request body — password, OTP, device token, or SID — to whatever host it named. The failure
  message names the cause and the fix. `auth.cgi` answers 200 on both `:5000` and `:5001` and issues
  no redirect on DSM 7.3.2-86009 Update 4, so the default setup is unaffected. (#123)
- **`ToolFailure` is renamed `ToolFailureError`** (ruff `N818`). It is internal and not re-exported,
  but `mcp_server` is a top-level module of the published distribution, so an importer using the old
  name needs to update. Nothing in the repository referenced it outside its own tests. (#121)
- **`docker-compose.yml` reads `.env` at run time.** `env_file` is `required: false`, so a
  `settings.json`-only setup — which never creates a `.env` — still starts; a bare `env_file` entry
  aborts compose when the file is absent. The entries are injected as container environment
  variables; the file itself is not mounted and is not visible inside the container. (#116, #124)
- **Login failure output is reworded** to name the reason rather than dump the response body. The
  two duplicated "Common codes" strings, which had already drifted apart, are now one constant.
  (#117, #124)
- **The bridge only redacts frames when DEBUG is enabled.** The redaction was the argument to a
  `logger.debug()` call, which Python evaluates whether or not the record is emitted, so every
  bridged frame paid a full recursive copy and re-serialisation at the default level — 3.74 ms on a
  356 KB frame, against 0.68 ms now. (#118, #124)
- **Dependabot action bumps:** `actions/checkout` 4 → 7, `actions/setup-python` 5 → 7,
  `actions/upload-artifact` 4 → 7, `actions/download-artifact` 4 → 8.

### Security
- **The account password no longer travels in the `auth.cgi` query string.**
  `SynologyAuth.login()` and `.logout()` called that endpoint with
  `requests.get(..., params=payload)`, which puts `passwd`, `otp_code` and
  `_sid` in the URL — and DSM's own nginx access log, plus every proxy in between, writes the full
  request line. They now POST the same parameters as a form body, which is what the DSM web UI
  sends. Both calls also gained the `timeout=15` every other request in the codebase already had:
  a NAS that accepted the connection and then stalled hung the startup auto-login loop, and hung
  `relogin()` while it held `_relogin_lock`, wedging session recovery for every caller behind it.
  (Session IDs on the service API calls are a separate matter — see below.)
- **Redirects are refused on those same calls (CWE-200).** `requests` follows redirects by default
  and replays method and body verbatim on a 307/308, so moving to POST would have handed the
  password, OTP and device token to whatever `Location` named — and `verify_ssl` defaults to
  `False`, which puts forging one within reach of anyone on the link. `raise_for_status()` does not
  help (it raises for 4xx/5xx and lets 3xx through), so the check is explicit and a 3xx is treated
  as a failure rather than a retry — retrying would only put three more copies of the password on
  the wire. See **Changed** for the deployment consequence.
- **`synology_login` no longer echoes session credentials into the tool result.** The handler
  returned `Session ID: {sid}` followed by the raw DSM response, which carries `synotoken` and the
  long-lived trusted-device token. A tool result is written into the MCP client's conversation
  transcript, which outlives the session by a long way and travels wherever that transcript goes.
  The SID is now truncated the way `synology_logout` already truncated it, and the response is not
  echoed. Verified on DSM 7.3.2-86009 Update 4 that an ordinary login — 2FA switched off — still
  returns an 86-character device token, so this was not a 2FA-only exposure. The token is still
  printed for the one call that cannot work without it, the first-time 2FA bootstrap, which the
  tool's own description promises; it is not printed on any other login.
- **The DEBUG frame log is redacted.** At `LOG_LEVEL=DEBUG` the bridge logged raw JSON-RPC frames,
  so a `tools/call` for `synology_login`, `synology_create_user`, `ds_create_task` or
  `synology_target_create` wrote a live password to `./logs` — a mounted volume, reached through a
  documented setting. Credential-bearing keys are now masked rather than dropped, so the log keeps
  the shape that makes it worth having. The redaction is key-based and its own docstring says so:
  a `tools/call` **result** is a single free-text JSON string and is still logged verbatim.
- **The container image no longer contains `.env`.** The Dockerfile ended with `COPY .env* ./`, and
  `.dockerignore` did not exclude it, so on any machine where the README was followed and
  `SYNOLOGY_PASSWORD` put in `.env`, that password was copied into an image layer — readable with
  `docker history`, and not removed by deleting the file in a later layer. It is now supplied at
  run time instead, and `.dockerignore` excludes it so a future `COPY . .` cannot reintroduce it.
- **Session IDs are scrubbed from error messages.** Most DSM calls — everything routed through the
  shared API client on its GET path, plus the Download Station and File Station GETs — pass
  `_sid=<live session id>` as a query parameter, and `requests`/`urllib3` embed the full request URL
  in the exception text they raise (`Max retries exceeded with url: …&_sid=…`). The error handlers
  stringified that into `error.message`, which the tool handlers `json.dumps` straight into a
  result — so an unreachable NAS, the most ordinary failure there is, wrote a live session
  credential into the transcript. (The `auth.cgi` calls no longer carry `_sid` in the URL at all:
  the entry above moved them to a form body.) Both the API client and `auth.synology_auth`, which
  builds its own messages, now scrub credential values on the way past, keeping the host, port and
  cause that make the error worth reading.
- **The iSCSI CHAP secret is no longer logged.** `chap_password` was absent from the redaction key
  list, so `synology_target_create` wrote an iSCSI CHAP secret to `./logs` in the clear at DEBUG.
  (#118, #124)

## [1.7.1] - 2026-09-22

### Fixed
- **The Windows ACL audit rejected the very lockdown the README documents.** Trustee SIDs were stringified with `str()`, but pywin32's `PySID.__str__` returns a `PySID:`-prefixed repr (e.g. `PySID:S-1-5-32-544`), so the well-known allowlist literals for `NT AUTHORITY\SYSTEM` and `BUILTIN\Administrators` never matched — only the current user's own ACE passed, and a DACL created with the README's own `icacls` script failed the fail-closed check at startup, steering users toward `SYNOLOGY_MCP_ALLOW_UNVERIFIED_WINDOWS_ACL=true`. Both sides of the comparison now go through `win32security.ConvertSidToStringSid`, which yields the canonical locale-independent `S-1-…` form (#97). The test fakes now model `PySID`'s prefixed `str()` and value equality, so this class of bug fails the suite instead of shipping.

## [1.7.0] - 2026-09-22

### Added
- **Published to PyPI as [`mcp-server-synology`](https://pypi.org/project/mcp-server-synology/).** The
  distribution was renamed from `synology-mcp` (already taken on PyPI by an unrelated project);
  the `synology-mcp` console script keeps its name, and `mcp-server-synology` is installed as an
  equivalent alias so `uvx mcp-server-synology` works in MCP client configs with no local clone.
  Pushing a semver tag (`1.7.0` or `v1.7.0`) now builds and publishes the package via GitHub
  Actions, using PyPI trusted publishing (no upload token in repo secrets).
- `copy_file` performs a server-side File Station copy of one regular file and reports success only after verifying the target path and byte count. It avoids routing binary data through the model, but is deliberately documented as unsuitable for transactionally consistent backups of live SQLite databases.
- `get_file_content` supports lossless structured base64 reads with raw size, MIME type and SHA-256, while text mode now decodes UTF-8 strictly. `create_file` accepts strictly validated base64 uploads. Both directions enforce explicit size limits.
- **iSCSI provisioning (SAN Manager).** The iSCSI surface was read-only -
  `synology_lun_list` and `synology_lun_get` and nothing else - so a LUN could
  not be created through this server at all. Adds `synology_lun_create`,
  `synology_lun_delete`, `synology_target_list`, `synology_target_get`,
  `synology_target_create`, `synology_target_delete`, `synology_target_map_lun`
  and `synology_target_unmap_lun` over `SYNO.Core.ISCSI.LUN` and
  `SYNO.Core.ISCSI.Target`, in a new `src/iscsi/` module.
  Deleting a LUN or a target, and unmapping a LUN, each require `confirm: true`.
- **DSM error codes are described, and the failing call is named.** DSM answers a
  failure with a bare number, so 105 (no permission), 106 (session expired) and
  119 (dead SID) are indistinguishable and none of them says which API produced
  it. Every failed response now carries `api`, `method` and `version`, plus a
  `message` from DSM's published common-error table where the code is known. An
  unmapped code gets the call recorded and no invented description.

### Fixed
- File downloads no longer pass through `requests.Response.text`, which silently replaced or dropped bytes in databases, images and archives.
- File Station create-folder and copy/move calls now send DSM's required JSON-array fields. Copy/move completion is verified from File Station rather than trusting DSM's unreliable `found_file_num` counter.
- Synchronous File Station I/O runs in worker threads so long searches, transfers and task polling do not block the MCP event loop.
- **Session recovery covered only one of DSM's three session-expiry codes.**
  `SynologyAPIClient` re-authenticated and retried on 119 only, so **106**
  ("session timeout") and **107** ("session interrupted by duplicated login")
  were returned to the caller raw, with no recovery attempted. 107 is not
  exotic for a server that holds one long-lived `session=webui` session: any
  other login as the same account displaces it.
- **Session recovery could name the wrong SID under concurrency.** The stale SID
  was read off the client *after* the failed request, so with two calls in
  flight one could report the other's freshly-refreshed SID as the dead one -
  defeating the auth layer's de-duplication and opening a second session. The
  SID a request actually used is now captured before it is sent.
- **A slow LUN write timed out client-side while succeeding on the NAS.** The
  15-second timeout was applied to every call. A `LUN/create` that exceeded it
  returned a network error to the caller and created the LUN anyway, leaving a
  LUN whose uuid nobody held. LUN create and delete now use a longer timeout,
  and the per-call timeout is configurable.

## [1.6.0] - 2026-08-20

### Added
- **DSM 2FA/OTP support with trusted-device reuse.** `SYNO.API.Auth` login accepts an `otp_code`, so accounts with 2FA enabled can be used without the prior "create a non-2FA account" security downgrade. First-time login returns a device token (`did`); later logins pass `device_id` and skip OTP entirely, and the token is persisted so it survives a restart. The DSM error-119 recovery path reuses the cached `did`, keeping silent session recovery working on 2FA accounts. First-time bootstrap prefers API v6. (#56, #75, #77, closes #54)
- **Native Streamable HTTP transport.** Setting `MCP_HTTP=true` serves MCP 2.0 Streamable HTTP from in-process uvicorn — configurable via `MCP_HTTP_HOST`/`MCP_HTTP_PORT`/`MCP_HTTP_PATH` (default `/mcp`) or a `server.http` block in `settings.json` — replacing the `mcp-proxy` sidecar. DNS-rebinding protection is on by default, with `MCP_HTTP_ALLOWED_HOSTS`/`MCP_HTTP_ALLOWED_ORIGINS` for deployments behind a reverse proxy. (#81)
- **iSCSI LUN tools** — `synology_lun_list` (name, UUID, size, used space, status, mapped targets, backing volume) and `synology_lun_get`, which resolves a single LUN client-side from the list response rather than making a second round trip. Both follow the existing read-only `synology_volume_status`/`synology_storage_pool` pattern. (#84, closes #64)
- **Container health and disk-usage summaries**, plus `synology_container_image_prune` and a read-only `synology_container_image_prune_preview`. Pruning goes through Container Manager APIs only and stays image-only — containers, networks and build cache are preserved — fails closed on incomplete or malformed inventories, and reports dangling images DSM cannot safely delete rather than pretending they were removed. (#87)
- Per-NAS `url` key in `settings.json`: when present it is used verbatim (trailing slash stripped) and wins over `host`/`port`, so a NAS published through a reverse proxy on the default 443 — whose URL carries no port — can finally be addressed. Non-string values are rejected with a warning and skip only that entry. (#76)
- Per-NAS `verify_ssl`, applied to every client rather than only some. (#78)
- On-demand login for `nas_name`. `nas_name_map` was populated only by startup auto-login, so with `AUTO_LOGIN=false` every `nas_name` call failed and the only way in was `synology_login` — which takes the password as a tool argument, writing it into the MCP client's transcript. Share listings also return timestamps. (#67)
- Windows ACL enforcement on `settings.json` before load: a full audit via pywin32 checking that the owner SID matches the current user and that the DACL carries no wider grant. The Windows branch now dispatches on `os.name == "nt"` before the POSIX `hasattr(os, "getuid")` guard that had made it dead code. **This is fail-closed** — if pywin32 is not installed the server refuses to load the credentials rather than loading them unverified; set `SYNOLOGY_MCP_ALLOW_UNVERIFIED_WINDOWS_ACL=true` to accept the risk and load anyway. Runtime errors from `win32security` also fail closed. (#83)

### Fixed
- `list_directory` and `get_file_info` reported **every file as 0 bytes**. DSM returns the byte count inside the entry's `additional` block (which is where we ask for the `size` field), but both handlers only read a top-level `size` key that DSM never populates. Sizes are now read from `additional.size`, falling back to the top-level key for API versions that inline it. (#59)
- `search_files` always failed with `Synology API error: 103` ("no such method"). It polled `SYNO.FileStation.Search`'s `status` method, which does not exist on DSM 7.3.2 — the `list` method reports completion via its own `finished` flag. Polling now goes through `list`, and cleanup calls `clean` as well as `stop` to release the task slot. (#59)
- `search_files` now retries when DSM discards a freshly started search task. Measured live on DSM 7.3.2, roughly 60% of tasks vanish immediately after `start` returns their id, answering `{"finished": true}` with no `total`/`files` — indistinguishable from an unknown taskid. The retry loop makes results deterministic; without it, a single search silently returned 0 matches most of the time. (#59)
- `search_files` pages through results instead of returning only the first page, and its matches now carry real byte sizes. (#59)
- `get_file_info` reported a **nonexistent path as an existing file**. DSM doesn't fail the request for a missing path — it answers `success: true` with a per-entry error (`{"code": 408, "path": ...}` and no `name`), and the handler passed that straight through as `{"name": null, "size": 0}`. Every existence check built on this tool therefore answered "yes". It now raises for that response. (#61)
- `move_file` could not do what it documented. It hands the destination to `SYNO.FileStation.CopyMove` as `dest_folder_path`, which only accepts an existing folder, so the documented "full path with new name" form failed with `1002`/`408`. It now renames around the move to support that form — and picks the safe order, renaming first unless the new name is already taken in the source directory, in which case it moves first and renames after. (#61)
- `synology_disk_smart` never returned SMART attributes. `disk_smart_info()` queried `SYNO.Core.Storage.Disk/get_smart_info`, which does not exist on DSM 6 or 7, and its DSM 6 fallback called `SYNO.Storage.CGI.Smart/get` **without forwarding `extra_params`** — asking DSM for SMART data without naming a disk. On DSM 7.3.2 the tool returned error 103; on DSM 7.1.1 it returned `success: true` with an empty `hddinfo`, so a monitoring caller saw "no problems" from a query that never looked at a drive. The attribute table now comes from `SYNO.Storage.CGI.Smart/get_smart_info` keyed by the disk's **device path** (`device=/dev/sata1`); a bare name is rejected by DSM with error 117, so `disk_id` accepts either the id (`sata1`, `sda`, `nvme0n1`) or a full `/dev` path and is normalized, falling back to a `disk_list()` lookup when the two diverge. Verified against DSM 7.1.1-42962 (DS214play) and DSM 7.3.2-86009 (RS822RP+), returning 19–20 attributes per drive. (#57)
- DSM error-119 auto-recovery now extends to FileStation. #27 added the single-retry re-auth but scoped it to `SynologyAPIClient`; `SynologyFileStation` keeps its own `_sid` and issues requests through its own `_make_request()`, so it never went through the patched client and a 119 surfaced straight to the caller. (#63)
- Group-membership writes are verified rather than assumed, and the member-listing limits are documented. (#90, #88)

### Changed
- Migrated to the **mcp 2.0** constructor-callback API (`on_list_tools`/`on_call_tool`); the decorator-based API this server used (`@server.list_tools()`, `@server.call_tool()`) was removed upstream in mcp 2.0.0. The legacy v1 bridge surface (`handle_call_tool()`, `call_tool_direct()`, `get_tools_list()`), a dead `_websocket_handler()`, and the hardcoded bridge server name/version went with it. (#68, #69)
- Tool dispatch now runs off a registry. A 50-branch `if/elif` chain in `_dispatch_tool` and a parallel 300-line `_get_tool_definitions()` were replaced by a single registry of ~85 tools (83 plus `synology_login`/`synology_logout`, which are registered only when auto-login is unavailable), so a tool's schema and its handler are declared together in one place instead of in two lists kept in sync by hand. (#82)
- `search_files` documents DSM's actual matching rule: `pattern` is a case-insensitive **substring** of the entry name, and wildcards are not special (`*.dcm`, `dcm` and `*dcm*` all return the same entries). The tool description previously advertised glob-style wildcards.
- The README's remote-deployment section documents the transport the server actually runs. It still described an `mcp-proxy` sidecar wrapping `main.py` over stdio and a `/sse` connector URL, but the server has served native Streamable HTTP from uvicorn at `MCP_HTTP_PATH` (default `/mcp`) since `docker-compose.http.yml` moved off the proxy. The security note now says plainly that there is no application-level authentication, and that the `MCP_HTTP_ALLOWED_HOSTS`/`MCP_HTTP_ALLOWED_ORIGINS` DNS-rebinding allowlist is not a substitute for it. (#93)
- Removed `requirements.txt` and `requirements-http.txt`; `pyproject.toml` is now the single source of truth for dependencies. Test dependencies moved to the `test` extra (`pip install ".[test]"`), and the Docker image installs the project with `pip install .`. The dead `INSTALL_HTTP` build arg (a no-op since `mcp>=2.0.0` bundled uvicorn) is gone. `pyproject.toml` also gained full project metadata and a synced CLI entry point. (#92, #74)
- The bundled `synology-nas` Agent Skill documents the correct user and NFS tool parameters. (#89)
- The test suite runs on Windows. (#66)
- Dependency bumps: `mcp` `>=2.0.0`, `websockets` `>=17.0.1`, `setuptools` `>=84.0.0`. (#53, #55, #58, #65, #85)

## [1.5.0] - 2026-06-27

### Added
- **Container Manager support** — ~30 new MCP tools for Synology DSM Container Manager (Docker), spanning containers (list/get/start/stop/restart/delete/logs/resource), compose projects (list/get/create/update/start/stop/restart/build/clean/delete), images (list/get/delete/pull), registries (list/search/tags/download), and networks (list/get/create/delete). They reuse the existing per-NAS session caching and multi-NAS targeting, and destructive operations require explicit names. The `synology-nas` Agent Skill gains a Container Manager domain (`references/containers.md`, GHCR + runtime-DNS gotchas, and an eval). Thanks @denisdasilvarocha. (#44)
- `synology_container_logs` exposes `offset`/`limit` pagination (defaults `0`/`1000`, bounded `offset >= 0` / `limit >= 1`) instead of a hardcoded 1000-line query. (#46, #49)

### Fixed
- `synology_logout` now evicts **all** per-domain service-instance caches (health, container, NFS, user management), not just FileStation/DownloadStation, so no stale instance lingers on a dead session — and the same applies to the graceful expired-session path. That branch now coerces the DSM error code with `str()` before matching, so DSM's **numeric** `105`/`106` (returned via JSON) hit the cleanup path instead of falling through to the failure branch. (#48, closes #47)
- `update_project` JSON-encodes the service-portal name/protocol consistently with `create_project`, so portal-config updates reach DSM correctly; `_project_id` tolerates non-dict project payloads instead of raising on lookup. (#44)

### Changed
- Container Manager API versions are typed as `int` to match `SynologyAPIClient.post()`, and `list_registry_tags` routes its v2 call through a named `registry_tags_version` field instead of a bare literal. (#45, #50, #49, #51)
- Extracted a single `_service_instance_dicts()` helper so session login, relogin, logout, and cleanup all evict the same canonical cache set. (#48)
- Dependency bumps: `mcp` `>=1.28.0`, `mcp-proxy` `>=0.12.0`, `pytest` `>=9.1.1`, and `actions/checkout` to v7. (#39–#43)

## [1.4.2] - 2026-06-12

### Added
- Optional HTTP/SSE transport for remote deployments via `docker-compose.http.yml` (mcp-proxy). The extra dependency is isolated in `requirements-http.txt` and only installed when the image is built with `INSTALL_HTTP=1`/`true`; the default stdio/Xiaozhi image is unchanged. (#25, #36)

### Fixed
- Transparent recovery from DSM error 119 ("SID not found"). When a server-side session expires — typically after ~1h of inactivity on `SYNO.Core.*` APIs — `SynologyAPIClient` now re-authenticates with the cached credentials and retries the call once instead of failing until the process restarts. The relogin is concurrency-safe (serialized per NAS, so simultaneous 119s collapse into a single new session rather than leaking orphaned SIDs) and resyncs `mcp_server`'s cached SID/token and lazily-built service instances, so a later logout targets the live session. A failed auth-module import on the recovery path is now logged instead of silently swallowed. (#27, #37)

### Changed
- Hardened the HTTP/SSE Docker build and isolated the mcp-proxy dependency from the core image. (#36)
- Bumped `mcp` to `>=1.27.2` and `pytest-asyncio` to `>=1.4.0`. (#26, #28)
- CI: gate `@claude` and PR-review workflows to trusted users, support fork PRs via `pull_request_target`, and skip Dependabot/fork runs where appropriate. (#29–#33)

## [1.4.1] - 2026-05-05

### Fixed
- `system_info`: use `SYNO.DSM.Info` version 2 as fallback on DSM 7.x — version 1 is below `minVersion` and returns error 104; `SYNO.DSM.Info/getinfo/v2` returns model, serial, DSM version string, RAM, temperature, and uptime successfully. Thanks @leto1210. (#17)

### Changed
- Hardened Claude Code workflows: skip runs on bot-triggered events, add `id-token: write` for claude-code-action OIDC, refresh Dependabot config with PR limits and labels, and add label-sync + issue-triage workflows. (#18, #19)

## [1.4.0] - 2026-05-01

### Added
- `synology-nas` Anthropic Agent Skill at `skills/synology-nas/` — teaches Claude how to use the MCP tools effectively (multi-NAS targeting, aggregate health checks, path conventions, per-domain workflows for files/downloads/health/NFS/users). Works in Claude Code, Claude Desktop, and claude.ai. (#14, closes #5)
- Claude Code `@claude`-mention reviewer workflow on PRs. (#15)

### Fixed
- CI now checks out the PR head SHA on `issue_comment` triggers so commit-aware reviews work. (#16)

## [1.3.0] - 2026-04-28

### Added
- DSM 7.3.2+ CSRF support: capture `SynoToken` at login (`enable_syno_token=yes`), thread `X-SYNO-TOKEN` through every service module, default session type changed to `webui`. Older DSM (6.x, 7.0–7.2) ignore the flag and continue to work header-less.

### Fixed
- `synology_create_share` on DSM 7.3.2 — `SYNO.Core.Share.create` now sends a JSON-encoded `shareinfo` envelope plus a top-level JSON-encoded `name`. Verified against DSM 7.3.2-86009 Update 3. (#8)
- Silent loss of `additional` field data on DSM 7.3.2 — now sent as JSON arrays in `FileStation.list_directory`, `FileStation.get_file_info`, and `DownloadStation.list_tasks`. Thanks @CynicalTyr. (#7)
- `FileStation.create_file` upload now threads `X-SYNO-TOKEN` on the direct `requests.Session().post(...)` path.

### Tests
- New regression test pinning the `create_share` wire format.
- Repaired 11 stale `test_config` tests broken by an earlier `SECRETS_FILE` → `SETTINGS_FILE` rename.

## [1.2.0] - 2026-02-27

### Added
- Unified `settings.json` configuration replacing `secrets.json` — single file for NAS credentials, Xiaozhi, and server settings. Uses XDG path `~/.config/synology-mcp/settings.json`. Supports multiple NAS devices.
- Centralized logging via Python's `logging` module with configurable levels (DEBUG/INFO/WARNING/ERROR), set in `settings.json`.
- Lint configuration in `pyproject.toml` (Ruff, Black, mypy). Codebase reformatted with Black.

### Security
- File permission enforcement: refuses to load settings with insecure permissions (e.g. 0644).
- README guidance on using dedicated accounts without 2FA.

## [1.1.0] - 2025-06-07

# 🚀 Synology MCP Server v1.1.0 - Xiaozhi WebSocket & Enhanced Docker Support

**Release Date:** June 7, 2025

🌟 **Major feature update bringing WebSocket support and enhanced multi-client capabilities!**

## 🚀 What's New

### 🤖 **Xiaozhi WebSocket Integration**
- **WebSocket-based MCP support** for [Xiaozhi ESP32](https://github.com/78/xiaozhi-esp32)
- **Dual client support** - Run both stdio (Claude/Cursor) and WebSocket (Xiaozhi) simultaneously
- **Environment-based configuration** with `ENABLE_XIAOZHI` toggle
- **Secure token authentication** for Xiaozhi connections
- **Auto-reconnection** and error recovery for WebSocket connections

### 🐳 **Enhanced Docker Support**
- **Multi-protocol Docker containers** supporting both stdio and WebSocket connections
- **Flexible deployment options** - Choose stdio-only or full WebSocket bridge mode
- **Improved environment variable handling** in containerized deployments
- **Better logging and debugging** for Docker-based setups

### 🔧 **Infrastructure Improvements**
- **Multiclient bridge architecture** for handling multiple connection types
- **Requirements validation** with helpful error messages
- **Enhanced startup diagnostics** and configuration display
- **Improved error handling** and graceful shutdown

## 📋 Configuration

### Environment Variables
- `ENABLE_XIAOZHI`: Enable Xiaozhi WebSocket bridge (true/false, default: false)
- `XIAOZHI_TOKEN`: Your Xiaozhi authentication token (required if ENABLE_XIAOZHI=true)
- `XIAOZHI_MCP_ENDPOINT`: Xiaozhi MCP endpoint (optional, defaults to wss://api.xiaozhi.me/mcp/)

### Usage Modes
- **Claude/Cursor Only**: `ENABLE_XIAOZHI=false` (default)
- **Dual Support**: `ENABLE_XIAOZHI=true` (supports both Xiaozhi WebSocket and Claude/Cursor stdio)

---

## [1.0.0] - 2025-05-31

# 🎉 Synology MCP Server v1.0.0 - Initial Release

**Release Date:** May 31, 2025

🚀 **The first stable release of Synology MCP Server is here!**

## 🌟 What's New

This initial release brings full Model Context Protocol (MCP) integration for Synology NAS devices, enabling AI assistants to seamlessly manage your NAS through natural language commands.

## ✨ Key Features

### 🔐 **Secure Authentication & Session Management**
- **Persistent session management** across multiple NAS devices
- **Auto-login functionality** with environment configuration
- **Session cleanup** on server shutdown

### 📁 **Complete File System Operations**
- **📋 List & Browse**: List shares, directories with detailed metadata
- **🔍 Search**: Find files with pattern matching (wildcards supported)
- **📝 Create**: Create files with custom content and directories
- **🗑️ Delete**: Unified delete function (auto-detects files vs directories)
- **✏️ Rename**: Rename files and directories
- **📦 Move**: Move files/directories to new locations
- **ℹ️ Info**: Get detailed file/directory information with timestamps, permissions, ownership

### 📥 **Download Station Integration**
- **📊 Monitor**: View download tasks, statistics, and system info
- **➕ Create**: Add download tasks from URLs and magnet links
- **⏸️ Control**: Pause, resume, and delete download tasks
- **📈 Statistics**: Real-time download/upload statistics

### 🤖 **Multi-Client AI Support**
- **🤖 Claude Desktop** - Full integration with Anthropic's Claude
- **↗️ Cursor** - Seamless coding assistant integration
- **🔄 Continue** - VS Code extension support
- **💻 Codeium** - AI coding assistant compatibility

### 🐳 **Easy Deployment**
- **Docker Compose** setup with one command
- **Environment-based configuration** for security
- **Auto-SSL verification** options
- **Debug logging** for troubleshooting
