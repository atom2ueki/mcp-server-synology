"""Web portal for NAS accounts and API keys, on the port of the MCP endpoint.

It has its own sign-in and never accepts an API key: a client that may use the
tools must not be able to change who else may.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

import urllib3
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from api_keys import PROFILES
from config import config
from nas_accounts import LoginRefusedError, check_login
from nas_store import NAME_RULE, clean_url, usable_name
from paths import normalize_roots
from portal.accounts import SESSION_SECONDS, DeniedError, PortalAccount, Throttle
from secure_store import StoreError

logger = logging.getLogger(__name__)

COOKIE = "synology_mcp_portal"
_STATIC = Path(__file__).parent / "static"
_ASSETS = {f"/portal/{name}": name for name in ("app.js", "style.css", "icon.svg")}
_MAX_BODY = 64 * 1024
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}

Action = Callable[[Request, dict[str, Any]], Awaitable[Any]]


class ProblemError(Exception):
    """An answer other than success, in words for the person at the portal."""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


def _text(body: dict[str, Any], key: str, default: Optional[str] = None) -> str:
    value = body.get(key, default)
    if not isinstance(value, str):
        raise ProblemError(400, f"'{key}' is missing")
    return value


def _flag(body: dict[str, Any], key: str) -> bool:
    value = body.get(key)
    if not isinstance(value, bool):
        raise ProblemError(400, f"'{key}' must be true or false")
    return value


def _names(body: dict[str, Any], key: str) -> Optional[list[str]]:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProblemError(400, f"'{key}' must be a list")
    return value


class Portal:
    """Answers `/` and `/portal`; everything else goes to the MCP application."""

    def __init__(self, server: Any, mcp_app: ASGIApp, *, allowed_hosts: list[str]) -> None:
        if config.http_path == "/portal" or config.http_path.startswith("/portal/"):
            raise ValueError("MCP_HTTP_PATH must not be below /portal, which is the web portal")
        self.server = server
        self.keys = server.api_keys
        self.mcp_app = mcp_app
        self.account = PortalAccount(config.data_dir / "portal.json")
        self.throttle = Throttle()
        self._host_check = TransportSecurityMiddleware(
            TransportSecuritySettings(allowed_hosts=allowed_hosts, validate_origin=False)
        )
        # One change at a time, so each sees the result of the one before.
        self._changing = asyncio.Lock()
        # Guesses sent at the same moment must each see the failures before them.
        self._guessing = asyncio.Lock()
        api = "/portal/api"
        self.app = Starlette(
            routes=[
                Route("/", self._home),
                Route("/portal", self._page),
                Route("/portal/app.js", self._asset),
                Route("/portal/style.css", self._asset),
                Route("/portal/icon.svg", self._asset),
                Route(f"{api}/state", self._open(self._state), methods=["GET"]),
                Route(f"{api}/setup", self._open(self._setup), methods=["POST"]),
                Route(f"{api}/login", self._open(self._login), methods=["POST"]),
                Route(f"{api}/logout", self._open(self._logout), methods=["POST"]),
                Route(f"{api}/password", self._signed_in(self._password), methods=["POST"]),
                Route(f"{api}/overview", self._signed_in(self._overview), methods=["GET"]),
                Route(f"{api}/activity", self._signed_in(self._activity), methods=["GET"]),
                Route(f"{api}/nas", self._signed_in(self._add_nas), methods=["POST"]),
                Route(f"{api}/nas/import", self._signed_in(self._import_nas), methods=["POST"]),
                Route(f"{api}/nas/{{name}}", self._signed_in(self._edit_nas), methods=["PUT"]),
                Route(f"{api}/nas/{{name}}", self._signed_in(self._remove_nas), methods=["DELETE"]),
                Route(
                    f"{api}/nas/{{name}}/connect", self._signed_in(self._connect), methods=["POST"]
                ),
                Route(f"{api}/keys", self._signed_in(self._add_key), methods=["POST"]),
                Route(f"{api}/keys/require", self._signed_in(self._require), methods=["POST"]),
                Route(f"{api}/keys/revoke", self._signed_in(self._revoke), methods=["POST"]),
            ]
        )
        try:
            self.account.needs_setup()
        except StoreError as exc:
            # A broken portal file must not stop the MCP endpoint.
            logger.error("Portal: %s", exc)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        ours = path == "/portal" or path.startswith("/portal/")
        if scope["type"] == "http" and (ours or (path == "/" and config.http_path != "/")):
            await self.app(scope, receive, send)
        else:
            await self.mcp_app(scope, receive, send)

    # -- pages ------------------------------------------------------------

    async def _home(self, request: Request) -> Response:
        return RedirectResponse("/portal", headers=_HEADERS)

    async def _page(self, request: Request) -> Response:
        refused = await self._wrong_host(request)
        return refused or FileResponse(_STATIC / "index.html", headers=_HEADERS)

    async def _asset(self, request: Request) -> Response:
        return FileResponse(_STATIC / _ASSETS[request.scope["path"]], headers=_HEADERS)

    async def _wrong_host(self, request: Request) -> Optional[Response]:
        if await self._host_check.validate_request(request) is None:
            return None
        return Response(
            "This address is not allowed. Add its host and port to MCP_HTTP_ALLOWED_HOSTS "
            "and restart the server.",
            status_code=421,
            media_type="text/plain",
            headers=_HEADERS,
        )

    # -- request handling -------------------------------------------------

    def _open(self, action: Action) -> Callable[[Request], Awaitable[Response]]:
        return self._endpoint(action, needs_session=False)

    def _signed_in(self, action: Action) -> Callable[[Request], Awaitable[Response]]:
        return self._endpoint(action, needs_session=True)

    def _endpoint(
        self, action: Action, *, needs_session: bool
    ) -> Callable[[Request], Awaitable[Response]]:
        async def handle(request: Request) -> Response:
            refused = await self._wrong_host(request)
            if refused:
                return refused
            try:
                body = {} if request.method == "GET" else await self._body(request)
                if needs_session and not self._user(request):
                    raise ProblemError(401, "Sign in first")
                if needs_session and request.method != "GET":
                    async with self._changing:
                        # Again: the change it waited for may have ended the session.
                        if not self._user(request):
                            raise ProblemError(401, "Sign in first")
                        result = await action(request, body)
                else:
                    result = await action(request, body)
            except ProblemError as exc:
                return self._answer({"error": str(exc), **exc.extra}, exc.status)
            except LoginRefusedError as exc:
                return self._answer(
                    {"error": f"{str(exc).capitalize()}.", "otp_required": exc.otp_required}, 400
                )
            except ValueError as exc:
                return self._answer({"error": str(exc)}, 400)
            except StoreError as exc:
                logger.error("Portal: %s", exc)
                return self._answer({"error": str(exc)}, 500)
            return result if isinstance(result, Response) else self._answer(result or {})

        return handle

    @staticmethod
    def _answer(data: dict[str, Any], status: int = 200) -> JSONResponse:
        return JSONResponse(data, status_code=status, headers=_HEADERS)

    @staticmethod
    async def _body(request: Request) -> dict[str, Any]:
        # A page on another site can send neither this content type without a
        # preflight, which is never answered, nor a matching Origin.
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ProblemError(415, "Send JSON")
        origin = request.headers.get("origin")
        # A proxy may drop the port from Host; then the configured origins decide.
        if (
            origin is not None
            and urlsplit(origin).netloc.lower() != request.headers["host"].lower()
            and origin.lower() not in {o.lower() for o in config.http_allowed_origins or ()}
        ):
            raise ProblemError(403, "This request came from another site")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > _MAX_BODY:
                raise ProblemError(413, "The request is too large")
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise ProblemError(400, "The request is not valid JSON") from None
        if not isinstance(body, dict):
            raise ProblemError(400, "The request must be a JSON object")
        return body

    def _user(self, request: Request) -> Optional[str]:
        token = request.cookies.get(COOKIE)
        return self.account.session_user(token) if token else None

    def _record(self, action: str, details: dict[str, Any]) -> None:
        self.server.audit.record(
            tool=f"portal.{action}",
            arguments=details,
            outcome="ok",
            duration_ms=None,
            risk="admin",
            event="admin",
        )

    # -- signing in -------------------------------------------------------

    async def _state(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        setup = self.account.needs_setup()
        return {"setup": setup, "user": None if setup else self._user(request)}

    async def _guarded(self, request: Request, attempt: Callable[[], Any]) -> Any:
        """Run a check of a secret, slowing down whoever keeps getting it wrong."""
        address = request.client.host if request.client else ""
        async with self._guessing:
            wait = self.throttle.wait(address)
            if wait:
                raise ProblemError(429, f"Too many wrong attempts. Try again in {wait} seconds.")
            try:
                result = await asyncio.to_thread(attempt)
            except DeniedError as exc:
                self.throttle.failed(address)
                raise ProblemError(403, str(exc)) from None
            self.throttle.succeeded(address)
            return result

    def _with_session(self, request: Request, admin: dict[str, str]) -> Response:
        response = self._answer({})
        response.set_cookie(
            COOKIE,
            self.account.open_session(admin),
            max_age=SESSION_SECONDS,
            path="/portal",
            httponly=True,
            samesite="strict",
            secure="https" in (request.url.scheme, request.headers.get("x-forwarded-proto")),
        )
        return response

    async def _setup(self, request: Request, body: dict[str, Any]) -> Response:
        code, username, password = (_text(body, k) for k in ("code", "username", "password"))
        admin = await self._guarded(
            request, lambda: self.account.create(code, username, password)
        )
        self._record("setup", {"username": username})
        return self._with_session(request, admin)

    async def _login(self, request: Request, body: dict[str, Any]) -> Response:
        username, password = _text(body, "username"), _text(body, "password")

        def attempt() -> dict[str, str]:
            admin = self.account.verify(username, password)
            if not admin:
                raise DeniedError("Wrong user name or password")
            return admin

        return self._with_session(request, await self._guarded(request, attempt))

    async def _logout(self, request: Request, body: dict[str, Any]) -> Response:
        self.account.close_session(request.cookies.get(COOKIE, ""))
        response = self._answer({})
        response.delete_cookie(COOKIE, path="/portal")
        return response

    async def _password(self, request: Request, body: dict[str, Any]) -> Response:
        current, new = _text(body, "current"), _text(body, "new")
        admin = await self._guarded(request, lambda: self.account.change_password(current, new))
        self._record("password", {})
        return self._with_session(request, admin)

    # -- overview ---------------------------------------------------------

    @staticmethod
    def _env_nas() -> bool:
        return not config.nas_configs and config.has_synology_credentials()

    async def _overview(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        nas = []
        for name in self.server._configured_nas_names():
            entry = config.get_synology_config(name)
            url = str(entry["base_url"]).rstrip("/")
            source = "env" if self._env_nas() else "settings.json"
            nas.append(
                {
                    "name": name,
                    "url": url,
                    "username": entry["username"],
                    "source": "stored" if config.is_stored_nas(name) else source,
                    "connected": url in self.server.sessions,
                    "verify_ssl": entry["verify_ssl"],
                    "write_paths": list(entry.get("filestation_write_paths") or ()),
                    "note": entry.get("note", ""),
                }
            )
        # Added on the command line since the start, or not decryptable.
        for name, entry in config.nas_store.entries().items():
            if not config.is_stored_nas(name):
                nas.append(
                    {
                        "name": name,
                        "url": entry["url"],
                        "username": entry["username"],
                        "source": "unused",
                        "connected": False,
                        "verify_ssl": entry["verify_ssl"],
                        "write_paths": entry.get("filestation_write_paths", []),
                        "note": entry.get("note", ""),
                    }
                )
        return {
            "user": self._user(request),
            "nas": nas,
            "keys": self.keys.entries(),
            "require": self.keys.required,
            "require_fixed": config.require_api_key,
            "profiles": list(PROFILES),
            "mcp_path": config.http_path,
            "verify_ssl": bool(config.verify_ssl),
        }

    async def _activity(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        audit = self.server.audit
        if not audit.enabled:
            return {"enabled": False, "entries": []}
        changes_only = request.query_params.get("changes") == "1"
        try:
            entries = await asyncio.to_thread(audit.recent, 200, changes_only=changes_only)
        except OSError as exc:
            raise ProblemError(500, f"The audit log cannot be read: {exc}") from None
        shown = ("ts", "event", "tool", "risk", "target", "outcome", "error", "client")
        for entry in entries:
            args = entry.get("args")
            if entry.get("event") == "admin" and isinstance(args, dict):
                entry["target"] = args.get("name")
        return {
            "enabled": True,
            "entries": [{key: entry.get(key) for key in shown} for entry in entries],
        }

    # -- NAS accounts -----------------------------------------------------

    def _check_address(self, url: str, own_name: Optional[str] = None) -> str:
        url = clean_url(url)
        for name, entry in config.nas_configs.items():
            other = str(entry["base_url"]).rstrip("/")
            try:
                other = clean_url(other)
            except ValueError:
                pass  # settings.json may hold an address that is refused here
            if name != own_name and other == url:
                raise ProblemError(400, f"{name} already uses this address")
        return url

    async def _connect_now(self, name: str) -> dict[str, Any]:
        if not config.nas_configs[name]["verify_ssl"]:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        try:
            await asyncio.to_thread(self.server.connect_nas, name)
        except Exception as exc:
            logger.warning("Portal: cannot connect %s: %s", name, exc)
            return {"warning": f"{name} is saved, but the server could not connect to it."}
        return {}

    async def _add_nas(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        if self._env_nas():
            # Any named NAS switches the environment one off.
            raise ProblemError(409, "Import the NAS from the environment first")
        name, username = _text(body, "name").strip(), _text(body, "username").strip()
        if name in config.nas_configs:
            raise ProblemError(400, f"There is already a NAS named {name}")
        url = self._check_address(_text(body, "url"))
        password, verify_ssl = _text(body, "password"), _flag(body, "verify_ssl")
        # Before the login, which uses up a 2FA code.
        write_paths = normalize_roots(_names(body, "write_paths"))
        device_id, _ = await asyncio.to_thread(
            check_login,
            url,
            username,
            password,
            verify_ssl=verify_ssl,
            otp_code=_text(body, "otp", "").strip() or None,
        )
        config.nas_store.add(
            name,
            url=url,
            username=username,
            password=password,
            verify_ssl=verify_ssl,
            device_id=device_id,
            write_paths=list(write_paths) or None,
            note=_text(body, "note", ""),
        )
        self._record("nas_add", {"name": name, "url": url, "username": username})
        config.activate_stored_nas(name)
        return await self._connect_now(name)

    async def _edit_nas(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        name = request.path_params["name"]
        if not config.is_stored_nas(name):
            raise ProblemError(404, f"{name} is not managed here")
        old = config.nas_store.nas_config(name)
        url = self._check_address(_text(body, "url"), name)
        username, password = _text(body, "username").strip(), _text(body, "password", "")
        verify_ssl = _flag(body, "verify_ssl")
        write_paths = normalize_roots(_names(body, "write_paths"))
        if not password:
            # Otherwise someone at an open portal could have the saved password
            # sent to an address of their own.
            if (url, username) != (old["base_url"], old["username"]) or (
                old["verify_ssl"] and not verify_ssl
            ):
                raise ProblemError(
                    400, "Enter the password again to change the address, user or certificate check"
                )
            password = old["password"]
        # The device token goes only where it already went, checked as well as before.
        same_account = (url, username) == (old["base_url"], old["username"]) and (
            verify_ssl or not old["verify_ssl"]
        )
        device_id, _ = await asyncio.to_thread(
            check_login,
            url,
            username,
            password,
            verify_ssl=verify_ssl,
            otp_code=_text(body, "otp", "").strip() or None,
            device_id=old["device_id"] if same_account else None,
        )
        config.nas_store.replace(
            name,
            url=url,
            username=username,
            password=password,
            verify_ssl=verify_ssl,
            device_id=device_id,
            # An imported entry may lift the global limit; the form shows both as empty.
            write_paths=list(write_paths) or (
                [] if old["filestation_write_paths"] == () else None
            ),
            note=_text(body, "note", ""),
        )
        self._record("nas_edit", {"name": name, "url": url, "username": username})
        new = config.nas_store.nas_config(name)
        running = config.nas_configs[name]
        login = ("base_url", "username", "password", "verify_ssl", "device_id")
        if all(running[key] == new[key] for key in login) and url in self.server.sessions:
            # Only a note or a limit changed: leave running calls alone.
            config.activate_stored_nas(name)
            return {}
        await asyncio.to_thread(self.server.replace_nas, name, running["base_url"])
        return await self._connect_now(name)

    async def _import_nas(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        """Store an account from .env or settings.json, which then no longer needs it."""
        old_name = _text(body, "name")
        if old_name not in self.server._configured_nas_names() or config.is_stored_nas(old_name):
            raise ProblemError(404, f"There is no NAS named {old_name} to import")
        from_env = self._env_nas()
        name = _text(body, "new_name").strip() if from_env else old_name
        if not from_env and not usable_name(name):
            raise ProblemError(400, f"Rename {name} in settings.json first: {NAME_RULE}")
        old = config.get_synology_config(old_name)
        old_url = str(old["base_url"]).rstrip("/")
        # After a login with a 2FA code, the token may exist only in the session.
        live = self.server.auth_instances.get(old_url)
        roots = old.get("filestation_write_paths")
        config.nas_store.add(
            name,
            url=old_url,
            username=old["username"],
            password=old["password"],
            verify_ssl=bool(old["verify_ssl"]),
            device_id=getattr(live, "current_device_id", None) or old.get("device_id"),
            write_paths=None if roots is None else list(roots),
            note=old.get("note", ""),
        )
        if from_env:
            try:
                self.keys.rename_nas(old_name, name)
            except Exception:
                # Or a second try would find the name taken, and a restart use
                # the stored account while limited keys still name the old one.
                config.nas_store.remove(name)
                raise
        else:
            config.overridden_nas.add(name)
        self._record("nas_import", {"name": name, "from": old_name})
        # By the old spelling of the address: the stored one is normalized.
        await asyncio.to_thread(self.server.replace_nas, name, old_url)
        return await self._connect_now(name)

    async def _remove_nas(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        name = request.path_params["name"]
        in_use = config.is_stored_nas(name)
        # Read first: without the key file, the warning below could not be given.
        keys = [key["name"] for key in self.keys.entries() if name in (key["nas"] or ())]
        if not config.nas_store.remove(name) and not in_use:
            raise ProblemError(404, f"{name} is not managed here")
        self._record("nas_remove", {"name": name})
        if in_use:
            await asyncio.to_thread(self.server.disconnect_nas, name)
        warnings = []
        if name in config.overridden_nas:
            warnings.append(
                f"settings.json also defines {name}. Remove it there too, or that "
                "account is used after the next restart."
            )
        if config.env_nas_returns():
            warnings.append(
                "SYNOLOGY_URL and its password are still in the environment. Delete them "
                "there too, or that account is used after the next restart."
            )
        if keys:
            warnings.append(
                f"Keys that still name {name}: {', '.join(keys)}. They would work for "
                "another NAS you add under this name."
            )
        return {"warning": " ".join(warnings)} if warnings else {}

    async def _connect(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        name = request.path_params["name"]
        if name not in self.server._configured_nas_names():
            if name not in config.nas_store.entries():
                raise ProblemError(404, f"There is no NAS named {name}")
            if self._env_nas():
                raise ProblemError(409, "Import the NAS from the environment first")
            config.activate_stored_nas(name)
        try:
            await asyncio.to_thread(self.server.connect_nas, name)
        except Exception as exc:
            logger.warning("Portal: cannot connect %s: %s", name, exc)
            raise ProblemError(400, f"{name} could not be reached or refused the login") from None
        return {}

    # -- API keys ---------------------------------------------------------

    async def _add_key(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        name, profile, nas = _text(body, "name"), _text(body, "profile"), _names(body, "nas")
        unknown = set(nas or ()) - set(self.server._configured_nas_names())
        if unknown:
            raise ProblemError(400, f"There is no NAS named {', '.join(sorted(unknown))}")
        token = self.keys.create(name, profile=profile, nas=nas)
        self._record("key_add", {"name": name.strip(), "profile": profile, "nas": nas})
        return {"token": token}

    async def _revoke(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        name = _text(body, "name")
        if not self.keys.revoke(name):
            raise ProblemError(404, f"There is no key named {name}")
        self._record("key_revoke", {"name": name})
        return {}

    async def _require(self, request: Request, body: dict[str, Any]) -> dict[str, Any]:
        required = _flag(body, "required")
        self.keys.set_required(required)
        self._record("key_require", {"required": required})
        return {}
