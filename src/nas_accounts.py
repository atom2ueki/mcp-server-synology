# src/nas_accounts.py - Check a NAS account before it is stored
"""One login that proves an address and account work, for the CLI and the portal."""

from __future__ import annotations

from typing import Optional

from auth import SynologyAuth

_REASONS = {
    400: "the NAS says the user name or password is wrong",
    401: "this DSM account is disabled",
    402: "this DSM account may not sign in",
    403: "this DSM account needs a 2FA code",
    404: "the 2FA code is wrong or has expired",
}


class LoginRefusedError(ValueError):
    def __init__(self, code: object) -> None:
        reason = _REASONS.get(code) if isinstance(code, int) else None
        if reason is None:
            reason = f"could not sign in to a Synology NAS at this address ({code})"
        super().__init__(reason)
        self.otp_required = code == 403


def check_login(
    url: str,
    username: str,
    password: str,
    *,
    verify_ssl: bool,
    otp_code: Optional[str] = None,
    device_id: Optional[str] = None,
) -> tuple[Optional[str], bool]:
    """Log in and out again.

    Returns the trusted-device token to store and whether the session was
    closed. Raises LoginRefusedError.
    """
    auth = SynologyAuth(url, verify_ssl=verify_ssl, register=False)
    # A device token makes DSM ignore the code, so a new code replaces the token.
    result = auth.login(
        username, password, otp_code=otp_code, device_id=None if otp_code else device_id
    )
    if not result.get("success"):
        raise LoginRefusedError(result.get("error", {}).get("code", "unknown"))
    data = result["data"]
    if otp_code or device_id:
        # DSM may answer a known token with a new one, which retires the old.
        known = None if otp_code else device_id
        device_id = data.get("did") or data.get("device_id") or known
    return device_id, bool(auth.logout(data["sid"]).get("success"))
