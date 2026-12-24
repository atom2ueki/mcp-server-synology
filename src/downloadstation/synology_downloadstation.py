# Download Station module for DSM 7.0+ using modern APIs

import json
import logging
from typing import Any, Callable, Dict, List, Optional

import requests

from utils.synology_api import SESSION_EXPIRED_CODES, _try_relogin, scrub_secrets

logger = logging.getLogger(__name__)


class SynologyDownloadStation:
    """Handles Synology Download Station API operations using DSM 7.0+ modern APIs."""

    def __init__(
        self,
        base_url: str,
        session_id: str,
        verify_ssl: bool = False,
        syno_token: Optional[str] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.session_id = session_id
        self.verify_ssl = verify_ssl
        self.syno_token = syno_token

        # DSM 7.0+ modern API endpoints (the only ones that work)
        self.api_url = f"{self.base_url}/webapi/entry.cgi"
        self.task_api = "SYNO.DownloadStation2.Task"
        self.task_version = "2"
        self.info_api = "SYNO.DownloadStation.Info"
        self.info_version = "2"
        self.stat_api = "SYNO.DownloadStation.Statistic"
        self.stat_version = "1"

        # Default destination preference
        self.preferred_default_destination = "downloads"

    def _validate_uri(self, uri: str) -> bool:
        """Validate URI for SSRF protection.

        Args:
            uri: URI to validate

        Returns:
            True if URI is valid, False otherwise
        """
        from urllib.parse import urlparse

        try:
            result = urlparse(uri)
            # Must be http or https
            if result.scheme not in ("http", "https"):
                return False
            # Block internal/private networks
            host = result.hostname
            if not host:
                return False
            if host in ("localhost", "127.0.0.1"):
                return False
            # Block private IP ranges
            if host.startswith(("10.", "192.168.", "172.", "169.254.")):
                return False
            # Block link-local and multicast
            if host == "0.0.0.0" or host.startswith("224."):
                return False
            return True
        except Exception:
            return False

    def _send(self, call: Callable[..., requests.Response], url: str, params: dict) -> Dict[str, Any]:
        """Send with the current session; log in again once if DSM dropped it."""

        # Another thread may renew the session meanwhile. Naming the one that was
        # refused lets relogin see that and not log in a second time.
        used = self.session_id

        def attempt() -> Dict[str, Any]:
            kwargs = {"data" if call is requests.post else "params": {**params, "_sid": used}}
            # DSM 7.3.2+ enforces CSRF on mutating endpoints via X-SYNO-TOKEN.
            # Harmless on reads and on older DSM (header is ignored there).
            headers = {"X-SYNO-TOKEN": self.syno_token} if self.syno_token else None
            response = call(url, headers=headers, verify=self.verify_ssl, timeout=15, **kwargs)
            response.raise_for_status()
            return response.json()

        data = attempt()
        # DSM refused before doing anything, so repeating a create is safe.
        if not data.get("success") and data.get("error", {}).get("code") in SESSION_EXPIRED_CODES:
            session_id, syno_token = _try_relogin(self.base_url, used)
            if session_id:
                self.session_id, self.syno_token = session_id, syno_token
                used = session_id
                data = attempt()
        return data

    def _make_request(self, api: str, version: str, method: str, **params) -> Dict[str, Any]:
        """Make a request to Synology Download Station API."""
        request_params = {"api": api, "version": version, "method": method, **params}

        # Use entry.cgi for modern APIs, specific paths for legacy info/stats
        if api.startswith("SYNO.DownloadStation2"):
            endpoint_url = self.api_url
        elif api == "SYNO.DownloadStation.Info":
            endpoint_url = f"{self.base_url}/webapi/DownloadStation/info.cgi"
        elif api == "SYNO.DownloadStation.Statistic":
            endpoint_url = f"{self.base_url}/webapi/DownloadStation/statistic.cgi"
        else:
            endpoint_url = self.api_url

        try:
            # Use POST for create operations, GET for others
            call = requests.post if method == "create" else requests.get
            data = self._send(call, endpoint_url, request_params)

            if not data.get("success"):
                error_code = data.get("error", {}).get("code", "unknown")
                error_msg = self._get_error_message(error_code)
                raise Exception(f"Download Station API error {error_code}: {error_msg}")

            return data.get("data", {})

        except requests.exceptions.RequestException as e:
            raise Exception(f"Network error: {scrub_secrets(e)}") from None

    def _get_error_message(self, error_code: str) -> str:
        """Get human-readable error message for error codes."""
        error_messages = {
            "100": "Unknown error",
            "101": "Invalid parameter",
            "102": "The requested API does not exist",
            "103": "The requested method does not exist",
            "104": "The requested version does not support the functionality",
            "105": "The logged in session does not have permission",
            "106": "Session timeout",
            "107": "Session interrupted by duplicate login",
            "120": "Invalid task id or task not found",
            "400": "File upload failed",
            "401": "Max number of tasks reached",
            "402": "Destination denied",
            "403": "Destination does not exist",
            "404": "Invalid task id",
            "405": "Invalid task action",
            "406": "No default destination",
            "407": "Set destination failed",
            "408": "File does not exist",
            "409": "Task already exists",
            "410": "Task already finished",
        }
        return error_messages.get(str(error_code), f"Unknown error: {error_code}")

    def get_info(self) -> Dict[str, Any]:
        """Get Download Station information."""
        try:
            data = self._make_request(self.info_api, self.info_version, "getinfo")
            return {
                "version": data.get("version"),
                "version_string": data.get("version_string"),
                "is_manager": data.get("is_manager", False),
                "hostname": data.get("hostname", "Synology NAS"),
            }
        except Exception as e:
            # Fallback response if API fails
            return {
                "version": "Unknown",
                "version_string": "Download Station Available",
                "is_manager": True,
                "hostname": "Synology NAS",
                "note": f"Limited info: {str(e)}",
            }

    def list_tasks(
        self, offset: int = 0, limit: int = -1, additional: Optional[str] = None
    ) -> Dict[str, Any]:
        """List download tasks using modern Download Station API."""
        params: Dict[str, Any] = {"offset": offset, "limit": limit if limit > 0 else 100}

        # Use additional parameters for detailed task info.
        # DSM 7.3.2 silently drops the comma-string form; expects a JSON array.
        if additional:
            # If caller passed a comma-string, normalize to JSON array.
            if additional.startswith("["):
                params["additional"] = additional
            else:
                params["additional"] = json.dumps(
                    [s.strip() for s in additional.split(",") if s.strip()]
                )
        else:
            params["additional"] = json.dumps(["detail", "transfer"])

        try:
            data = self._make_request(self.task_api, self.task_version, "list", **params)
        except Exception as e:
            # If version 2 fails, try version 1
            if "doesn't exist" in str(e) or "102" in str(e) or "104" in str(e):
                logger.warning(f"{self.task_api} v{self.task_version} failed, trying v1")
                try:
                    basic_params = {"offset": offset, "limit": params["limit"]}
                    data = self._make_request(self.task_api, "1", "list", **basic_params)
                except Exception as e2:
                    logger.warning(f"No task APIs available: {e2}")
                    return {"total": 0, "offset": offset, "tasks": []}
            else:
                raise

        tasks = []
        raw_tasks = data.get("tasks")
        if raw_tasks is None:
            raw_tasks = data.get("task", [])
        for task in raw_tasks:
            task_info = {
                "id": task.get("id") or task.get("task_id"),
                "type": task.get("type"),
                "username": task.get("username"),
                "title": task.get("title") or task.get("filename"),
                "size": task.get("size"),
                "status": task.get("status"),
                "status_extra": task.get("status_extra", {}),
                "create_time": task.get("create_time"),
                "started_time": task.get("started_time"),
                "completed_time": task.get("completed_time"),
            }

            # Parse additional info if available
            if "additional" in task:
                additional_info = task["additional"]

                if "detail" in additional_info:
                    detail = additional_info["detail"]
                    task_info.update(
                        {
                            "destination": detail.get("destination"),
                            "uri": detail.get("uri"),
                            "priority": detail.get("priority"),
                            "total_peers": detail.get("total_peers"),
                            "connected_seeders": detail.get("connected_seeders"),
                            "connected_leechers": detail.get("connected_leechers"),
                        }
                    )

                if "transfer" in additional_info:
                    transfer = additional_info["transfer"]
                    task_info.update(
                        {
                            "size_downloaded": transfer.get("size_downloaded"),
                            "size_uploaded": transfer.get("size_uploaded"),
                            "speed_download": transfer.get("speed_download"),
                            "speed_upload": transfer.get("speed_upload"),
                        }
                    )

            tasks.append(task_info)

        return {
            "total": data.get("total", len(tasks)),
            "offset": data.get("offset", offset),
            "tasks": tasks,
        }

    def get_config(self) -> Dict[str, Any]:
        """Get Download Station configuration."""
        try:
            data = self._make_request(self.info_api, "1", "getconfig")
            return data
        except Exception:
            return {
                "default_destination": "",
                "emule_enabled": False,
                "bt_max_download": 0,
                "bt_max_upload": 0,
            }

    @staticmethod
    def _new_task_ids(
        tasks: List[Dict[str, Any]],
        uri: str,
        destination: str,
        existing_task_ids: set[str],
    ) -> List[str]:
        """Find newly appeared URI matches, preferring the requested destination."""
        candidates = [
            task
            for task in tasks
            if task.get("id")
            and task.get("uri") == uri
            and task["id"] not in existing_task_ids
        ]
        destination_matches = [
            task for task in candidates if task.get("destination") == destination
        ]
        selected = destination_matches or candidates
        return [task["id"] for task in selected]

    def create_task(
        self,
        uri: str,
        destination: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a new download task using modern Download Station API.

        Note: The destination folder MUST already exist on the NAS.
        If no destination is provided, will use 'downloads' as default.
        """

        # Validate URI for SSRF protection
        if not self._validate_uri(uri):
            raise Exception(
                f"Invalid or blocked URI: {uri}\n"
                "Only http/https URLs are allowed. "
                "Internal/private network addresses are not permitted."
            )

        # Get valid destination if not provided
        if not destination:
            destination = self.get_default_destination()

        # ✅ VALIDATE DESTINATION EXISTS BEFORE CREATING TASK
        logger.info(f"Validating destination folder exists: {destination}")
        if not self._check_destination_exists(destination):
            # Get suggestions for existing folders
            common_destinations = self.get_common_destinations()
            available_suggestions = []
            for common_dest in common_destinations:
                if self._check_destination_exists(common_dest):
                    available_suggestions.append(common_dest)

            error_msg = f"Destination folder '{destination}' does not exist on the NAS."
            if available_suggestions:
                error_msg += f" Available folders: {', '.join(available_suggestions)}"
            else:
                error_msg += " Please create the 'downloads' folder first in File Station."

            raise Exception(error_msg)

        logger.info(f"Destination '{destination}' exists, proceeding with task creation")

        # Use the exact format captured from real NAS operation
        params = {
            "type": "url",
            "destination": destination,
            # `true` creates a preview list that the DSM UI later confirms via
            # Task.List.Polling; it does not create a download task by itself.
            "create_list": "false",
            "url": json.dumps([uri]),  # URL as JSON array
        }

        # Add optional authentication parameters if provided
        if username:
            params["username"] = username
        if password:
            params["password"] = password

        logger.debug("Creating task with real NAS format")
        logger.debug(f"URI: {uri}")
        logger.debug(f"Destination: {destination}")

        existing_task_ids: Optional[set[str]]
        try:
            existing_tasks = self.list_tasks(limit=100).get("tasks", [])
            existing_task_ids = {
                task["id"]
                for task in existing_tasks
                if task.get("id") and task.get("uri") == uri
            }
        except Exception as lookup_error:
            existing_task_ids = None
            logger.warning(
                "Could not capture task IDs before creation; ID synthesis will be skipped: %s",
                lookup_error,
            )

        try:
            data = self._make_request(self.task_api, self.task_version, "create", **params)
        except Exception as e:
            logger.warning(f"Create task failed: {e}")

            # Only a failed create request may fall back. Once v2 succeeds,
            # retrying creation can materialize the same download twice.
            if self.task_version != "1":
                try:
                    logger.info("Trying with DownloadStation2.Task v1")
                    fallback_params = {"uri": uri, "destination": destination}
                    if username:
                        fallback_params["username"] = username
                    if password:
                        fallback_params["password"] = password

                    data = self._make_request(self.task_api, "1", "create", **fallback_params)
                    logger.info("Create successful with v1")
                    return data
                except Exception as e2:
                    logger.warning(f"v1 also failed: {e2}")

            # Enhanced error message
            raise Exception(
                f"Task creation failed: {e}. Make sure the URL is valid and you have permission to create downloads."
            )

        task_ids = data.get("task_id", [])
        if isinstance(task_ids, str):
            task_ids = [task_ids]
        if not task_ids and existing_task_ids is not None:
            import time

            try:
                for _ in range(20):
                    tasks = self.list_tasks(limit=100).get("tasks", [])
                    task_ids = self._new_task_ids(
                        tasks,
                        uri,
                        destination,
                        existing_task_ids,
                    )
                    if task_ids:
                        break
                    time.sleep(0.25)
            except Exception as lookup_error:
                logger.warning(
                    "Task was created, but its materialized ID could not be resolved: %s",
                    lookup_error,
                )
        if task_ids:
            data = {**data, "task_id": task_ids}

        logger.info("Task created successfully!")
        logger.debug(f"Task IDs: {data.get('task_id', [])}")
        logger.debug(f"List IDs: {data.get('list_id', [])}")
        return data

    def delete_tasks(self, task_ids: List[str], force_complete: bool = False) -> Dict[str, Any]:
        """Delete download tasks."""
        params = {
            "id": json.dumps(task_ids),
            "force_complete": json.dumps(force_complete),
        }
        return self._make_request(self.task_api, self.task_version, "delete", **params)

    def pause_tasks(self, task_ids: List[str]) -> Dict[str, Any]:
        """Pause download tasks."""
        params = {"id": json.dumps(task_ids)}
        return self._make_request(self.task_api, self.task_version, "pause", **params)

    def resume_tasks(self, task_ids: List[str]) -> Dict[str, Any]:
        """Resume download tasks."""
        params = {"id": json.dumps(task_ids)}
        return self._make_request(self.task_api, self.task_version, "resume", **params)

    def get_statistics(self) -> Dict[str, Any]:
        """Get Download Station statistics."""
        try:
            data = self._make_request(self.stat_api, self.stat_version, "getinfo")
            return {
                "speed_download": data.get("speed_download", 0),
                "speed_upload": data.get("speed_upload", 0),
                "emule_speed_download": data.get("emule_speed_download", 0),
                "emule_speed_upload": data.get("emule_speed_upload", 0),
            }
        except Exception:
            # Fallback: calculate from task list
            try:
                tasks_data = self.list_tasks(limit=100)
                total_down_speed = sum(
                    task.get("speed_download", 0) for task in tasks_data.get("tasks", [])
                )
                total_up_speed = sum(
                    task.get("speed_upload", 0) for task in tasks_data.get("tasks", [])
                )

                return {
                    "speed_download": total_down_speed,
                    "speed_upload": total_up_speed,
                    "note": "Calculated from active tasks",
                }
            except Exception:
                return {"speed_download": 0, "speed_upload": 0, "error": "Statistics not available"}

    def _check_destination_exists(self, destination: str) -> bool:
        """Check if destination folder exists using FileStation API."""
        try:
            # Use FileStation API to check if folder exists
            request_params = {
                "api": "SYNO.FileStation.List",
                "version": "2",
                "method": "getinfo",
                "path": f"/{destination}",
            }
            data = self._send(requests.get, self.api_url, request_params)

            # Check if the request was successful and returned file info
            if data.get("success") and data.get("data", {}).get("files"):
                files = data["data"]["files"]
                if files and files[0].get("isdir"):
                    return True

            return False

        except Exception:
            # If we can't check, assume it doesn't exist
            return False

    def get_common_destinations(self) -> List[str]:
        """Get a list of commonly used destination folders.

        Returns common folder names that typically exist on Synology NAS.
        Note: Actual availability depends on your NAS configuration.
        """
        return [
            self.preferred_default_destination,  # Always try preferred first
            "video",  # Common for video content
            "music",  # Common for audio content
            "software",  # Common for applications/software
            "documents",  # Common for document files
            "photos",  # Common for image files
            "backup",  # Common for backup files
        ]

    def get_default_destination(self) -> str:
        """Get the best available default destination.

        Returns the preferred default destination if it exists,
        otherwise returns the first available common destination.
        """
        # First, try our preferred default
        if self._check_destination_exists(self.preferred_default_destination):
            return self.preferred_default_destination

        # Try other common destinations
        for dest in self.get_common_destinations()[1:]:  # Skip first since it's preferred
            if self._check_destination_exists(dest):
                logger.warning(
                    f"Preferred destination '{self.preferred_default_destination}' not found, using '{dest}'"
                )
                return dest

        # If nothing exists, return preferred anyway (will cause validation error later)
        logger.warning(
            f"No common destinations found, defaulting to '{self.preferred_default_destination}'"
        )
        return self.preferred_default_destination

    def set_default_destination(self, destination: str) -> bool:
        """Set the preferred default destination.

        Args:
            destination: The folder name to use as default

        Returns:
            True if the destination exists, False otherwise
        """
        exists = self._check_destination_exists(destination)

        if exists:
            self.preferred_default_destination = destination
            logger.info(f"Default destination set to '{destination}'")
        else:
            logger.warning(f"Destination '{destination}' does not exist, not setting as default")

        return exists

    def ensure_downloads_folder(self) -> bool:
        """Ensure the 'downloads' folder exists and is set as default.

        Returns:
            True if downloads folder exists or was created successfully
        """
        if self._check_destination_exists("downloads"):
            self.preferred_default_destination = "downloads"
            logger.info("'downloads' folder exists and is set as default")
            return True
        else:
            logger.warning("'downloads' folder does not exist. Please create it in File Station.")
            logger.info("Typical path: Control Panel > Shared Folder > Create > Name: 'downloads'")
            return False

    def list_downloaded_files(self, destination: Optional[str] = None) -> Dict[str, Any]:
        if not destination:
            destination = self.get_default_destination()

        logger.info(f"Listing downloaded files in: {destination}")

        try:
            request_params = {
                "api": "SYNO.FileStation.List",
                "version": "2",
                "method": "list",
                "folder_path": f"/{destination}",
            }
            data = self._send(requests.get, self.api_url, request_params)

            if data.get("success"):
                return data.get("data", {})
            else:
                error_code = data.get("error", {}).get("code", "unknown")
                error_msg = self._get_error_message(error_code)
                raise Exception(f"FileStation API error {error_code}: {error_msg}")

        except Exception as e:
            raise Exception(f"Could not list downloaded files: {scrub_secrets(e)}") from None
