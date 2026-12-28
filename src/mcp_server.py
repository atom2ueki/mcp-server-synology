# src/mcp_server.py - MCP Server for Synology NAS operations

import asyncio
import hashlib
import json
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from uuid import uuid4

import urllib3

logger = logging.getLogger(__name__)

import mcp.server.stdio
import mcp.types as types
from mcp.server import Server, ServerRequestContext
from mcp.server.lowlevel import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams

from api_keys import SCOPE_KEY, ApiKeyMiddleware, ApiKeyStore, Client, current_client
from appportal import SynologyReverseProxy
from audit import AuditLog, AuditUnavailableError, redact
from auth import SynologyAuth
from config import config
from confirm import ConfirmationError, ConfirmationTokens, load_secret
from container import SynologyContainer
from downloadstation import SynologyDownloadStation
from filestation import SynologyFileStation
from health import SynologyHealth
from iscsi import SynologyISCSI
from iscsi.synology_iscsi import _uuid_list
from nfs import SynologyNFS
from paths import (
    PathOutsideRootsError,
    admit_write,
    ensure_within_roots,
    validate_delete_path,
)
from tool_policy import Risk, risk_for
from tool_safety import fence_content
from tools import ALL_TOOLS, DOMAINS, LOGIN_TOOL, LOGOUT_TOOL
from tools._common import ToolSpec
from trash import (
    TrashPolicy,
    TrashUnavailableError,
    TrashVerificationError,
    soft_delete,
    trash_root_for,
)
from update import SynologySecurity, SynologyUpdate
from upload_source import open_upload_source
from usermanagement import SynologyUserManager

# DSM's login codes, decoded. One table for both call sites (`_handle_login`
# and `_login_nas`) so the two cannot drift apart, which they already had.
_DSM_LOGIN_CODES = (
    "400 bad account/password, 401 account disabled, "
    "402 permission denied (the account may lack DSM application access), "
    "403 2FA required, 404 2FA code failed"
)


def _login_failure_detail(result: object) -> str:
    """Render a failed login, without echoing the request body back.

    DSM answers a bad login with a bare number, so the caller needs it decoded.
    Not every failure is numeric, though: `SynologyAuth` raises its own string
    codes, and those carry a message written for the operator --
    `unexpected_redirect` names the fix ("configure the final https:// URL
    directly"). Dropping it leaves the caller holding a code that is not in
    DSM's table and no explanation, and mislabels it a DSM code.
    """
    error = result.get("error") if isinstance(result, dict) else None
    error = error if isinstance(error, dict) else {}
    code = error.get("code", "unknown")
    message = error.get("message")

    # DSM's own codes arrive as JSON numbers; a numeric *string* is treated the
    # same way so the table still applies.
    if isinstance(code, int) or (isinstance(code, str) and code.isdigit()):
        return f"DSM error code {code}. Common codes: {_DSM_LOGIN_CODES}."
    if code == "unknown":
        # What SynologyAuth returns once every API version has been tried
        # without yielding a code it recognises. Two different situations reach
        # here and they are not distinguishable from this dict: nothing answered
        # at all (unreachable, wrong port, TLS refused), or DSM answered with a
        # code outside the set SynologyAuth short-circuits on -- which it then
        # discards. So describe the absence of a recognised result rather than
        # asserting silence, which would send an operator with a 500-response
        # NAS hunting for a network fault that is not there.
        return (
            "no recognised DSM error code. Every API version was tried without "
            "one; either nothing answered (check the NAS is reachable at this "
            "URL and port) or DSM replied with a code outside the table below, "
            "in which case its own log has the request."
        )
    return f"{code}: {message or 'no detail reported'}"


class ToolFailureError(Exception):
    """A tool operation that failed or was refused, with its JSON payload.

    Raised rather than returned so the MCP layer can set the protocol's error
    flag while still delivering the structured body: a caller that inspects
    `isError` and a caller that parses the JSON then agree. Returning the
    payload as ordinary content sets `isError` false, which reports a refusal
    or a partial failure as a success.
    """

    def __init__(self, payload: dict):
        super().__init__(payload.get("error", {}).get("message", "tool failed"))
        self.payload = payload


def tool_failure(code: str, message: str) -> ToolFailureError:
    """Build the one error body every tool refusal and failure uses."""
    return ToolFailureError(
        {"success": False, "error": {"code": code, "message": message}}
    )


def _answer_approved(answer: object) -> bool:
    """True only for an explicit `accept` carrying `approve: true`.

    `inputResponses` values arrive as SDK models or plain mappings depending on
    the transport; both are handled. Anything else — decline, cancel, a missing
    field, a truthy string — is a refusal.
    """
    if answer is None:
        return False
    action = answer.get("action") if isinstance(answer, dict) else getattr(answer, "action", None)
    if action != "accept":
        return False
    content = answer.get("content") if isinstance(answer, dict) else getattr(answer, "content", None)
    return isinstance(content, dict) and content.get("approve") is True

# Suppress InsecureRequestWarning when verify_ssl is disabled (internal NAS devices).
# urllib3's warning filter is process-global, so this has to consider any NAS that
# turns verification off individually, not just the global setting.
_unverified_nas = [
    name for name, cfg in config.nas_configs.items() if not cfg.get("verify_ssl", config.verify_ssl)
]
if not config.verify_ssl or _unverified_nas:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    if not config.verify_ssl:
        logger.warning(
            "SSL verification is disabled. Set VERIFY_SSL=true if your NAS has a valid SSL certificate."
        )
    else:
        logger.warning(
            "SSL verification is disabled for: "
            f"{', '.join(_unverified_nas)}. Certificate warnings are suppressed process-wide."
        )


class SynologyMCPServer:
    """MCP Server for Synology NAS operations."""

    def __init__(self):
        self.auth_instances: Dict[str, SynologyAuth] = {}
        self.sessions: Dict[str, str] = {}  # base_url -> session_id
        self.syno_tokens: Dict[str, str] = {}  # base_url -> SynoToken (CSRF, DSM 7.3.2+)
        self.filestation_instances: Dict[str, SynologyFileStation] = {}
        self.downloadstation_instances: Dict[str, SynologyDownloadStation] = {}
        self.health_instances: Dict[str, SynologyHealth] = {}
        self.container_instances: Dict[str, SynologyContainer] = {}
        self.nfs_instances: Dict[str, SynologyNFS] = {}
        self.iscsi_instances: Dict[str, SynologyISCSI] = {}
        self.reverse_proxy_instances: Dict[str, SynologyReverseProxy] = {}
        self.update_instances: Dict[str, SynologyUpdate] = {}
        self.security_instances: Dict[str, SynologySecurity] = {}
        # One lock per NAS key, guarding the lazy login in _resolve_base_url.
        # Created lazily and only ever touched from the event-loop thread, so
        # the dict itself needs no locking.
        self._login_locks: Dict[str, "asyncio.Lock"] = {}
        self.usermgr_instances: Dict[str, SynologyUserManager] = {}
        self.nas_name_map: Dict[str, str] = {}  # nas_name -> base_url
        self._session_locks: Dict[str, threading.RLock] = {}
        self._session_locks_guard = threading.Lock()
        self._failed_logins: Dict[str, tuple[float, str]] = {}
        self._tool_registry: Dict[str, tuple[types.Tool, Callable]] = {}
        # One id per process, so lines from a restarted server are still
        # attributable to a single run without relying on timestamps.
        self.run_id = uuid4().hex[:12]
        # Uploads can take hours; in asyncio's shared pool a few would leave no
        # thread for any other tool.
        self._upload_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="upload")
        self._uploads: set[tuple[str, str]] = set()
        self.audit = AuditLog(
            config.audit_log_path,
            enabled=config.audit_enabled,
            max_bytes=config.audit_log_max_bytes,
            keep=config.audit_log_keep,
            run_id=self.run_id,
        )
        self.confirm = ConfirmationTokens(
            load_secret(config.confirm_secret, Path(config.confirm_secret_file)),
            ttl_seconds=config.confirm_ttl_seconds,
        )
        self.tool_profile = (
            config.tool_profile if config.tool_profile in self._TOOL_PROFILES else "full"
        )
        if config.tool_profile not in self._TOOL_PROFILES:
            logger.warning(
                "Unknown MCP_TOOL_PROFILE %r; using 'full'. Valid: %s",
                config.tool_profile, ", ".join(sorted(self._TOOL_PROFILES)),
            )
        self._withheld_tools = 0
        self._withheld_by_domain = 0
        self.api_keys = ApiKeyStore(
            config.data_dir / "api_keys.json", always_require=config.require_api_key
        )
        self.server = self._create_server()
        self._register_all_tools()
        # Two filters withhold here and an operator needs to tell them apart:
        # `MCP_TOOL_PROFILE=full` with a domain disabled would otherwise read
        # as "full, N withheld", which contradicts what `full` means.
        # The wording below is pinned in several places, so changing it is not
        # local: .github/workflows/docker-ci.yml greps "<N> tools registered"
        # from the container's log output to confirm the image CMD got this
        # far -- note the line goes to stderr, since setup_logging's
        # basicConfig names no stream, and the CI step only sees it because it
        # merges streams with 2>&1; tests/test_tool_profile.py selects the
        # record on the same substring and then asserts the
        # "(N by profile, N by MCP_DISABLED_TOOL_DOMAINS)" half, which caplog
        # raises to INFO itself and so survives a higher LOG_LEVEL; and README
        # documents the split. Only the CI grep depends on the line being
        # emitted at all.
        logger.info(
            "Tool profile %s: %d tools registered, %d withheld (%d by profile, %d by MCP_DISABLED_TOOL_DOMAINS)",
            self.tool_profile,
            len(self._tool_registry),
            self._withheld_tools,
            self._withheld_tools - self._withheld_by_domain,
            self._withheld_by_domain,
        )

    def _create_server(self) -> Server:
        """Create the MCP server with mcp 2.0 constructor-style handlers.

        mcp 2.0 removed the decorator API (`@server.list_tools()` /
        `@server.call_tool()`); handlers are now passed as constructor
        callbacks. The async wrappers below adapt the callback signatures
        (`ctx, params`) to the existing handler methods.
        """

        async def on_list_tools(
            ctx: ServerRequestContext, params: Optional[PaginatedRequestParams]
        ) -> ListToolsResult:
            return ListToolsResult(tools=self._get_tool_definitions(self._client_of(ctx)))

        async def on_call_tool(
            ctx: ServerRequestContext, params: CallToolRequestParams
        ) -> CallToolResult | types.InputRequiredResult:
            caller = current_client.set(self._client_of(ctx))
            try:
                outcome = await self._dispatch_tool(
                    params.name, params.arguments or {}, ctx, params
                )
                if isinstance(outcome, types.InputRequiredResult):
                    # MCP 2026-07-28: the call is not finished; the client asks
                    # the user and retries with inputResponses + requestState.
                    return outcome
                # Results carry NAS-sourced text (file names, file contents,
                # logs, download names), so fence it as data for the model.
                return CallToolResult(content=fence_content(outcome))
            except ToolFailureError as failure:
                # A refused or failed operation, carrying its structured payload.
                # Returning it as ordinary content would leave the protocol's
                # error flag FALSE, so a client that keys on isError -- rather
                # than parsing our JSON -- would read a refusal, or a partial
                # mapping failure, as a success.
                return CallToolResult(
                    content=[
                        types.TextContent(
                            type="text", text=json.dumps(failure.payload, indent=2)
                        )
                    ],
                    is_error=True,
                )
            except Exception as e:
                return CallToolResult(
                    content=[types.TextContent(type="text", text=f"Error executing {params.name}: {e!s}")],
                    is_error=True,
                )
            finally:
                current_client.reset(caller)

        return Server(
            config.server_name,
            version=config.server_version,
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
        )

    _TOOL_PROFILES = frozenset({"full", "no_destructive", "read_only"})
    # Session establishment changes no NAS data, and withholding it would make
    # every read fail on deployments without auto-login: a client could never
    # create the session it needs. Kept in every profile.
    _SESSION_TOOLS = frozenset({LOGIN_TOOL.name, LOGOUT_TOOL.name})
    # Annotations say these are destructive already; the set keeps the warning
    # if a future edit softens the classification, since overwrite/password can
    # still make one call destructive.
    _CONFIRM_SUFFIX_TOOLS = frozenset(
        {"create_file", "copy_file", "move_file", "synology_set_user"}
    )
    # Class defaults so an instance built via __new__ (tests) still registers;
    # __init__ overrides these. Every counter _register_all_tools touches needs
    # one, or a __new__-built server raises AttributeError instead of
    # registering.
    tool_profile = "full"
    _withheld_tools = 0
    _withheld_by_domain = 0

    @classmethod
    def _profile_allows(
        cls, profile: str, name: str, annotations: Optional[types.ToolAnnotations]
    ) -> bool:
        """Whether a profile exposes this tool at all.

        The server's own profile filters at registration: a withheld tool is
        absent from tools/list and cannot be called, stronger than a client-side
        deny list. An API key's profile filters again per request.
        """
        if name in cls._SESSION_TOOLS or profile == "full":
            return True
        if annotations is None:
            return False
        if annotations.read_only_hint:
            return True
        return profile == "no_destructive" and annotations.destructive_hint is False

    @staticmethod
    def _client_of(ctx: ServerRequestContext) -> Optional[Client]:
        """The API key behind a request, or None for an anonymous caller.

        Every HTTP request passes ApiKeyMiddleware, which records its decision.
        A request without that record is refused rather than taken as anonymous,
        because anonymous access is unrestricted. Stdio has no HTTP request.
        """
        if ctx.request is None:
            return None
        try:
            return ctx.request.scope[SCOPE_KEY]
        except (AttributeError, KeyError):
            raise PermissionError("request was not authenticated") from None

    def _client_may_use(self, client: Client, tool: types.Tool) -> bool:
        # Sessions are shared by every client: login can swap the account the
        # others run under and logout cuts them off, so a limited key gets neither.
        if tool.name in self._SESSION_TOOLS:
            return client.nas is None and client.profile == "full"
        return self._profile_allows(client.profile, tool.name, tool.annotations)

    def _limit_to_client_nas(self, client: Client, tool: types.Tool, arguments: dict) -> dict:
        """Pin a call to one of the NAS units the key may reach.

        Returns arguments that name the NAS explicitly and carry no base_url, so
        nothing later can resolve to a different one.
        """
        if client.nas is None or "nas_name" not in (tool.input_schema or {}).get("properties", {}):
            return arguments
        configured = {
            name: str(config.get_synology_config(name)["base_url"]).rstrip("/")
            for name in self._configured_nas_names()
        }
        # Sessions are per address. If a name outside the limit shares one, the
        # call could run under that other account, so the address is off limits.
        others = {url.lower() for name, url in configured.items() if name not in client.nas}
        urls = {
            name: url
            for name, url in configured.items()
            if name in client.nas and url.lower() not in others
        }
        name = arguments.get("nas_name")
        base_url = arguments.get("base_url")
        if not name and base_url:
            matches = [n for n, url in urls.items() if url == str(base_url).rstrip("/")]
            name = matches[0] if matches else base_url
        elif not name and len(urls) == 1:
            name = next(iter(urls))
        if name not in urls:
            allowed = ", ".join(sorted(urls)) or (
                "none (not configured, or another entry uses the same address)"
            )
            raise tool_failure(
                "nas_not_allowed",
                f"This API key may only use these NAS units: {allowed}. "
                + ("Pass one as nas_name." if not name else "Nothing was done."),
            )
        pinned = {key: value for key, value in arguments.items() if key != "base_url"}
        return {**pinned, "nas_name": name}

    @staticmethod
    def _configured_nas_names() -> list[str]:
        """Configured names; the single NAS from the environment is 'default'."""
        names = config.get_nas_names()
        return names or (["default"] if config.has_synology_credentials() else [])

    def _register_tool(self, spec: ToolSpec) -> None:
        """Register one declarative tool, resolving its handler."""
        if not self._profile_allows(self.tool_profile, spec.name, spec.annotations):
            self._withheld_tools += 1
            return
        description = spec.description
        if (
            risk_for(spec.annotations, spec.name) is Risk.DESTRUCTIVE
            or spec.name in self._CONFIRM_SUFFIX_TOOLS
        ):
            description += (
                "\n\nDestructive calls (including overwrite=true) require the client's "
                "MCP 2026-07-28 confirmation form. Unsupported clients are refused."
            )
        handler = spec.handler
        if isinstance(handler, str):
            handler = getattr(self, handler)
            if spec.handler_kwargs:
                handler = partial(handler, **spec.handler_kwargs)
        elif spec.handler_kwargs:
            raise ValueError(
                f"{spec.name}: handler_kwargs only apply to a method-name handler"
            )
        tool = types.Tool(
            name=spec.name,
            description=description,
            # Field name, not the `inputSchema` wire alias: pydantic accepts
            # both (populate_by_name), and only this one is visible to a type
            # checker. The serialized output is identical either way.
            input_schema=spec.schema,
            # Hints, not enforcement: a client may ignore them. The server's own
            # guards are risk_for() in _dispatch_tool and the audit pre-flight.
            # A copy per registration so one assignment cannot reclassify a bucket.
            annotations=spec.annotations.model_copy(),
        )
        self._tool_registry[spec.name] = (tool, handler)

    def _register_all_tools(self) -> None:
        """Register the declarative catalog, then the conditional session tools.

        Order is preserved from `tools.ALL_TOOLS` because it is what tools/list
        reports. Login/logout exist only when auto-login cannot establish a
        session; they are additive but exempt from profile filtering.

        A domain named in `MCP_DISABLED_TOOL_DOMAINS` is withheld before the
        profile filter runs, so it is absent from tools/list and uncallable.
        """
        withheld = self._disabled_tool_names()
        for spec in ALL_TOOLS:
            if spec.name in withheld:
                self._withheld_tools += 1
                self._withheld_by_domain += 1
                continue
            # Useless without a directory to read from, so it costs a client
            # nothing in tools/list until the operator configures one.
            if spec.name == "upload_file" and not config.upload_dir:
                continue
            self._register_tool(spec)
        # Without a NAS yet, the portal is where one gets added, not a client.
        waits_for_portal = (
            config.http_enabled and config.portal_enabled and not config.xiaozhi_enabled
        )
        if not config.auto_login or not (config.has_synology_credentials() or waits_for_portal):
            for spec in (LOGIN_TOOL, LOGOUT_TOOL):
                if spec.name in withheld:
                    self._withheld_tools += 1
                    self._withheld_by_domain += 1
                    continue
                self._register_tool(spec)

    def _disabled_tool_names(self) -> set:
        """Names held by a disabled domain.

        An unknown domain name is a configuration error, not a silently empty
        filter: dropping the name would leave the domain exposed when the
        operator asked for it to be withheld, and the typo would only surface
        later as a surprise.
        """
        unknown = [d for d in config.disabled_tool_domains if d not in DOMAINS]
        if unknown:
            raise ValueError(
                f"Unknown tool domain(s) in MCP_DISABLED_TOOL_DOMAINS: {', '.join(unknown)}. "
                f"Valid domains: {', '.join(sorted(DOMAINS))}"
            )
        return {
            spec.name
            for domain in config.disabled_tool_domains
            for spec in DOMAINS[domain]
        }

    def _get_tool_definitions(self, client: Optional[Client] = None):
        """Get the tool definitions this caller may use."""
        return [
            tool
            for tool, _ in self._tool_registry.values()
            if client is None or self._client_may_use(client, tool)
        ]

    def _session_lock(self, base_url: str) -> threading.RLock:
        """Return the shared re-entrant lock for one normalized NAS URL."""
        normalized = base_url.rstrip("/")
        with self._session_locks_guard:
            return self._session_locks.setdefault(normalized, threading.RLock())

    def _login_nas(self, nas_name: Optional[str]) -> str:
        """Log in to a configured NAS and return its base_url.

        Single login path shared by startup auto-login and the on-demand login
        in _get_base_url, so the two cannot drift apart. Raises with the DSM
        error code on failure; callers decide whether that is fatal.
        """
        nas_cfg = config.get_synology_config(nas_name)
        base_url = nas_cfg["base_url"].rstrip("/")
        label = nas_name or "default"

        if base_url not in self.auth_instances:
            self.auth_instances[base_url] = SynologyAuth(
                base_url, verify_ssl=config.verify_ssl_for(base_url)
            )

        auth = self.auth_instances[base_url]
        auth.on_relogin = self._resync_session_after_relogin
        # Optional 2FA material from settings.json (or legacy .env for
        # otp_code). device_id wins over otp_code; both None means the DSM
        # account has 2FA off.
        result = auth.login(
            nas_cfg["username"],
            nas_cfg["password"],
            otp_code=nas_cfg.get("otp_code"),
            device_id=nas_cfg.get("device_id"),
        )

        if not result.get("success"):
            raise Exception(
                f"Login to NAS '{label}' failed: {_login_failure_detail(result)}"
            )

        session_id = result["data"]["sid"]
        self.sessions[base_url] = session_id
        syno_token = result["data"].get("synotoken")
        if syno_token:
            self.syno_tokens[base_url] = syno_token
        else:
            self.syno_tokens.pop(base_url, None)

        # Store the name->url mapping for tool resolution.
        self.nas_name_map[label] = base_url
        if nas_name is None:
            self.nas_name_map[base_url] = base_url

        # Persist the DSM device token rather than asking the user to copy it
        # by hand. DSM may return a *refreshed* `did` on a login that already
        # presented one, which retires the old value; keeping it only in
        # memory means the token in settings.json is dead as soon as this
        # process exits, and every later start falls back to "OTP required"
        # (403). Only present when DSM issued one — i.e. the first-time OTP
        # login (the steady-state `device_id` path doesn't echo it back).
        did = result["data"].get("did")
        if did and nas_name:
            if config.save_device_id(nas_name, did):
                logger.info(f"{label}: stored refreshed device_id")
        elif did:
            # Legacy .env single-NAS mode has no settings.json entry to write
            # into, so fall back to telling the user. Logged in full because
            # (a) the value is destined for settings.json anyway and (b) it's
            # useless without the password, so truncation provides no
            # meaningful protection.
            logger.warning(
                f"{label}: 2FA bootstrap - copy this device_id into "
                f"settings.json to skip OTP on future starts: {did}"
            )
        logger.info(f"{label}: session {session_id[:8]}...")

        for inst_dict in self._service_instance_dicts():
            inst_dict.pop(base_url, None)

        return base_url

    #: Seconds before a call may repeat an on-demand login that failed. Each try
    #: can take a minute, and DSM blocks an address after a few wrong passwords.
    LOGIN_RETRY_SECONDS = 60

    def _login_on_demand(self, name: Optional[str], url: str) -> str:
        """Log in for a tool call. The caller holds the session lock."""
        failed_at, reason = self._failed_logins.get(url, (0.0, ""))
        wait = failed_at + self.LOGIN_RETRY_SECONDS - time.monotonic()
        if reason and wait > 0:
            raise RuntimeError(f"{reason} Next try in {round(wait) + 1} seconds.")
        try:
            result = self._login_nas(name)
        except Exception as exc:
            self._failed_logins[url] = (time.monotonic(), str(exc))
            raise
        self._failed_logins.pop(url, None)
        return result

    def _needs_login(self, tool: types.Tool, arguments: dict) -> bool:
        """Whether resolving the NAS of this call has to log in first."""
        if tool.name in self._SESSION_TOOLS:
            return False
        if arguments.get("base_url") and not arguments.get("nas_name"):
            return False  # with both, the name wins, as in _get_base_url
        if "nas_name" not in (tool.input_schema or {}).get("properties", {}):
            return False
        name = arguments.get("nas_name")
        if name:
            return self.nas_name_map.get(name) not in self.sessions
        return self._default_url() not in self.sessions

    def _nas_is_ambiguous(self, tool: types.Tool, arguments: dict) -> bool:
        """Whether a call names no NAS although there are several.

        Which one is the first can change with a restart, after an import or a
        removal, and with AUTO_LOGIN=false after any new login. Reading from it
        is harmless, writing to it is not.
        """
        return (
            "nas_name" in (tool.input_schema or {}).get("properties", {})
            and not arguments.get("nas_name")
            and not arguments.get("base_url")
            and len(self._configured_urls().union(self.sessions)) > 1
        )

    def _configured_urls(self) -> set[str]:
        return {
            str(config.get_synology_config(name)["base_url"]).rstrip("/")
            for name in self._configured_nas_names()
        }

    def connect_nas(self, name: str) -> None:
        """Log in to a configured NAS now. Blocking; raises when DSM refuses."""
        url = config.get_synology_config(name)["base_url"].rstrip("/")
        with self._session_lock(url):
            self._close_session(url)
            self._login_nas(name if name in config.nas_configs else None)
            self._failed_logins.pop(url, None)

    def disconnect_nas(self, name: str) -> None:
        """Stop using a NAS now: end its session and forget its account."""
        cfg = config.nas_configs.get(name)
        if cfg is None:
            return
        url = cfg["base_url"].rstrip("/")
        with self._session_lock(url):
            self.nas_name_map.pop(name, None)
            config.deactivate_nas(name)
            self._close_session(url)

    def replace_nas(self, name: str, old_url: str) -> None:
        """Switch to the stored account of this name, ending the session of the old one.

        The session goes first: while the new limits are active under a new
        address, nothing may still reach the old address without them.
        """
        old_url = old_url.rstrip("/")
        with self._session_lock(old_url):
            for known, url in list(self.nas_name_map.items()):
                if url == old_url:
                    self.nas_name_map.pop(known, None)
            self._close_session(old_url)
            self._failed_logins.pop(old_url, None)
            config.activate_stored_nas(name)

    def _close_session(self, url: str) -> None:
        auth = self.auth_instances.pop(url, None)
        if auth is not None:
            # First, or a session renewal that is running could register its
            # result after the lines below.
            auth.forget()
        session_id = self.sessions.pop(url, None)
        self.syno_tokens.pop(url, None)
        for inst_dict in self._service_instance_dicts():
            inst_dict.pop(url, None)
        if auth is not None and session_id:
            try:
                auth.logout(session_id)
            except Exception as exc:
                logger.warning("Could not end the DSM session on %s: %s", url, exc)

    def _default_url(self) -> Optional[str]:
        """The NAS for calls that name none: the first one configured.

        Also while it is not connected. Falling back to the next one would let
        an upload land on another NAS whenever the first is down or being
        edited. Only with AUTO_LOGIN=false, where the user picks what is
        connected, is it the oldest session.
        """
        urls = [
            str(config.get_synology_config(name)["base_url"]).rstrip("/")
            for name in self._configured_nas_names()
        ]
        if config.auto_login and urls:
            return urls[0]
        return next(iter(self.sessions), None)

    @staticmethod
    def _write_error(code: str, exc: ValueError) -> "ToolFailureError":
        return tool_failure(code, str(exc))

    def _admit_write_args(
        self, tool: str, arguments: dict, base_url: str
    ) -> dict[str, str]:
        """Canonical arguments for one File Station write, or a refusal error."""
        try:
            return admit_write(
                tool, arguments, config.file_station_write_paths_for(base_url)
            )
        except PathOutsideRootsError as exc:
            raise self._write_error("path_outside_roots", exc) from exc
        except ValueError as exc:
            raise self._write_error("invalid_write_path", exc) from exc

    async def _base_url_for(self, arguments: dict) -> str:
        """Resolve the target NAS without blocking the event loop."""
        return await asyncio.to_thread(self._get_base_url, arguments)

    async def _filestation_for(
        self, arguments: dict, base_url: str | None = None
    ) -> tuple[str, SynologyFileStation]:
        """Resolve a NAS and its File Station client in one step.

        Write handlers pass `base_url` after admission so that a refused target
        is reported before a missing session, preserving the guard order.
        """
        if base_url is None:
            base_url = await self._base_url_for(arguments)
        # In a thread too: it waits while the portal reconnects this NAS.
        return base_url, await asyncio.to_thread(self._get_filestation, base_url)

    def _get_filestation(self, base_url: str) -> SynologyFileStation:
        """Get or create FileStation instance for a base URL."""
        base_url = base_url.rstrip("/")
        with self._session_lock(base_url):
            if base_url not in self.sessions:
                raise Exception(f"No active session for {base_url}. Please login first.")

            if base_url not in self.filestation_instances:
                session_id = self.sessions[base_url]
                self.filestation_instances[base_url] = SynologyFileStation(
                    base_url,
                    session_id,
                    verify_ssl=config.verify_ssl_for(base_url),
                    syno_token=self.syno_tokens.get(base_url),
                )

            return self.filestation_instances[base_url]

    def _get_downloadstation(self, base_url: str) -> SynologyDownloadStation:
        """Get or create DownloadStation instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.downloadstation_instances:
            session_id = self.sessions[base_url]
            self.downloadstation_instances[base_url] = SynologyDownloadStation(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.downloadstation_instances[base_url]

    def _get_health(self, base_url: str) -> SynologyHealth:
        """Get or create Health instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.health_instances:
            session_id = self.sessions[base_url]
            self.health_instances[base_url] = SynologyHealth(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.health_instances[base_url]

    def _get_container(self, base_url: str) -> SynologyContainer:
        """Get or create Container Manager instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.container_instances:
            session_id = self.sessions[base_url]
            self.container_instances[base_url] = SynologyContainer(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),

            )

        return self.container_instances[base_url]

    def _get_nfs(self, base_url: str) -> SynologyNFS:
        """Get or create NFS instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.nfs_instances:
            session_id = self.sessions[base_url]
            self.nfs_instances[base_url] = SynologyNFS(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.nfs_instances[base_url]

    def _get_reverse_proxy(self, base_url: str) -> SynologyReverseProxy:
        """Get or create the Login Portal reverse proxy instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.reverse_proxy_instances:
            session_id = self.sessions[base_url]
            self.reverse_proxy_instances[base_url] = SynologyReverseProxy(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.reverse_proxy_instances[base_url]

    def _get_iscsi(self, base_url: str) -> SynologyISCSI:
        """Get or create SAN Manager (iSCSI) instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.iscsi_instances:
            session_id = self.sessions[base_url]
            self.iscsi_instances[base_url] = SynologyISCSI(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.iscsi_instances[base_url]

    def _get_update(self, base_url: str) -> SynologyUpdate:
        """Get or create the DSM/package update instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.update_instances:
            self.update_instances[base_url] = SynologyUpdate(
                base_url,
                self.sessions[base_url],
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.update_instances[base_url]

    def _get_security(self, base_url: str) -> SynologySecurity:
        """Get or create the security-posture instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.security_instances:
            self.security_instances[base_url] = SynologySecurity(
                base_url,
                self.sessions[base_url],
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.security_instances[base_url]

    def _get_usermgr(self, base_url: str) -> SynologyUserManager:
        """Get or create UserManager instance for a base URL."""
        if base_url not in self.sessions:
            raise Exception(f"No active session for {base_url}. Please login first.")

        if base_url not in self.usermgr_instances:
            session_id = self.sessions[base_url]
            self.usermgr_instances[base_url] = SynologyUserManager(
                base_url,
                session_id,
                verify_ssl=config.verify_ssl_for(base_url),
                syno_token=self.syno_tokens.get(base_url),
            )

        return self.usermgr_instances[base_url]

    async def _auto_login_if_configured(self):
        """Automatically login to all configured NAS units."""
        logger.debug(f"Config: {config}")

        if not config.auto_login:
            logger.info("Auto-login disabled")
            return
        if not config.has_synology_credentials():
            logger.warning("No Synology credentials configured")
            return

        # A List[str] normally; [None] marks the legacy single-NAS .env case.
        nas_names: list[Optional[str]] = list(config.get_nas_names())
        if not nas_names:
            nas_names = [None]

        success_count = 0
        for nas_name in nas_names:
            label = nas_name or "default"
            try:
                logger.info(f"Auto-login: {label}...")
                base_url = self._login_nas(nas_name)
                logger.info(f"{label}: session established ({base_url})")
                success_count += 1
            except Exception as e:
                logger.warning(f"{nas_name or 'default'}: {e}")
                if config.debug:
                    logger.debug("Traceback:", exc_info=True)

        if success_count == 0:
            raise Exception("Auto-login failed for all configured NAS units — stopping server.")
        logger.info(f"Connected to {success_count}/{len(nas_names)} NAS unit(s)")

    #: Tools whose arguments are checked against their declared schema before the
    #: handler runs. An argument a handler does not read is otherwise DISCARDED
    #: in silence, and for these tools that is not a failed call, it is a false
    #: success: `chapUser`/`chapPassword` produce a target with no
    #: authentication, and `lun_type` instead of `type` silently takes the
    #: default. Enumerating misspellings cannot fix that -- only refusing what
    #: was not declared can. Scoped to the tools added with this mechanism rather
    #: than applied server-wide, because the older handlers have not been audited
    #: for arguments they read without declaring.
    _STRICT_ARG_TOOLS = frozenset(
        {
            "synology_lun_create",
            "synology_lun_delete",
            "synology_target_list",
            "synology_target_get",
            "synology_target_create",
            "synology_target_delete",
            "synology_target_map_lun",
            "synology_target_unmap_lun",
            "synology_update_status",
            "synology_security_posture",
            "synology_dsm_update_download",
            "synology_dsm_update_install",
            "synology_terminal_set",
            "synology_autoblock_set",
            "synology_autoblock_allow_add",
            "synology_autoblock_allow_remove",
            "synology_https_redirect_set",
        }
    )

    def _reject_undeclared_arguments(self, name: str, arguments: dict) -> Optional[dict]:
        """Return an error payload if `arguments` names anything undeclared."""
        tool, _ = self._tool_registry[name]
        declared = set((tool.input_schema or {}).get("properties", {}))
        # Keys beginning with "_" belong to the protocol (_meta), not the tool.
        unknown = sorted(k for k in arguments if k not in declared and not k.startswith("_"))
        if not unknown:
            return None
        return {
            "success": False,
            "error": {
                "code": "unknown_argument",
                "message": (
                    f"{name} does not accept {', '.join(unknown)}, so nothing was done. "
                    f"Accepted arguments: {', '.join(sorted(declared))}."
                ),
            },
        }

    #: Protocol revision that replaced server-initiated requests with the
    #: multi-round-trip `input_required` pattern.
    _MRTR_VERSION = "2026-07-28"

    @staticmethod
    def _at_least(version: Optional[str], minimum: str) -> bool:
        def parts(value: str) -> tuple[int, ...]:
            try:
                return tuple(int(piece) for piece in value.split("-"))
            except (AttributeError, ValueError):
                return ()

        return parts(version or "") >= parts(minimum)

    def _supports_confirmation_round_trip(
        self, ctx: Optional[ServerRequestContext]
    ) -> bool:
        """Whether this connection can answer an inline form elicitation."""
        if ctx is None or not self._at_least(ctx.protocol_version, self._MRTR_VERSION):
            return False
        capabilities = getattr(ctx.session, "client_capabilities", None)
        elicitation = getattr(capabilities, "elicitation", None) if capabilities else None
        if elicitation is None:
            return False
        # The spec's backwards-compat rule: an empty elicitation capability
        # means form mode only (url unsupported, form implicitly declared).
        form = getattr(elicitation, "form", None)
        url = getattr(elicitation, "url", None)
        return form is not None or (form is None and url is None)

    def _confirmation_plan(self, name: str, arguments: dict) -> str:
        details = {k: v for k, v in (arguments or {}).items() if k != "content"}
        if "content" in (arguments or {}):
            content = str(arguments["content"])
            details["content_bytes"] = len(content.encode())
            details["content_sha256"] = hashlib.sha256(content.encode()).hexdigest()
        return (
            f"Approve {name} with {json.dumps(redact(details), ensure_ascii=False)}? "
            "This may overwrite or permanently delete data. Trash availability "
            "is not guaranteed."
        )

    def _confirmation_error(self, name: str, message: str) -> ToolFailureError:
        return ToolFailureError(
            {
                "success": False,
                "error": {
                    "code": "confirmation_required",
                    "message": message,
                    "tool": name,
                    "next": (
                        "Use a client supporting MCP 2026-07-28 form elicitation "
                        "and approve the exact operation in its confirmation UI."
                    ),
                },
            }
        )

    def _confirmation_target(self, name: str, arguments: dict) -> str:
        """Resolve the approved NAS without logging in or mutating sessions."""
        nas_name = arguments.get("nas_name")
        if nas_name:
            target = getattr(self, "nas_name_map", {}).get(nas_name)
            if not target and nas_name in config.nas_configs:
                target = config.get_synology_config(nas_name).get("base_url")
            if not target and not config.nas_configs and nas_name == "default":
                target = config.get_synology_config().get("base_url")
        elif arguments.get("base_url"):
            target = arguments["base_url"]
        elif default := self._default_url():
            target = default
        elif len(config.nas_configs) == 1 or not config.nas_configs:
            target = config.get_synology_config().get("base_url")
        else:
            target = None
        if not isinstance(target, str) or not self._validate_url(target):
            raise self._confirmation_error(name, "Specify an unambiguous nas_name or base_url before approval.")
        return target.rstrip("/")

    async def _confirm_destructive(
        self,
        name: str,
        arguments: dict,
        ctx: Optional[ServerRequestContext],
        params: Optional[CallToolRequestParams],
        target: str,
    ) -> str | types.InputRequiredResult:
        """Return how the call was confirmed, or an input-required result.

        Only a signed round-trip state and an affirmative form response permit
        execution. Clients without form elicitation fail closed.
        """
        if "confirm_token" in arguments:
            raise self._confirmation_error(name, "confirm_token is no longer supported.")
        if config.confirm_mode == "off":
            return "none"

        client = current_client.get()
        binding = {
            "arguments": arguments,
            "resolved_nas": target,
            # An approval given to one API key is not valid for another.
            "client": client.id if client else None,
        }
        responses = getattr(params, "input_responses", None) if params is not None else None
        state = getattr(params, "request_state", None) if params is not None else None
        if responses is not None and state:
            try:
                self.confirm.consume(self.confirm.decode_state(state), name, binding)
            except ConfirmationError as exc:
                raise ToolFailureError(
                    {
                        "success": False,
                        "error": {
                            "code": "confirmation_invalid",
                            "message": str(exc),
                            "tool": name,
                        },
                    }
                ) from exc
            if not _answer_approved(responses.get("confirm")):
                raise ToolFailureError(
                    {
                        "success": False,
                        "error": {
                            "code": "confirmation_declined",
                            "message": f"{name} was not approved; nothing was executed.",
                            "tool": name,
                        },
                    }
                )
            return "round-trip"

        if config.confirm_mode == "mrtr" and self._supports_confirmation_round_trip(ctx):
            state = self.confirm.encode_state(self.confirm.issue(name, binding))
            return types.InputRequiredResult(
                result_type="input_required",
                input_requests={
                    "confirm": types.ElicitRequest(
                        method="elicitation/create",
                        params=types.ElicitRequestFormParams(
                            mode="form",
                            message=self._confirmation_plan(name, {**arguments, "resolved_nas": target}),
                            requested_schema={
                                "type": "object",
                                "properties": {
                                    "approve": {
                                        "type": "boolean",
                                        "title": "Approve",
                                        "description": "Run this destructive operation",
                                        "default": False,
                                    }
                                },
                                "required": ["approve"],
                            },
                        ),
                    )
                },
                request_state=state,
            )

        raise self._confirmation_error(
            name,
            f"'{name}' is destructive and requires confirmation, but this client "
            "cannot answer the inline confirmation request.",
        )

    async def _dispatch_tool(
        self,
        name: str,
        arguments: dict,
        ctx: Optional[ServerRequestContext] = None,
        params: Optional[CallToolRequestParams] = None,
    ) -> list[types.TextContent] | types.InputRequiredResult:
        """Dispatch a tool call, raising on failure (caller handles isError)."""
        logger.debug(f"Executing tool: {name}")
        try:
            tool, handler = self._tool_registry[name]
        except KeyError:
            self._record_audit(name, arguments, "unknown_tool", Risk.DESTRUCTIVE, None)
            raise ValueError(f"Unknown tool: {name}")
        # The audit trail keeps the first arguments of an oversized call, so
        # undeclared filler must not come before the ones that matter.
        declared = (tool.input_schema or {}).get("properties", {})
        arguments = {
            **{key: arguments[key] for key in declared if key in arguments},
            **arguments,
        }
        client = current_client.get()
        if client is not None:
            if not self._client_may_use(client, tool):
                self._record_audit(
                    name, arguments, "rejected_by_key", risk_for(tool.annotations, name), None
                )
                raise tool_failure(
                    "tool_not_allowed", f"This API key ({client.profile}) may not use '{name}'"
                )
            try:
                arguments = self._limit_to_client_nas(client, tool, arguments)
            except ToolFailureError as exc:
                self._record_audit(
                    name, arguments, "rejected_by_key", risk_for(tool.annotations, name), None,
                    error=str(exc),
                )
                raise
        if name in self._STRICT_ARG_TOOLS:
            refusal = self._reject_undeclared_arguments(name, arguments)
            if refusal:
                self._record_audit(
                    name, arguments, "rejected_unknown_argument",
                    risk_for(tool.annotations, name), None,
                    error=refusal.get("error", {}).get("message", ""),
                )
                raise ToolFailureError(refusal)

        risk = risk_for(tool.annotations, name, arguments)
        if risk is not Risk.READ and self._nas_is_ambiguous(tool, arguments):
            names = ", ".join(self._configured_nas_names())
            self._record_audit(name, arguments, "rejected_no_nas", risk, None)
            raise tool_failure(
                "nas_name_required",
                f"'{name}' can change something and there are several NAS units. "
                f"Pass nas_name ({names}) or base_url.",
            )
        restricted = [
            profile
            for profile in (self.tool_profile, client.profile if client else "full")
            if profile != "full"
        ]
        if risk is Risk.DESTRUCTIVE and restricted:
            # An additive tool can escalate per call (overwrite=true). The
            # profile promises no destructive operations, so refuse before any
            # confirmation instead of letting an approved call through.
            self._record_audit(name, arguments, "rejected_by_profile", risk, None)
            raise tool_failure(
                "destructive_call_refused_by_profile",
                f"'{name}' with these arguments is destructive, which tool profile "
                f"'{restricted[0]}' does not allow",
            )
        confirmation = "none"
        call_id = uuid4().hex  # ties the outcome of this call to its intent
        execution_arguments = arguments
        if risk is Risk.DESTRUCTIVE:
            try:
                target = self._confirmation_target(name, arguments)
                decision = await self._confirm_destructive(name, arguments, ctx, params, target)
            except ToolFailureError as exc:
                # A refused confirmation is as interesting as an executed call:
                # the trail must show that someone was asked and said no, or
                # that the client could not be asked at all.
                code = exc.payload.get("error", {}).get("code", "")
                if isinstance(code, str) and code.startswith("confirmation_"):
                    self._record_audit(
                        name, arguments, code, risk, None,
                        error=exc.payload.get("error", {}).get("message", ""),
                        extra={"confirmation": code},
                    )
                raise
            if isinstance(decision, types.InputRequiredResult):
                self._record_audit(
                    name, arguments, "confirmation_requested", risk, None,
                    extra={"confirmation": "round-trip"},
                )
                return decision
            confirmation = decision
            # Handlers resolve base_url explicitly; removing the alias prevents
            # a name/session change after approval from redirecting execution.
            execution_arguments = {**arguments, "base_url": target}
            execution_arguments.pop("nas_name", None)
            # Fail closed: an unrecorded destructive action must not run.
            try:
                await asyncio.to_thread(self.audit.ensure_writable)
                await asyncio.to_thread(
                    self.audit.record,
                    tool=name,
                    arguments=arguments,
                    outcome="started",
                    duration_ms=None,
                    risk=risk.value,
                    event="tool_intent",
                    extra={"call": call_id, "confirmation": confirmation, "resolved_nas": target},
                    required=True,
                )
            except AuditUnavailableError as exc:
                raise tool_failure(
                    "audit_unavailable",
                    f"Refused '{name}': the audit trail cannot be written "
                    f"({exc}). Fix MCP_AUDIT_LOG or set MCP_AUDIT=false "
                    "to run without a trail.",
                ) from exc

        started = time.perf_counter()
        try:
            # In a thread: many handlers resolve the NAS on the event loop, where
            # a login to an unreachable one would stop every other request.
            untargeted = (
                name not in self._SESSION_TOOLS
                and "nas_name" in (tool.input_schema or {}).get("properties", {})
                and not execution_arguments.get("nas_name")
                and not execution_arguments.get("base_url")
            )
            resolved = default = self._default_url() if untargeted else None
            if self._needs_login(tool, arguments):
                resolved = await asyncio.to_thread(self._get_base_url, arguments)
                if risk is Risk.DESTRUCTIVE and resolved != target:
                    raise self._confirmation_error(name, "NAS resolution changed after approval; retry with an explicit target.")
                if untargeted and default and resolved != default:
                    raise RuntimeError("The NAS for this call was just removed; try again.")
            if untargeted and resolved:
                # The handler must not choose again: the portal may remove this
                # NAS meanwhile, and the next one would answer in its place.
                execution_arguments = {**execution_arguments, "base_url": resolved}
            result = await handler(execution_arguments)
        except asyncio.CancelledError:
            # Work already handed to a thread or to DSM may still take effect.
            self._record_audit(
                name, arguments, "cancelled", risk, started,
                extra={"call": call_id, "confirmation": confirmation},
            )
            raise
        except Exception as exc:
            self._record_audit(
                name, arguments, "error", risk, started,
                error=f"{type(exc).__name__}: {exc}",
                extra={"call": call_id, "confirmation": confirmation},
            )
            raise
        failure = self._returned_failure(result)
        self._record_audit(
            name, arguments, "error" if failure is not None else "ok", risk, started,
            error=json.dumps(redact(failure.get("error", failure))) if failure is not None else "",
            extra={"call": call_id, "confirmation": confirmation},
        )
        return result

    @staticmethod
    def _returned_failure(result: object) -> Optional[dict]:
        """Recognize the structured DSM failures returned by older handlers."""
        for block in result if isinstance(result, list) else []:
            text = getattr(block, "text", "")
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and payload.get("success") is False:
                return payload
        return None

    def _record_audit(
        self,
        name: str,
        arguments: dict,
        outcome: str,
        risk: Risk,
        started: Optional[float],
        *,
        error: str = "",
        extra: Optional[dict] = None,
    ) -> None:
        """Append one audit line. Never raises: see `AuditLog.record`.

        `started` is the `time.perf_counter()` reading the duration is measured
        from, or `None` for a refusal decided during validation, where there was
        nothing to time. Passing `0.0` here used to record the monotonic clock's
        absolute reading as the duration (issue #158); `None` records an
        unmeasured duration as null.

        `started` is taken after the confirmation round-trip, so a destructive
        call's duration covers its execution and not the wait for consent.
        """
        self.audit.record(
            tool=name,
            arguments=arguments or {},
            outcome=outcome,
            duration_ms=(
                (time.perf_counter() - started) * 1000 if started is not None else None
            ),
            risk=risk.value,
            error=error,
            extra=extra,
        )

    def _service_instance_dicts(self):
        """Canonical set of per-domain instance caches keyed by base_url.

        Returned as one tuple so session login/relogin/logout/cleanup all evict
        the same set; adding a new service means updating this one place.
        """
        return (
            self.filestation_instances,
            self.downloadstation_instances,
            self.health_instances,
            self.container_instances,
            self.nfs_instances,
            self.iscsi_instances,
            self.reverse_proxy_instances,
            self.usermgr_instances,
            self.update_instances,
            self.security_instances,
        )

    def _get_base_url(self, arguments: dict, *, allow_login: bool = True) -> str:
        """Get base URL from arguments or config.

        Accepts either:
          - base_url: a full URL like http://10.0.0.51:5000
          - nas_name: a key from settings.json like 'nas1', 'nas2'
        Falls back to `_default_url` if neither is provided.
        """
        # Try nas_name first
        nas_name = arguments.get("nas_name")
        if nas_name:
            base_url = self.nas_name_map.get(nas_name)
            # The mapping outlives the session: synology_logout drops the
            # session but leaves the name mapped. Returning the URL anyway
            # would bypass the on-demand login below and fail downstream with
            # "No active session", so lazy login would work exactly once per
            # process. When no login is permitted (logout) the URL is still the
            # right answer, and the caller reports the missing session itself.
            if base_url and (base_url in self.sessions or not allow_login):
                return base_url
            # nas_name_map is populated only by startup auto-login, so with
            # AUTO_LOGIN=false every nas_name call fails here and the only way
            # in is synology_login -- which takes the password as a tool
            # argument, so an MCP client writes it into its transcript. The
            # credentials are already configured, so log in from them on demand
            # and keep them inside the server.
            if allow_login:
                configured_name = nas_name if nas_name in config.nas_configs else None
                target_url = None
                if configured_name is not None:
                    target_url = config.get_synology_config(configured_name).get("base_url")
                elif not config.nas_configs and config.has_synology_credentials():
                    # Legacy single-NAS setups have no settings.json entries;
                    # _handle_list_nas surfaces them as "default" or the bare URL.
                    legacy_url = config.get_synology_config(None).get("base_url")
                    if nas_name in ("default", legacy_url):
                        target_url = legacy_url

                if target_url:
                    # Normalize so the configured value (which may carry a
                    # trailing slash) matches the stripped key under which
                    # _login_nas / _handle_login store sessions.
                    target_url = target_url.rstrip("/")
                    # File Station handlers resolve targets in worker threads.
                    # Serialize first use so concurrent calls cannot both log
                    # in and leave one cached client holding an overwritten SID.
                    with self._session_lock(target_url):
                        # The portal may have changed the account meanwhile.
                        current = config.get_synology_config(configured_name).get("base_url")
                        if str(current).rstrip("/") != target_url:
                            raise ValueError(f"NAS '{nas_name}' was just changed; try again")
                        # A session may already exist for this URL without the name
                        # being mapped -- synology_login establishes one but does
                        # not touch nas_name_map. Logging in again would overwrite
                        # the tracked SID and strand that first session, leaving it
                        # open on the NAS and unreachable by logout.
                        if target_url in self.sessions:
                            self.nas_name_map[nas_name] = target_url
                            return target_url
                        return self._login_on_demand(configured_name, target_url)
            raise Exception(
                f"NAS '{nas_name}' not found. Available: {list(self.nas_name_map.keys())}"
            )

        # Try explicit base_url
        base_url = arguments.get("base_url")
        if base_url:
            return base_url.rstrip("/")

        default = self._default_url()
        if default and (default in self.sessions or not allow_login):
            return default
        names = self._configured_nas_names()
        if default and names:
            # It may have been down when the server started.
            try:
                return self._get_base_url({"nas_name": names[0]})
            except Exception as exc:
                if len(names) == 1:
                    raise
                raise RuntimeError(
                    f"{exc} Calls without nas_name use {names[0]}; "
                    f"pass nas_name for another NAS ({', '.join(names[1:])})."
                ) from exc

        raise Exception("No nas_name or base_url provided and no active sessions.")

    def _validate_url(self, url: str) -> bool:
        """Validate URL format and scheme.

        Args:
            url: URL to validate

        Returns:
            True if URL is valid, False otherwise
        """
        from urllib.parse import urlparse

        try:
            result = urlparse(url)
            return bool(result.scheme in ("http", "https") and result.netloc)
        except Exception:
            return False

    def _resync_session_after_relogin(
        self, base_url: str, session_id: Optional[str], syno_token: Optional[str]
    ) -> None:
        """Resync cached session state after a transparent relogin (DSM 119 recovery).

        SynologyAuth invokes this once it re-authenticates an expired session.
        Without it, self.sessions / self.syno_tokens keep the dead SID — so logout
        would target the expired session (leaking the new one) and lazily-created
        subsystems would start with a stale SID. Mirrors the post-login bookkeeping.
        """
        if not session_id:
            return
        self.sessions[base_url] = session_id
        if syno_token:
            self.syno_tokens[base_url] = syno_token
        else:
            self.syno_tokens.pop(base_url, None)
        # Drop cached service instances so they rebuild with the refreshed session.
        for inst_dict in self._service_instance_dicts():
            inst_dict.pop(base_url, None)

    async def _handle_login(self, arguments: dict) -> list[types.TextContent]:
        """Handle Synology login."""
        base_url = arguments["base_url"].rstrip("/")
        username = arguments["username"]
        password = arguments["password"]
        # Both 2FA fields are optional. When both are supplied, `device_id`
        # wins (DSM won't ask for OTP on a trusted device). When neither is
        # supplied, behavior matches pre-2FA support.
        otp_code = arguments.get("otp_code")
        device_id = arguments.get("device_id")

        # Validate base_url format
        if not self._validate_url(base_url):
            return [
                types.TextContent(
                    type="text",
                    text=f"Invalid base_url format: {base_url}\n"
                    "URL must start with http:// or https:// and include a hostname",
                )
            ]

        # Create or get auth instance
        if base_url not in self.auth_instances:
            self.auth_instances[base_url] = SynologyAuth(base_url, verify_ssl=config.verify_ssl_for(base_url))

        auth = self.auth_instances[base_url]
        auth.on_relogin = self._resync_session_after_relogin

        # Perform login
        result = auth.login(username, password, otp_code=otp_code, device_id=device_id)

        # Store session if successful
        if result.get("success"):
            session_id = result["data"]["sid"]
            self.sessions[base_url] = session_id
            syno_token = result["data"].get("synotoken")
            if syno_token:
                self.syno_tokens[base_url] = syno_token
            else:
                self.syno_tokens.pop(base_url, None)

            # Drop cached service instances so they pick up the new session/token
            for inst_dict in self._service_instance_dicts():
                inst_dict.pop(base_url, None)

            # Report the outcome, NOT the credentials. `result` carries `sid`,
            # `synotoken` and (on a 2FA bootstrap) the long-lived `did` device
            # token; echoing it wrote all three into the MCP client's
            # conversation transcript, where they persist far longer than the
            # session does and travel wherever that transcript goes. The SID is
            # truncated the same way _handle_logout already truncates it --
            # enough to correlate with the server log, useless as a credential.
            #
            lines = [
                f"Successfully authenticated with {base_url}",
                f"Session {session_id[:10]}... established",
            ]

            # The trusted-device token is the ONE secret this tool still
            # prints, and only in the single case that cannot work without it:
            # the 2FA bootstrap, where the caller supplied an `otp_code` and
            # has no `device_id` yet. This tool's own description promises the
            # token back for exactly that call, and a legacy .env setup has no
            # other way to obtain it -- settings.json users get it persisted
            # for them by _login_nas.
            #
            # It is NOT printed on an ordinary login. DSM 7 returns the token
            # on every login, including for accounts with 2FA switched off
            # (verified on DSM 7.3.2-86009 Update 4), so printing it whenever DSM
            # sends one would drop a long-lived credential into the transcript
            # on every call -- reinstating most of the leak this is fixing.
            #
            # DSM names the field differently per API version, verified on
            # DSM 7.3.2-86009 Update 4 (SYNO.API.Auth maxVersion 7):
            #     v7 -> "device_id";  v6, v3 -> "did"
            # The bootstrap prefers v6, but falls through to v7 if v6 fails,
            # so both names are read.
            if otp_code and not device_id:
                token = result["data"].get("device_id") or result["data"].get("did")
                if token:
                    lines.append(
                        f"DSM issued a trusted-device token; store it as "
                        f"\"device_id\" for this NAS in settings.json to skip "
                        f"OTP next time: {token}"
                    )
            return [types.TextContent(type="text", text="\n".join(lines))]
        else:
            # Report the reason, not the request. The body carries a code the
            # caller can act on -- and nothing else worth reading -- so it is
            # passed through decoded rather than dumped. See
            # _login_failure_detail for why a non-numeric code keeps its message.
            return [
                types.TextContent(
                    type="text",
                    text=f"Authentication failed for {base_url}: "
                    f"{_login_failure_detail(result)}",
                )
            ]

    async def _handle_logout(self, arguments: dict) -> list[types.TextContent]:
        """Handle Synology logout."""
        # Never log in just to log out: that would create a DSM session purely
        # to tear it down, and can trip OTP failures, lockout counters and
        # login audit events on a NAS the user never meant to touch.
        base_url = self._get_base_url(arguments, allow_login=False)

        if base_url not in self.sessions:
            return [types.TextContent(type="text", text=f"No active session found for {base_url}")]

        session_id = self.sessions[base_url]
        auth = self.auth_instances[base_url]

        # Use the improved logout method
        result = auth.logout(session_id)

        # Handle the result and provide detailed feedback
        if result.get("success"):
            # Remove session and all cached service instances on successful logout
            del self.sessions[base_url]
            self.syno_tokens.pop(base_url, None)
            for inst_dict in self._service_instance_dicts():
                inst_dict.pop(base_url, None)

            return [
                types.TextContent(
                    type="text",
                    text=f"✅ Successfully logged out from {base_url}\n"
                    f"Session {session_id[:10]}... has been terminated",
                )
            ]
        else:
            error_info = result.get("error", {})
            error_code = error_info.get("code", "unknown")
            error_msg = error_info.get("message", "Unknown error")

            # Handle expected session expiration gracefully
            if str(error_code) in {"105", "106", "no_session"}:
                # Still clean up local session data
                del self.sessions[base_url]
                self.syno_tokens.pop(base_url, None)
                for inst_dict in self._service_instance_dicts():
                    inst_dict.pop(base_url, None)

                return [
                    types.TextContent(
                        type="text",
                        text=f"⚠️ Session for {base_url} was already expired or invalid\n"
                        f"Local session data has been cleaned up\n"
                        f"Details: {error_code} - {error_msg}",
                    )
                ]
            else:
                return [
                    types.TextContent(
                        type="text",
                        text=f"❌ Logout failed for {base_url}\n"
                        f"Error: {error_code} - {error_msg}\n"
                        f"Full response: {json.dumps(result, indent=2)}",
                    )
                ]

    async def _handle_status(self, arguments: dict) -> list[types.TextContent]:
        """Handle status check."""
        status_info = []

        # Show configuration status
        client = current_client.get()
        if client is not None and client.nas is not None:
            return self._limited_status(client)
        nas_names = config.get_nas_names()
        if nas_names:
            status_info.append(f"✓ Configured NAS units: {', '.join(nas_names)}")
        elif config.has_synology_credentials():
            status_info.append(f"✓ Configuration: {config.synology_url}")
        else:
            status_info.append("⚠ No Synology credentials configured")
        status_info.append(f"✓ Auto-login: {'enabled' if config.auto_login else 'disabled'}")

        # Show active sessions with NAS names
        if self.sessions:
            # Build reverse map: base_url -> nas_name
            url_to_name = {v: k for k, v in self.nas_name_map.items()}
            status_info.append(f"\nActive sessions ({len(self.sessions)}):")
            for base_url, session_id in self.sessions.items():
                name = url_to_name.get(base_url, "?")
                status_info.append(f"• {name} ({base_url}): session {session_id[:10]}...")

            # Show service instances
            if self.filestation_instances:
                status_info.append(f"\nFileStation instances: {len(self.filestation_instances)}")
            if self.downloadstation_instances:
                status_info.append(
                    f"DownloadStation instances: {len(self.downloadstation_instances)}"
                )
        else:
            status_info.append("\nNo active Synology sessions")

        return [types.TextContent(type="text", text="\n".join(status_info))]

    def _limited_status(self, client: Client) -> list[types.TextContent]:
        """Status for a key limited to some NAS units; says nothing about others."""
        lines = []
        for name in self._configured_nas_names():
            if name in (client.nas or ()):
                url = str(config.get_synology_config(name)["base_url"]).rstrip("/")
                state = "connected" if url in self.sessions else "not connected"
                lines.append(f"• {name} ({url}): {state}")
        text = "\n".join(lines) or "None of the NAS units this API key may use is configured"
        return [types.TextContent(type="text", text=text)]

    async def _handle_list_nas(self, arguments: dict) -> list[types.TextContent]:
        """Handle listing configured NAS units from settings.json."""
        nas_list = []

        # Get NAS names from config
        nas_names = config.get_nas_names()
        client = current_client.get()
        if client is not None and client.nas is not None:
            nas_names = [name for name in self._configured_nas_names() if name in client.nas]
            if not nas_names:
                return [types.TextContent(type="text", text="[]")]

        if not nas_names:
            # Fall back to .env if no settings.json
            if config.synology_url:
                nas_list.append(
                    {
                        "nas_name": "default",
                        "base_url": config.synology_url,
                        "username": config.synology_username,
                        "note": "From .env (single NAS)",
                    }
                )
                nas_list.append(
                    {
                        "message": "No multi-NAS configured. Add credentials to settings.json under ~/.config/synology-mcp/ (or $XDG_CONFIG_HOME/synology-mcp/) for multi-NAS support."
                    }
                )
            else:
                nas_list.append(
                    {
                        "message": "No NAS configured. Set up credentials in .env or settings.json under ~/.config/synology-mcp/ (or $XDG_CONFIG_HOME/synology-mcp/)"
                    }
                )
        else:
            # List each NAS from settings.json
            for nas_name in nas_names:
                nas_cfg = config.get_synology_config(nas_name)
                url = nas_cfg.get("base_url", "unknown")
                username = nas_cfg.get("username", "unknown")
                note = nas_cfg.get("note", "")

                # Check if connected
                connected = url in self.sessions

                nas_info = {
                    "nas_name": nas_name,
                    "base_url": url,
                    "username": username,
                    "connected": connected,
                }
                if note:
                    nas_info["note"] = note
                nas_list.append(nas_info)

        return [types.TextContent(type="text", text=json.dumps(nas_list, indent=2))]

    async def _handle_list_shares(self, arguments: dict) -> list[types.TextContent]:
        """Handle listing shares."""
        _, filestation = await self._filestation_for(arguments)

        shares = await asyncio.to_thread(filestation.list_shares)

        return [types.TextContent(type="text", text=json.dumps(shares, indent=2))]

    async def _handle_list_directory(self, arguments: dict) -> list[types.TextContent]:
        """Handle listing directory contents."""
        path = arguments["path"]

        _, filestation = await self._filestation_for(arguments)
        files = await asyncio.to_thread(filestation.list_directory, path)

        return [types.TextContent(type="text", text=json.dumps(files, indent=2))]

    async def _handle_get_file_info(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting file information."""
        path = arguments["path"]

        _, filestation = await self._filestation_for(arguments)
        info = await asyncio.to_thread(filestation.get_file_info, path)

        return [types.TextContent(type="text", text=json.dumps(info, indent=2))]

    async def _handle_search_files(self, arguments: dict) -> list[types.TextContent]:
        """Handle searching files."""
        path = arguments["path"]
        pattern = arguments["pattern"]

        _, filestation = await self._filestation_for(arguments)
        results = await asyncio.to_thread(filestation.search_files, path, pattern)

        return [types.TextContent(type="text", text=json.dumps(results, indent=2))]

    async def _handle_get_file_content(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting file content."""
        path = arguments["path"]
        encoding = arguments.get("encoding", "text")
        max_bytes = arguments.get("max_bytes", SynologyFileStation.DEFAULT_MAX_BYTES)

        _, filestation = await self._filestation_for(arguments)
        content = await asyncio.to_thread(
            filestation.get_file_content, path, encoding, max_bytes
        )

        if isinstance(content, dict):
            content = json.dumps(content, indent=2)

        return [types.TextContent(type="text", text=content)]

    async def _handle_rename_file(self, arguments: dict) -> list[types.TextContent]:
        """Handle renaming a file or directory."""
        new_name = arguments["new_name"]

        base_url = await self._base_url_for(arguments)
        path = self._admit_write_args("rename_file", arguments, base_url)["path"]
        _, filestation = await self._filestation_for(arguments, base_url)
        result = await asyncio.to_thread(filestation.rename_file, path, new_name)

        return [
            types.TextContent(type="text", text=f"Rename result: {json.dumps(result, indent=2)}")
        ]

    async def _handle_move_file(self, arguments: dict) -> list[types.TextContent]:
        """Handle moving a file or directory."""
        overwrite = arguments.get("overwrite", False)  # Default to False if not provided

        base_url = await self._base_url_for(arguments)
        admitted = self._admit_write_args("move_file", arguments, base_url)
        source_path = admitted["source_path"]
        destination_path = admitted["destination_path"]
        _, filestation = await self._filestation_for(arguments, base_url)
        result = await asyncio.to_thread(
            filestation.move_file, source_path, destination_path, overwrite
        )

        return [types.TextContent(type="text", text=f"Move result: {json.dumps(result, indent=2)}")]

    async def _handle_copy_file(self, arguments: dict) -> list[types.TextContent]:
        """Handle a verified, server-side copy of one regular file."""
        source_path = arguments["source_path"]
        overwrite = arguments.get("overwrite", False)

        base_url = await self._base_url_for(arguments)
        destination_folder = self._admit_write_args(
            "copy_file", arguments, base_url
        )["destination_folder"]
        _, filestation = await self._filestation_for(arguments, base_url)
        result = await asyncio.to_thread(
            filestation.copy_file, source_path, destination_folder, overwrite
        )

        return [types.TextContent(type="text", text=f"Copy result: {json.dumps(result, indent=2)}")]

    async def _handle_create_file(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating a new file with specified content on the Synology NAS."""
        content = arguments.get("content", "")
        overwrite = arguments.get("overwrite", False)
        encoding = arguments.get("encoding", "text")

        base_url = await self._base_url_for(arguments)
        path = self._admit_write_args("create_file", arguments, base_url)["path"]
        _, filestation = await self._filestation_for(arguments, base_url)
        result = await asyncio.to_thread(
            filestation.create_file, path, content, overwrite, encoding
        )

        return [
            types.TextContent(
                type="text", text=f"Create file result: {json.dumps(result, indent=2)}"
            )
        ]

    async def _handle_upload_file(self, arguments: dict) -> list[types.TextContent]:
        """Stream one file from the server's upload directory to the NAS."""
        base_url = await self._base_url_for(arguments)
        path = self._admit_write_args("upload_file", arguments, base_url)["path"]
        _, filestation = await self._filestation_for(arguments, base_url)

        cancelled = threading.Event()

        def upload() -> dict:
            with open_upload_source(config.upload_dir, arguments["source"]) as source:
                return filestation.upload_file(source, path, cancelled.is_set)

        # A client that gave up waiting may retry while its first call still sends.
        # Normalized as it will be sent: one name can be spelled in several ways.
        target = (base_url, filestation._format_path(path))
        if target in self._uploads:
            raise ValueError(f"An upload to {path} is already running")
        self._uploads.add(target)
        future = self._upload_pool.submit(upload)
        # Not `finally`: a cancelled call returns before its thread has stopped.
        future.add_done_callback(lambda _: self._uploads.discard(target))
        try:
            result = await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            cancelled.set()
            raise

        return [
            types.TextContent(type="text", text=f"Upload result: {json.dumps(result, indent=2)}")
        ]

    async def _handle_create_directory(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating a new directory on the Synology NAS."""
        name = arguments["name"]
        force_parent = arguments.get("force_parent", False)

        base_url = await self._base_url_for(arguments)
        folder_path = self._admit_write_args(
            "create_directory", arguments, base_url
        )["folder_path"]
        _, filestation = await self._filestation_for(arguments, base_url)
        result = await asyncio.to_thread(
            filestation.create_directory, folder_path, name, force_parent
        )

        return [
            types.TextContent(
                type="text", text=f"Create directory result: {json.dumps(result, indent=2)}"
            )
        ]

    async def _handle_delete(self, arguments: dict) -> list[types.TextContent]:
        """Delete a file or directory, preferring the share's trash."""
        try:
            path = validate_delete_path(arguments["path"])
        except ValueError as exc:
            raise tool_failure("invalid_delete_path", str(exc)) from exc
        base_url = await self._base_url_for(arguments)
        try:
            path = ensure_within_roots(
                path, config.file_station_write_paths_for(base_url)
            )
        except PathOutsideRootsError as exc:
            raise self._write_error("path_outside_roots", exc) from exc
        _, filestation = await self._filestation_for(arguments, base_url)
        policy = TrashPolicy(config.trash_mode, config.trash_dir)
        if policy.mode not in {"auto", "always", "never"}:
            raise tool_failure(
                "invalid_trash_policy", "MCP_TRASH must be auto, always, or never"
            )
        try:
            trash_root = trash_root_for(path, policy)
        except TrashUnavailableError:
            trash_root = None
        if trash_root and (path == trash_root or path.startswith(trash_root + "/")):
            # Falling through to the hard delete would erase every recovery
            # entry; a purge needs its own explicit operation.
            raise tool_failure(
                "trash_root_delete",
                f"Refused: {path} is inside the trash ({trash_root}). "
                "Trash purging is not exposed as a delete path.",
            )

        placement: dict = {"soft_delete": False}
        if policy.enabled:
            try:
                placement = await asyncio.to_thread(soft_delete, filestation, path, policy)
            except TrashUnavailableError as exc:
                if policy.required:
                    raise ToolFailureError(
                        {
                            "success": False,
                            "error": {
                                "code": "trash_unavailable",
                                "message": (
                                    f"Refused '{path}': MCP_TRASH=always and the share "
                                    f"cannot host a trash folder ({exc})."
                                ),
                            },
                        }
                    ) from exc
                logger.warning("trash unavailable for %s; deleting permanently: %s", path, exc)
            except TrashVerificationError as exc:
                # A move was attempted and cannot be accounted for. Never fall
                # through to a hard delete: the data may already be in the trash.
                raise ToolFailureError(
                    {
                        "success": False,
                        "error": {"code": "trash_verification_failed", "message": str(exc)},
                    }
                ) from exc

        if not placement.get("soft_delete"):
            placement = {
                "soft_delete": False,
                "delete_result": await asyncio.to_thread(filestation.delete, path),
            }

        self.audit.record(
            tool="delete",
            arguments={"path": path},
            outcome="soft" if placement.get("soft_delete") else "hard",
            duration_ms=None,
            risk=Risk.DESTRUCTIVE.value,
            event="delete_placement",
            extra={
                "trash_path": placement.get("trash_path"),
                "trash_root": placement.get("trash_root"),
            },
        )
        return [
            types.TextContent(
                type="text", text=f"Delete result: {json.dumps(placement, indent=2)}"
            )
        ]

    async def _handle_ds_get_info(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting Download Station information and settings."""
        base_url = self._get_base_url(arguments)
        downloadstation = self._get_downloadstation(base_url)

        info = downloadstation.get_info()

        return [types.TextContent(type="text", text=json.dumps(info, indent=2))]

    async def _handle_ds_list_tasks(self, arguments: dict) -> list[types.TextContent]:
        """Handle listing all download tasks in Download Station."""
        base_url = self._get_base_url(arguments)
        downloadstation = self._get_downloadstation(base_url)

        tasks = downloadstation.list_tasks()

        return [types.TextContent(type="text", text=json.dumps(tasks, indent=2))]

    async def _handle_ds_create_task(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating a new download task from URL or magnet link."""
        base_url = self._get_base_url(arguments)
        uri = arguments["uri"]
        destination = arguments.get("destination")
        username = arguments.get("username")
        password = arguments.get("password")

        downloadstation = self._get_downloadstation(base_url)
        result = await asyncio.to_thread(
            downloadstation.create_task, uri, destination, username, password
        )

        return [
            types.TextContent(
                type="text", text=f"Create task result: {json.dumps(result, indent=2)}"
            )
        ]

    async def _handle_ds_pause_tasks(self, arguments: dict) -> list[types.TextContent]:
        """Handle pausing one or more download tasks."""
        base_url = self._get_base_url(arguments)
        task_ids = arguments["task_ids"]

        downloadstation = self._get_downloadstation(base_url)
        result = downloadstation.pause_tasks(task_ids)

        return [
            types.TextContent(
                type="text", text=f"Pause tasks result: {json.dumps(result, indent=2)}"
            )
        ]

    async def _handle_ds_resume_tasks(self, arguments: dict) -> list[types.TextContent]:
        """Handle resuming one or more paused download tasks."""
        base_url = self._get_base_url(arguments)
        task_ids = arguments["task_ids"]

        downloadstation = self._get_downloadstation(base_url)
        result = downloadstation.resume_tasks(task_ids)

        return [
            types.TextContent(
                type="text", text=f"Resume tasks result: {json.dumps(result, indent=2)}"
            )
        ]

    async def _handle_ds_delete_tasks(self, arguments: dict) -> list[types.TextContent]:
        """Handle deleting one or more download tasks."""
        base_url = self._get_base_url(arguments)
        task_ids = arguments["task_ids"]
        force_complete = arguments.get("force_complete", False)

        downloadstation = self._get_downloadstation(base_url)
        result = downloadstation.delete_tasks(task_ids, force_complete)

        return [
            types.TextContent(
                type="text", text=f"Delete tasks result: {json.dumps(result, indent=2)}"
            )
        ]

    async def _handle_ds_get_statistics(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting Download Station download/upload statistics."""
        base_url = self._get_base_url(arguments)
        downloadstation = self._get_downloadstation(base_url)

        statistics = downloadstation.get_statistics()

        return [types.TextContent(type="text", text=json.dumps(statistics, indent=2))]

    async def _handle_ds_list_downloaded_files(self, arguments: dict) -> list[types.TextContent]:
        """Handle listing files in the download destination."""
        base_url = self._get_base_url(arguments)
        destination = arguments.get("destination")
        downloadstation = self._get_downloadstation(base_url)

        files = downloadstation.list_downloaded_files(destination)

        return [types.TextContent(type="text", text=json.dumps(files, indent=2))]

    # ------------------------------------------------------------------
    # Health monitoring handlers
    # ------------------------------------------------------------------

    async def _handle_health_call(
        self, arguments: dict, method_name: str
    ) -> list[types.TextContent]:
        """Generic handler for health monitoring calls."""
        base_url = self._get_base_url(arguments)
        health = self._get_health(base_url)
        result = getattr(health, method_name)()
        return self._emit_or_raise(result)

    async def _handle_update_call(
        self, arguments: dict, method_name: str
    ) -> list[types.TextContent]:
        """Generic handler for read-only update calls."""
        base_url = await self._resolve_base_url(arguments)
        update = self._get_update(base_url)
        return self._emit_or_raise(await asyncio.to_thread(getattr(update, method_name)))

    async def _handle_security_posture(self, arguments: dict) -> list[types.TextContent]:
        """Read-only security posture."""
        base_url = await self._resolve_base_url(arguments)
        security = self._get_security(base_url)
        return self._emit_or_raise(await asyncio.to_thread(security.posture))

    async def _handle_terminal_set(self, arguments: dict) -> list[types.TextContent]:
        """Telnet/SSH on or off. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed("Changing Telnet/SSH")
        changes = {k: arguments[k] for k in ("enable_telnet", "enable_ssh") if k in arguments}
        if not changes or not all(isinstance(v, bool) for v in changes.values()):
            raise tool_failure("invalid_argument", "Give enable_telnet and/or enable_ssh as booleans.")
        base_url = await self._resolve_base_url(arguments)
        security = self._get_security(base_url)
        return self._emit_or_raise(await asyncio.to_thread(security.set_terminal, **changes))

    async def _handle_autoblock_set(self, arguments: dict) -> list[types.TextContent]:
        """Auto-block settings. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed("Changing auto-block")
        changes = {k: arguments[k] for k in ("enable", "attempts", "within_minutes", "expire_days") if k in arguments}
        if not changes:
            raise tool_failure("invalid_argument", "Nothing to change.")
        if "enable" in changes and not isinstance(changes["enable"], bool):
            raise tool_failure("invalid_argument", "enable must be a boolean.")
        base_url = await self._resolve_base_url(arguments)
        security = self._get_security(base_url)
        return self._emit_or_raise(await asyncio.to_thread(security.set_auto_block, **changes))

    async def _handle_allow_list(self, arguments: dict, method_name: str) -> list[types.TextContent]:
        """Add to or remove from the auto-block allow list. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed("Changing the auto-block allow list")
        entries = arguments.get("entries")
        if not isinstance(entries, list) or not entries or not all(isinstance(e, str) and e.strip() for e in entries):
            raise tool_failure("invalid_argument", "entries must be a non-empty list of strings.")
        base_url = await self._resolve_base_url(arguments)
        security = self._get_security(base_url)
        return self._emit_or_raise(await asyncio.to_thread(getattr(security, method_name), [e.strip() for e in entries]))

    async def _handle_https_redirect_set(self, arguments: dict) -> list[types.TextContent]:
        """DSM's HTTP-to-HTTPS redirect. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed("Changing DSM's HTTPS redirect")
        if not isinstance(arguments.get("enable"), bool):
            raise tool_failure("invalid_argument", "enable must be a boolean.")
        base_url = await self._resolve_base_url(arguments)
        security = self._get_security(base_url)
        return self._emit_or_raise(await asyncio.to_thread(security.set_https_redirect, arguments["enable"]))

    async def _handle_dsm_update_download(self, arguments: dict) -> list[types.TextContent]:
        """Start the DSM update download. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed("Downloading the DSM update")
        base_url = await self._resolve_base_url(arguments)
        update = self._get_update(base_url)
        return self._emit_or_raise(await asyncio.to_thread(update.dsm_update_download))

    async def _handle_dsm_update_install(self, arguments: dict) -> list[types.TextContent]:
        """Pre-check, and with confirm=true install, the downloaded DSM update.

        Without confirm the call is a dry run of DSM's own pre-install checks,
        which change nothing, so it is not refused.
        """
        base_url = await self._resolve_base_url(arguments)
        update = self._get_update(base_url)
        if not self._is_confirmed(arguments):
            result = await asyncio.to_thread(update.dsm_update_precheck)
            if result.get("success"):
                result["installed"] = False
                if result.get("blockers"):
                    result["note"] = (
                        "Checks only, and DSM's pre-install checks report blockers (see above); "
                        "installing would be refused."
                    )
                else:
                    needed = ["confirm=true"]
                    if result.get("warnings"):
                        needed.append("accept_warnings=true (warnings above)")
                    if result.get("eula_required"):
                        needed.append("accept_eula=true (terms above)")
                    result["note"] = (
                        "Checks only. No blockers were reported; re-issue with "
                        + " and ".join(needed)
                        + " to install."
                    )
            return self._emit_or_raise(result)
        return self._emit_or_raise(
            await asyncio.to_thread(
                update.dsm_update_install,
                accept_warnings=arguments.get("accept_warnings") is True,
                accept_eula=arguments.get("accept_eula") is True,
            )
        )

    async def _handle_disk_smart(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting SMART info for a specific disk."""
        base_url = self._get_base_url(arguments)
        disk_id = arguments["disk_id"]
        health = self._get_health(base_url)
        result = health.disk_smart_info(disk_id)
        return self._emit_or_raise(result)

    async def _resolve_base_url(self, arguments: dict) -> str:
        """Resolve the target NAS without ever logging in on the event loop.

        `_get_base_url` performs a lazy DSM login when a configured nas_name has
        no session yet, and that login is a synchronous HTTP round trip. Called
        straight from an `async def` handler it runs ON the loop, so the server
        answers nothing at all until DSM replies -- the same defect the
        `asyncio.to_thread` calls below fix, one step earlier in the same
        handler, and not covered by them because it happens first.

        The login is therefore offloaded, and serialised per NAS. Offloading
        alone would be worse than the bug: two handlers arriving together with
        no session would both miss it and both log in, and the second would
        overwrite the first's SID and strand that session open on the NAS --
        exactly what the existing guard inside `_get_base_url` exists to
        prevent. The lock closes that window, and the state it protects is
        mutated on the worker thread only while the lock is held.
        """
        # Fast path: a session already exists, so no network call is possible
        # and there is nothing to offload or serialise.
        try:
            return self._get_base_url(arguments, allow_login=False)
        except Exception:
            pass

        # The key comes from caller-supplied arguments, so it is NOT a trusted
        # set: a caller naming a different nas_name each time would grow this
        # dict without bound, and every one of those names fails to resolve.
        # A lock is therefore kept only for a key that actually resolved.
        key = arguments.get("nas_name") or arguments.get("base_url") or "\x00default"
        lock = self._login_locks.get(key)
        created = lock is None
        if lock is None:
            lock = asyncio.Lock()
            self._login_locks[key] = lock

        resolved = False
        try:
            async with lock:
                # Re-check: another handler may have logged in while we waited.
                try:
                    return self._get_base_url(arguments, allow_login=False)
                except Exception:
                    pass
                base_url = await self._base_url_for(arguments)
                resolved = True
                return base_url
        finally:
            # Drop a lock this call created for a key that did not resolve.
            # `lock.locked()` is the test for "somebody else is still using it":
            # a coroutine queued behind us has acquired it by the time this
            # runs, and removing it then would let a third caller build a
            # SECOND lock for the same key and log in concurrently -- which is
            # the bug this lock exists to prevent.
            if (
                created
                and not resolved
                and not lock.locked()
                and self._login_locks.get(key) is lock
            ):
                del self._login_locks[key]

    async def _handle_iscsi_call(
        self, arguments: dict, method_name: str
    ) -> list[types.TextContent]:
        """Generic handler for no-argument SAN Manager calls."""
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        return self._emit_or_raise(await asyncio.to_thread(getattr(iscsi, method_name)))

    @staticmethod
    def _is_confirmed(arguments: dict) -> bool:
        """True only for a real boolean true.

        Not `arguments.get("confirm")`: the JSON string "false" is truthy in
        Python, and nothing between the caller and here validates an argument
        against the tool's declared schema. A client that stringifies its
        booleans would have had every destructive guard wave it through while
        appearing to decline.
        """
        return arguments.get("confirm") is True

    @staticmethod
    def _refuse_unconfirmed(action: str) -> "ToolFailureError":
        """The refusal for a confirm-gated tool called without confirm=true.

        Raised, not returned: a refusal delivered as ordinary content leaves the
        protocol's error flag false, so a caller that checks isError rather than
        parsing the body reads "did not happen" as "done".
        """
        return ToolFailureError(
            {
                "success": False,
                "error": {
                    "code": "confirmation_required",
                    "message": (
                        f"{action} was not performed: this tool requires "
                        "confirm=true. Re-issue the call with confirm=true if "
                        "that is intended."
                    ),
                },
            }
        )

    @staticmethod
    def _emit_or_raise(result: dict) -> list[types.TextContent]:
        """Render a tool result, raising when the operation did not succeed.

        The structured body is kept either way; raising is only how the MCP
        layer is told to set isError. Every module method returns a dict; a
        non-dict here is a broken module contract, and calling `.get` on it
        raises into the generic error path (isError) rather than rendering
        `null` as a success.
        """
        if result.get("success") is False:
            raise ToolFailureError(result)
        return [types.TextContent(type="text", text=json.dumps(result, indent=2))]

    async def _handle_lun_get(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting details for a single iSCSI LUN."""
        base_url = await self._resolve_base_url(arguments)
        name = arguments["name"]
        iscsi = self._get_iscsi(base_url)
        return self._emit_or_raise(await asyncio.to_thread(iscsi.lun_get, name))

    async def _handle_lun_create(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating an iSCSI LUN."""
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        result = await asyncio.to_thread(
            iscsi.lun_create,
            name=arguments["name"],
            location=arguments["location"],
            size=arguments["size"],
            lun_type=arguments.get("type", "thin"),
            description=arguments.get("description"),
        )
        return self._emit_or_raise(result)

    async def _handle_lun_delete(self, arguments: dict) -> list[types.TextContent]:
        """Handle deleting an iSCSI LUN. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed(f"Deleting LUN {arguments.get('uuid')!r}")
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        return self._emit_or_raise(await asyncio.to_thread(iscsi.lun_delete, arguments["uuid"]))

    async def _handle_target_get(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting a single iSCSI target."""
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        return self._emit_or_raise(
            await asyncio.to_thread(iscsi.target_get, arguments["target_id"])
        )

    async def _handle_target_create(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating an iSCSI target.

        A credential under a name this tool does not declare -- `user`,
        `chapUser`, `auth_type` -- is refused by _dispatch_tool before this
        runs. Enumerating misspellings was the first attempt and could not work:
        the next name nobody listed would still be dropped in silence, and a
        dropped credential here produces a target with no authentication.
        """
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        result = await asyncio.to_thread(
            iscsi.target_create,
            name=arguments["name"],
            iqn=arguments.get("iqn"),
            chap_user=arguments.get("chap_user"),
            chap_password=arguments.get("chap_password"),
            max_sessions=arguments.get("max_sessions", 0),
        )
        return self._emit_or_raise(result)

    async def _handle_target_delete(self, arguments: dict) -> list[types.TextContent]:
        """Handle deleting an iSCSI target. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed(f"Deleting target {arguments.get('target_id')!r}")
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        return self._emit_or_raise(
            await asyncio.to_thread(iscsi.target_delete, arguments["target_id"])
        )

    async def _handle_target_map_lun(self, arguments: dict) -> list[types.TextContent]:
        """Handle mapping LUNs to an iSCSI target."""
        return await self._map_luns(arguments, unmap=False)

    async def _handle_target_unmap_lun(self, arguments: dict) -> list[types.TextContent]:
        """Handle unmapping LUNs from an iSCSI target. Refuses without confirm=true.

        Unmapping is not a read: it takes storage away from any initiator using
        it right now, which is the same consequence that makes deleting a target
        destructive. It is gated the same way.
        """
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed(
                f"Unmapping {len(arguments.get('lun_uuids') or [])} LUN(s) from target "
                f"{arguments.get('target_id')!r}"
            )
        return await self._map_luns(arguments, unmap=True)

    async def _map_luns(self, arguments: dict, *, unmap: bool) -> list[types.TextContent]:
        """Map or unmap LUNs against one target.

        DSM maps from the LUN side (SYNO.Core.ISCSI.LUN/map_target takes one
        uuid and a list of target_ids), so a request naming several LUNs is one
        call per LUN. Each result is reported separately rather than collapsed
        into a single boolean, so a partial failure names the LUN that failed.

        The calls stay SEQUENTIAL -- they mutate one target's mapping table, and
        issuing them together invites DSM to interleave them -- but each is
        offloaded, so N LUNs no longer hold the event loop for N round trips.
        """
        target_id = arguments["target_id"]
        # Shape is checked before a session is resolved, so a malformed request
        # is refused on its arguments alone. Truthiness is not enough: a dict
        # iterates over its KEYS, so {"<real-uuid>": false} would map that LUN
        # while discarding the value meant to prevent it, and a bare string
        # iterates character by character.
        try:
            lun_uuids = _uuid_list(arguments["lun_uuids"], "lun_uuids")
        except ValueError as exc:
            raise tool_failure("invalid_argument", str(exc))
        if not lun_uuids:
            # all([]) is True, so this would otherwise touch the NAS not at all
            # and report success.
            raise ToolFailureError(
                {
                    "success": False,
                    "error": {
                        "code": "empty_selection",
                        "message": (
                            "lun_uuids was empty, so nothing was changed. "
                            "Name at least one LUN."
                        ),
                    },
                }
            )
        base_url = await self._resolve_base_url(arguments)
        iscsi = self._get_iscsi(base_url)
        results = []
        for uuid in lun_uuids:
            call = iscsi.lun_unmap_targets if unmap else iscsi.lun_map_targets
            outcome = await asyncio.to_thread(call, uuid, [target_id])
            results.append({"lun_uuid": uuid, **outcome})
        payload = {
            "success": all(r.get("success") for r in results),
            "data": {"target_id": target_id, "results": results},
        }
        # A partial failure keeps every per-LUN result AND sets isError, so a
        # caller reading the protocol flag and one parsing the body agree.
        return self._emit_or_raise(payload)

    async def _handle_system_log(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting system log entries."""
        base_url = self._get_base_url(arguments)
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", 50)
        health = self._get_health(base_url)
        result = health.system_log(offset=offset, limit=limit)
        return self._emit_or_raise(result)

    # ------------------------------------------------------------------
    # NFS management handlers
    # ------------------------------------------------------------------

    async def _handle_nfs_call(self, arguments: dict, method_name: str) -> list[types.TextContent]:
        """Generic handler for NFS calls."""
        base_url = self._get_base_url(arguments)
        nfs = self._get_nfs(base_url)
        result = getattr(nfs, method_name)()
        return self._emit_or_raise(result)

    async def _handle_nfs_enable(self, arguments: dict) -> list[types.TextContent]:
        """Handle enabling/disabling NFS service."""
        base_url = self._get_base_url(arguments)
        enable = arguments.get("enable", True)
        nfs_v4 = arguments.get("nfs_v4", False)
        nfs = self._get_nfs(base_url)
        result = nfs.nfs_enable(enable=enable, nfs_v4=nfs_v4)
        return self._emit_or_raise(result)

    async def _handle_nfs_set_permission(self, arguments: dict) -> list[types.TextContent]:
        """Handle setting NFS permissions on a share."""
        base_url = self._get_base_url(arguments)
        nfs = self._get_nfs(base_url)
        result = await asyncio.to_thread(
            nfs.set_nfs_permission,
            share_name=arguments["share_name"],
            client_ip=arguments["client_ip"],
            privilege=arguments.get("privilege", "readwrite"),
            squash=arguments.get("squash", "root_squash"),
            security=arguments.get("security", "sys"),
        )
        return self._emit_or_raise(result)

    async def _handle_create_share(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating a new shared folder."""
        # Both flags are fixed at creation, so a malformed value must not reach DSM:
        # nothing validates arguments against the schema before this handler.
        flags = {}
        for key, default in (("enable_share_cow", True), ("enable_share_compress", False)):
            value = arguments.get(key, default)
            if not isinstance(value, bool):
                raise tool_failure("invalid_argument", f"{key} must be a boolean (true or false).")
            flags[key] = value
        if flags["enable_share_compress"] and not flags["enable_share_cow"]:
            raise tool_failure(
                "invalid_argument",
                "enable_share_compress needs enable_share_cow: DSM cannot compress a No_COW share.",
            )
        base_url = self._get_base_url(arguments)
        nfs = self._get_nfs(base_url)
        result = nfs.create_share(
            name=arguments["share_name"],
            vol_path=arguments["vol_path"],
            desc=arguments.get("description", ""),
            enable_recycle_bin=arguments.get("enable_recycle_bin", True),
            recycle_bin_admin_only=arguments.get("recycle_bin_admin_only", True),
            **flags,
        )
        return self._emit_or_raise(result)

    # ------------------------------------------------------------------
    # Login Portal reverse proxy handlers
    # ------------------------------------------------------------------

    _REVERSE_PROXY_FIELDS = (
        "description", "source_protocol", "source_hostname", "source_port",
        "destination_protocol", "destination_hostname", "destination_port",
        "hsts", "websocket", "custom_headers", "access_control_profile",
        "proxy_connect_timeout", "proxy_read_timeout", "proxy_send_timeout",
    )

    async def _handle_reverse_proxy_call(
        self, arguments: dict, method_name: str
    ) -> list[types.TextContent]:
        """Generic handler for no-argument reverse proxy reads."""
        base_url = await self._resolve_base_url(arguments)
        proxy = self._get_reverse_proxy(base_url)
        return self._emit_or_raise(await asyncio.to_thread(getattr(proxy, method_name)))

    async def _handle_reverse_proxy_get(self, arguments: dict) -> list[types.TextContent]:
        """Handle getting one reverse proxy entry."""
        base_url = await self._resolve_base_url(arguments)
        proxy = self._get_reverse_proxy(base_url)
        return self._emit_or_raise(
            await asyncio.to_thread(proxy.get_entry, arguments["uuid_or_description"])
        )

    async def _handle_reverse_proxy_create(self, arguments: dict) -> list[types.TextContent]:
        """Handle creating a reverse proxy entry."""
        base_url = await self._resolve_base_url(arguments)
        proxy = self._get_reverse_proxy(base_url)
        fields = {k: arguments[k] for k in self._REVERSE_PROXY_FIELDS if k in arguments}
        return self._emit_or_raise(await asyncio.to_thread(proxy.create_entry, **fields))

    async def _handle_reverse_proxy_update(self, arguments: dict) -> list[types.TextContent]:
        """Handle changing fields of a reverse proxy entry."""
        base_url = await self._resolve_base_url(arguments)
        proxy = self._get_reverse_proxy(base_url)
        fields = {k: arguments[k] for k in self._REVERSE_PROXY_FIELDS if k in arguments}
        return self._emit_or_raise(
            await asyncio.to_thread(proxy.update_entry, arguments["uuid"], **fields)
        )

    async def _handle_reverse_proxy_delete(self, arguments: dict) -> list[types.TextContent]:
        """Handle deleting a reverse proxy entry. Refuses without confirm=true."""
        if not self._is_confirmed(arguments):
            raise self._refuse_unconfirmed(
                f"Deleting reverse proxy entry {arguments.get('uuid')!r}"
            )
        base_url = await self._resolve_base_url(arguments)
        proxy = self._get_reverse_proxy(base_url)
        return self._emit_or_raise(await asyncio.to_thread(proxy.delete_entry, arguments["uuid"]))

    # ------------------------------------------------------------------
    # Container Manager handlers
    # ------------------------------------------------------------------

    async def _handle_container_call(
        self, arguments: dict, method_name: str
    ) -> list[types.TextContent]:
        """Handle Container Manager container operations."""
        base_url = self._get_base_url(arguments)
        container = self._get_container(base_url)

        if method_name == "list":
            result = container.list_containers(
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", -1),
                container_type=arguments.get("container_type", "all"),
            )
        elif method_name == "health_summary":
            result = container.health_summary()
        elif method_name == "disk_usage":
            result = container.disk_usage()
        elif method_name == "project_list":
            result = container.list_projects()
        elif method_name == "project_create":
            result = container.create_project(
                name=arguments["name"],
                share_path=arguments["share_path"],
                content=arguments["content"],
                enable_service_portal=arguments.get("enable_service_portal", False),
                service_portal_name=arguments.get("service_portal_name"),
                service_portal_port=arguments.get("service_portal_port"),
                service_portal_protocol=arguments.get("service_portal_protocol", "http"),
            )
        elif method_name == "project_update":
            result = container.update_project(
                name=arguments["name"],
                content=arguments["content"],
                enable_service_portal=arguments.get("enable_service_portal"),
                service_portal_name=arguments.get("service_portal_name"),
                service_portal_port=arguments.get("service_portal_port"),
                service_portal_protocol=arguments.get("service_portal_protocol"),
            )
        elif method_name == "project_delete":
            result = container.delete_project(arguments["name"])
        elif method_name == "image_list":
            result = container.list_images(
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", -1),
                show_dsm=arguments.get("show_dsm", False),
            )
        elif method_name == "image_prune":
            result = container.prune_images()
        elif method_name == "image_prune_preview":
            result = container.preview_image_prune()
        elif method_name in {"image_get", "image_delete"}:
            image_method = {
                "image_get": container.get_image,
                "image_delete": container.delete_image,
            }[method_name]
            result = image_method(arguments["name"], tag=arguments.get("tag", "latest"))
        elif method_name in {"image_pull", "registry_download"}:
            result = container.pull_image(
                arguments["repository"],
                tag=arguments.get("tag", "latest"),
            )
        elif method_name == "registry_list":
            result = container.list_registries()
        elif method_name == "registry_search":
            result = container.search_registry(
                arguments["query"],
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", 50),
            )
        elif method_name == "registry_tags":
            result = container.list_registry_tags(
                arguments["repository"],
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", 50),
            )
        elif method_name == "network_list":
            result = container.list_networks()
        elif method_name == "network_get":
            result = container.get_network(arguments["name"])
        elif method_name == "network_create":
            result = container.create_network(
                arguments["name"],
                driver=arguments.get("driver", "bridge"),
                subnet=arguments.get("subnet"),
                gateway=arguments.get("gateway"),
                ip_range=arguments.get("ip_range"),
                enable_ipv6=arguments.get("enable_ipv6", False),
            )
        elif method_name == "network_delete":
            result = container.delete_network(arguments["name"])
        elif method_name == "delete":
            result = container.delete_container(
                arguments["name"],
                force=arguments.get("force", False),
                preserve_profile=arguments.get("preserve_profile", True),
            )
        elif method_name == "logs":
            result = container.get_container_logs(
                arguments["name"],
                since=arguments.get("since"),
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", 1000),
            )
        elif method_name in {
            "project_get",
            "project_start",
            "project_stop",
            "project_restart",
            "project_build",
            "project_clean",
        }:
            project_method = {
                "project_get": container.get_project,
                "project_start": container.start_project,
                "project_stop": container.stop_project,
                "project_restart": container.restart_project,
                "project_build": container.build_project,
                "project_clean": container.clean_project,
            }[method_name]
            if method_name in {
                "project_start",
                "project_stop",
                "project_restart",
                "project_build",
            }:
                result = await asyncio.to_thread(project_method, arguments["name"])
            else:
                result = project_method(arguments["name"])
        elif method_name in {"get", "start", "stop", "restart", "resource"}:
            container_method = {
                "get": container.get_container,
                "start": container.start_container,
                "stop": container.stop_container,
                "restart": container.restart_container,
                "resource": container.get_container_resource,
            }[method_name]
            result = container_method(arguments["name"])
        else:
            raise ValueError(f"Unknown container method: {method_name}")

        return self._emit_or_raise(result)

    # ------------------------------------------------------------------
    # User management handlers
    # ------------------------------------------------------------------

    async def _handle_usermgr_call(
        self, arguments: dict, method_name: str
    ) -> list[types.TextContent]:
        """Generic handler for simple user management calls."""
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = getattr(usermgr, method_name)()
        return self._emit_or_raise(result)

    async def _handle_usermgr_get_user(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.get_user(arguments["name"])
        return self._emit_or_raise(result)

    async def _handle_usermgr_create_user(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.create_user(
            name=arguments["name"],
            password=arguments["password"],
            description=arguments.get("description", ""),
            email=arguments.get("email", ""),
            cannot_chg_passwd=arguments.get("cannot_chg_passwd", False),
            passwd_never_expire=arguments.get("passwd_never_expire", True),
        )
        return self._emit_or_raise(result)

    async def _handle_usermgr_set_user(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.set_user(
            name=arguments["name"],
            new_name=arguments.get("new_name"),
            password=arguments.get("password"),
            description=arguments.get("description"),
            email=arguments.get("email"),
            expired=arguments.get("expired"),
        )
        return self._emit_or_raise(result)

    async def _handle_usermgr_delete_user(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.delete_user(arguments["name"])
        return self._emit_or_raise(result)

    async def _handle_usermgr_list_group_members(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.list_group_members(arguments["group"])
        return self._emit_or_raise(result)

    async def _handle_usermgr_add_to_group(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        # to_thread: the write polls membership for up to ~5s and must not
        # stall the event loop serving other sessions.
        result = await asyncio.to_thread(
            usermgr.add_user_to_group, arguments["username"], arguments["groups"]
        )
        return self._emit_or_raise(result)

    async def _handle_usermgr_remove_from_group(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = await asyncio.to_thread(
            usermgr.remove_user_from_group, arguments["username"], arguments["groups"]
        )
        return self._emit_or_raise(result)

    async def _handle_usermgr_get_permissions(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.get_user_permissions(arguments["name"])
        return self._emit_or_raise(result)

    async def _handle_usermgr_set_permissions(self, arguments: dict) -> list[types.TextContent]:
        base_url = self._get_base_url(arguments)
        usermgr = self._get_usermgr(base_url)
        result = usermgr.set_user_permissions(arguments["name"], arguments["permissions"])
        return self._emit_or_raise(result)

    async def _run_stdio(self):
        """Serve the MCP protocol over stdio until the client disconnects."""
        logger.info("Starting MCP server on stdio...")
        async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
            await self.server.run(
                read_stream,
                write_stream,
                InitializationOptions(
                    server_name=config.server_name,
                    server_version=config.server_version,
                    capabilities=self.server.get_capabilities(
                        notification_options=NotificationOptions(),
                        experimental_capabilities={},
                    ),
                ),
            )

    async def run_http(self):
        """Run the MCP server over Streamable HTTP (MCP 2.0 native).

        Serves the same Synology tools over HTTP so remote MCP clients can
        connect via a URL (Claude Desktop custom connectors, Claude.ai web,
        Cursor, etc.) without requiring stdio/SSH access.
        """
        # Validate configuration first
        config_errors = config.validate_config()
        if config.portal_enabled and not config.has_synology_credentials():
            # The portal is where the first NAS gets added, so it has to start.
            logger.warning("No NAS is configured yet; add one in the portal")
        elif config_errors and config.auto_login:
            error_msg = f"Configuration errors: {', '.join(config_errors)}"
            logger.error(error_msg)
            raise Exception(f"Invalid configuration - stopping server. {error_msg}")
        elif config.debug:
            logger.debug(f"Configuration loaded: {config}")

        # Raises on an unreadable key file: better no server than an open one.
        if not self.api_keys.required:
            logger.warning(
                "HTTP requests need no API key: anything that can reach %s:%s can use every "
                "tool. Create a key per client with 'python main.py keys add NAME', then run "
                "'python main.py keys require on'.",
                config.http_host, config.http_port,
            )

        # Attempt auto-login if configured (this will raise exception on failure and stop server)
        logger.info("Attempting auto-login...")
        try:
            await self._auto_login_if_configured()
        except Exception as exc:
            if not config.portal_enabled:
                raise
            # Stopping would take away the place to correct a changed password.
            logger.error("%s Connect it or correct the account in the portal.", exc)

        try:
            import uvicorn
            from mcp.server.transport_security import TransportSecuritySettings

            # When the server binds to a non-loopback address (e.g. 0.0.0.0 in
            # Docker), the SDK's auto DNS rebinding protection does not engage.
            # Pass explicit TransportSecuritySettings with the expected
            # Host/Origin values from the reverse proxy perspective. The
            # docker-compose port mapping (127.0.0.1:8765) restricts which
            # host can reach the port, so the allowed values are the ones
            # the reverse proxy sends.
            host = config.http_host
            port = config.http_port
            transport_security = None

            # Build allowlist from env if set, otherwise default to loopback
            # host:port. Each side falls back independently so partial env var
            # config behaves symmetrically.
            loopback_default_hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
            loopback_default_origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
            allowed_hosts = config.http_allowed_hosts or loopback_default_hosts
            allowed_origins = config.http_allowed_origins or loopback_default_origins
            if allowed_hosts or allowed_origins:
                transport_security = TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=allowed_hosts,
                    allowed_origins=allowed_origins,
                )

            app = self.server.streamable_http_app(
                streamable_http_path=config.http_path,
                host=host,
                transport_security=transport_security,
            )
            logger.info(
                f"Starting Streamable HTTP MCP server on http://{config.http_host}:{config.http_port}{config.http_path}"
            )
            http_app: Any = ApiKeyMiddleware(app, self.api_keys)
            if config.portal_enabled:
                from portal import Portal

                http_app = Portal(self, http_app, allowed_hosts=allowed_hosts)
            server = uvicorn.Server(
                uvicorn.Config(
                    http_app,
                    host=config.http_host,
                    port=config.http_port,
                    log_level="info" if config.debug else "warning",
                )
            )
            await server.serve()
        except KeyboardInterrupt:
            logger.info("Received shutdown signal, cleaning up sessions...")
        except Exception as e:
            logger.error(f"Server runtime error: {e}")
            if config.debug:
                logger.debug("Traceback:", exc_info=True)
            raise
        finally:
            # Always attempt session cleanup on shutdown
            if self.sessions:
                logger.info("Cleaning up active sessions...")
                cleanup_results = await self.cleanup_sessions()

                if cleanup_results:
                    logger.info("Session cleanup summary:")
                    for result in cleanup_results:
                        logger.info(f"  {result}")

                logger.info("Session cleanup completed")
            else:
                logger.info("No active sessions to clean up")

    async def run(self):
        """Run the MCP server over the configured transport."""
        if config.http_enabled:
            return await self.run_http()
        return await self.run_stdio()

    async def run_stdio(self):
        """Run the MCP server over stdio (default)."""
        # Validate configuration first
        config_errors = config.validate_config()
        if config_errors and config.auto_login:
            error_msg = f"Configuration errors: {', '.join(config_errors)}"
            logger.error(error_msg)
            raise Exception(f"Invalid configuration - stopping server. {error_msg}")
        elif config.debug:
            logger.debug(f"Configuration loaded: {config}")

        # Attempt auto-login if configured (this will raise exception on failure and stop server)
        logger.info("Attempting auto-login...")
        await self._auto_login_if_configured()

        # Only start server if auto-login succeeded (or wasn't required)
        try:
            await self._run_stdio()
        except KeyboardInterrupt:
            logger.info("Received shutdown signal, cleaning up sessions...")
        except Exception as e:
            logger.error(f"Server runtime error: {e}")
            if config.debug:
                logger.debug("Traceback:", exc_info=True)
            raise
        finally:
            # Always attempt session cleanup on shutdown
            if self.sessions:
                logger.info("Cleaning up active sessions...")
                cleanup_results = await self.cleanup_sessions()

                if cleanup_results:
                    logger.info("Session cleanup summary:")
                    for result in cleanup_results:
                        logger.info(f"  {result}")

                logger.info("Session cleanup completed")
            else:
                logger.info("No active sessions to clean up")

    async def cleanup_sessions(self):
        """Clean up all active sessions during shutdown."""
        cleanup_results = []

        for base_url, session_id in list(self.sessions.items()):
            try:
                auth = self.auth_instances.get(base_url)
                if auth:
                    logger.info(f"Cleaning up session for {base_url}...")
                    result = auth.logout(session_id)

                    if result.get("success"):
                        logger.info(f"Session {session_id[:10]}... logged out successfully")
                        cleanup_results.append(f"{base_url}: Logged out successfully")
                    else:
                        error_info = result.get("error", {})
                        error_code = error_info.get("code", "unknown")

                        if str(error_code) in {"105", "106", "no_session"}:
                            logger.info(f"Session {session_id[:10]}... was already expired")
                            cleanup_results.append(f"{base_url}: Session already expired")
                        else:
                            logger.error(f"Failed to logout {session_id[:10]}...: {error_code}")
                            cleanup_results.append(f"{base_url}: Logout failed - {error_code}")

                # Always clear local data
                del self.sessions[base_url]
                self.syno_tokens.pop(base_url, None)
                for inst_dict in self._service_instance_dicts():
                    inst_dict.pop(base_url, None)

            except Exception as e:
                logger.error(f"Exception during cleanup for {base_url}: {e}")
                cleanup_results.append(f"{base_url}: Exception - {str(e)}")

        return cleanup_results


async def main():
    """Main entry point."""
    server = SynologyMCPServer()
    await server.run()


def cli():
    """Synchronous CLI entry point for 'synology-mcp' console script."""
    if len(sys.argv) > 1:
        from admin_cli import run

        sys.exit(run(sys.argv[1:]))

    from config import config

    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger = logging.getLogger("synology-mcp")

    if config.xiaozhi_enabled:
        logger.info("Starting Synology MCP Server with Xiaozhi Bridge")
        from multiclient_bridge import main as bridge_main

        return asyncio.run(bridge_main())
    else:
        logger.info("Starting Synology MCP Server")
        return asyncio.run(main())


if __name__ == "__main__":
    asyncio.run(main())
