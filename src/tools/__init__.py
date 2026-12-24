"""Tool catalog: one declaration per tool, aggregated in registration order.

A tool's description, JSON schema, handler and MCP safety annotations live in
the same `ToolSpec`, so there is no second table to keep in sync. Adding a tool
is adding one spec; forgetting its classification is impossible.
"""

from typing import Dict

from tools._common import ADDITIVE, DESTRUCTIVE, READ_ONLY, ToolSpec
from tools.container import TOOLS as _CONTAINER
from tools.download_station import TOOLS as _DOWNLOAD_STATION
from tools.file_station import TOOLS as _FILE_STATION
from tools.health import TOOLS as _HEALTH
from tools.iscsi import TOOLS as _ISCSI
from tools.nfs import TOOLS as _NFS
from tools.reverse_proxy import TOOLS as _REVERSE_PROXY
from tools.session import LOGIN_TOOL, LOGOUT_TOOL
from tools.session import TOOLS as _SESSION
from tools.shares import TOOLS as _SHARES
from tools.task_scheduler import TOOLS as _TASK_SCHEDULER
from tools.update_security import TOOLS as _UPDATE_SECURITY
from tools.users import TOOLS as _USERS

_ALL = (
    *_SESSION,
    *_FILE_STATION,
    *_DOWNLOAD_STATION,
    *_HEALTH,
    *_UPDATE_SECURITY,
    *_TASK_SCHEDULER,
    *_ISCSI,
    *_CONTAINER,
    *_NFS,
    *_SHARES,
    *_REVERSE_PROXY,
    *_USERS,
)

#: Tool domains, keyed by the `tools/<domain>.py` module name. A deployment
#: that manages part of the NAS another way -- Docker through Portainer, say --
#: can drop one domain's tools from the catalog entirely. The names are the
#: module names so there is no second vocabulary to keep in sync, and an
#: unknown name is a configuration error rather than a silently empty filter.
DOMAINS: Dict[str, tuple[ToolSpec, ...]] = {
    "session": (*_SESSION, LOGIN_TOOL, LOGOUT_TOOL),
    "file_station": _FILE_STATION,
    "download_station": _DOWNLOAD_STATION,
    "health": _HEALTH,
    "update_security": _UPDATE_SECURITY,
    "task_scheduler": _TASK_SCHEDULER,
    "iscsi": _ISCSI,
    "container": _CONTAINER,
    "nfs": _NFS,
    "shares": _SHARES,
    "reverse_proxy": _REVERSE_PROXY,
    "users": _USERS,
}

# Session specs stay out of ALL_TOOLS but share the namespace; a duplicate
# would silently shadow one registration.
_NAMES = [spec.name for spec in (*_ALL, LOGIN_TOOL, LOGOUT_TOOL)]
_DUPLICATES = {name for name in _NAMES if _NAMES.count(name) > 1}
if _DUPLICATES:
    raise ValueError(f"duplicate tool specs: {', '.join(sorted(_DUPLICATES))}")
# Catalog order is module grouping order; tools/list has no ordering contract.
ALL_TOOLS = tuple(_ALL)

__all__ = [
    "ADDITIVE",
    "ALL_TOOLS",
    "DESTRUCTIVE",
    "DOMAINS",
    "LOGIN_TOOL",
    "LOGOUT_TOOL",
    "READ_ONLY",
    "ToolSpec",
]
