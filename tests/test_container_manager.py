"""Container Manager module tests."""

import json
from unittest.mock import MagicMock, patch

import pytest


def _container():
    from container.synology_container import SynologyContainer

    return SynologyContainer(
        "https://nas.example.com:5001",
        "sid_xyz",
        verify_ssl=False,
        syno_token="tok_abc",
    )


def _successful_response(data=None):
    fake_response = MagicMock()
    fake_response.json.return_value = {"data": data or {}, "success": True}
    fake_response.raise_for_status = MagicMock()
    return fake_response


def _successful_stream_response():
    fake_response = MagicMock()
    fake_response.iter_content.return_value = [b"working\n", b"Exit Code: 0\n"]
    fake_response.raise_for_status = MagicMock()
    fake_response.close = MagicMock()
    return fake_response


@pytest.mark.parametrize(
    ("method_name", "api_method"),
    [
        ("get_container", "get"),
        ("start_container", "start"),
        ("stop_container", "stop"),
        ("restart_container", "restart"),
        ("get_container_resource", "get"),
    ],
)
def test_container_name_methods_quote_name_for_dsm(method_name, api_method):
    """Name-based Container Manager methods JSON-quote the container name."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_successful_response(),
    ) as post:
        result = getattr(container, method_name)("watchtower")

    assert result == {"data": {}, "success": True}

    sent_data = post.call_args.kwargs["data"]
    sent_headers = post.call_args.kwargs["headers"]

    assert sent_headers is not None
    assert sent_headers.get("X-SYNO-TOKEN") == "tok_abc"
    assert post.call_args.kwargs["timeout"] == 60

    expected_api = (
        "SYNO.Docker.Container.Resource"
        if method_name == "get_container_resource"
        else "SYNO.Docker.Container"
    )

    assert sent_data["api"] == expected_api
    assert sent_data["method"] == api_method
    assert sent_data["version"] == "1"
    assert sent_data["_sid"] == "sid_xyz"
    assert sent_data["name"] == '"watchtower"'


def test_container_list_wire_format_matches_dsm():
    """List sends Container Manager pagination and type filters."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_successful_response({"containers": []}),
    ) as post:
        result = container.list_containers(offset=5, limit=10, container_type="running")

    assert result == {"data": {"containers": []}, "success": True}

    sent_data = post.call_args.kwargs["data"]
    assert sent_data["api"] == "SYNO.Docker.Container"
    assert sent_data["method"] == "list"
    assert sent_data["version"] == "1"
    assert sent_data["_sid"] == "sid_xyz"
    assert sent_data["offset"] == "5"
    assert sent_data["limit"] == "10"
    assert sent_data["type"] == "running"


def test_container_resource_filters_requested_container():
    """Resource lookup returns only the requested container's resource entry."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_successful_response(
            {
                "resources": [
                    {"name": "watchtower", "cpu": 1.0},
                    {"name": "postgres", "cpu": 2.0},
                ]
            }
        ),
    ):
        result = container.get_container_resource("watchtower")

    assert result == {
        "data": {"resources": [{"name": "watchtower", "cpu": 1.0}]},
        "success": True,
    }


def test_container_delete_wire_format_matches_dsm():
    """Delete sends quoted name and force/preserve_profile flags."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_successful_response(),
    ) as post:
        container.delete_container("old-container", force=True, preserve_profile=False)

    sent_data = post.call_args.kwargs["data"]
    assert sent_data["api"] == "SYNO.Docker.Container"
    assert sent_data["method"] == "delete"
    assert sent_data["name"] == '"old-container"'
    assert sent_data["force"] == "true"
    assert sent_data["preserve_profile"] == "false"


@pytest.mark.parametrize(
    ("method_name", "api_method"),
    [
        ("get_project", "get"),
        ("start_project", "start_stream"),
        ("stop_project", "stop_stream"),
        ("restart_project", "restart_stream"),
        ("build_project", "build_stream"),
        ("clean_project", "clean"),
        ("delete_project", "delete"),
    ],
)
def test_project_name_methods_find_project_id_before_calling_dsm(method_name, api_method):
    """Project methods are name-based for MCP callers and ID-based for DSM."""
    container = _container()

    action_response = (
        _successful_stream_response()
        if api_method.endswith("_stream")
        else _successful_response()
    )
    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response(
                {
                    "abc-123": {
                        "id": "abc-123",
                        "name": "watchtower",
                        "path": "/volume1/docker/appdata/watchtower",
                    }
                }
            ),
            action_response,
        ],
    ) as post:
        result = getattr(container, method_name)("watchtower")

    expected_data = {"exit_code": 0} if api_method.endswith("_stream") else {}
    assert result == {"data": expected_data, "success": True}

    list_data = post.call_args_list[0].kwargs["data"]
    assert list_data["api"] == "SYNO.Docker.Project"
    assert list_data["method"] == "list"

    action_data = post.call_args_list[1].kwargs["data"]
    assert action_data["api"] == "SYNO.Docker.Project"
    assert action_data["method"] == api_method
    assert action_data["id"] == '"abc-123"'
    if api_method.endswith("_stream"):
        assert post.call_args_list[1].kwargs["stream"] is True
        assert post.call_args_list[1].kwargs["timeout"] == (15, 300)


def test_project_stream_failure_returns_structured_exit_code():
    """A non-zero Compose exit must not be reported as a successful lifecycle call."""
    container = _container()
    failed = MagicMock()
    failed.iter_content.return_value = [b"compose failed\nExit Code: 17\n"]
    failed.raise_for_status = MagicMock()
    failed.close = MagicMock()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            failed,
        ],
    ):
        result = container.build_project("media")

    assert result["success"] is False
    assert result["error"]["code"] == "stream_exit_17"


def test_project_stream_uses_final_exit_code_marker():
    """Only DSM's final exit marker determines the streamed operation result."""
    container = _container()
    failed = MagicMock()
    failed.iter_content.return_value = [
        b"build output mentioned Exit Code: 0\n",
        b"DSM final marker\nExit Code: 17\n",
    ]
    failed.raise_for_status = MagicMock()
    failed.close = MagicMock()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            failed,
        ],
    ):
        result = container.build_project("media")

    assert result["success"] is False
    assert result["error"]["code"] == "stream_exit_17"


def test_project_create_wire_format_matches_dsm():
    """Project creation follows DSM's create-empty-then-update flow."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"folders": [{"path": "/docker/media", "name": "media"}]}),
            _successful_response(),
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            _successful_response(),
        ],
    ) as post:
        result = container.create_project(
            name="media",
            share_path="/docker/media",
            content="services:\n  app:\n    image: caddy:alpine\n",
            enable_service_portal=True,
            service_portal_name="media",
            service_portal_port=8080,
            service_portal_protocol="https",
        )

    assert result == {"data": {}, "success": True}

    mkdir_data = post.call_args_list[0].kwargs["data"]
    assert mkdir_data["api"] == "SYNO.FileStation.CreateFolder"
    assert mkdir_data["method"] == "create"
    assert mkdir_data["folder_path"] == "/docker"
    assert mkdir_data["name"] == "media"
    assert mkdir_data["force_parent"] == "true"

    sent_data = post.call_args_list[1].kwargs["data"]
    assert sent_data["api"] == "SYNO.Docker.Project"
    assert sent_data["method"] == "create"
    assert sent_data["version"] == "1"
    assert sent_data["name"] == '"media"'
    assert sent_data["share_path"] == '"/docker/media"'
    assert sent_data["content"] == '""'
    assert sent_data["enable_service_portal"] == "true"
    assert sent_data["service_portal_name"] == '"media"'
    assert sent_data["service_portal_port"] == "8080"
    assert sent_data["service_portal_protocol"] == '"https"'

    list_data = post.call_args_list[2].kwargs["data"]
    assert list_data["method"] == "list"

    update_data = post.call_args_list[3].kwargs["data"]
    assert update_data["method"] == "update"
    assert update_data["id"] == '"abc-123"'
    assert update_data["content"] == "services:\n  app:\n    image: caddy:alpine\n"


def test_project_update_finds_project_id_before_updating():
    """Project updates find DSM's internal ID before posting compose content."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            _successful_response(),
        ],
    ) as post:
        result = container.update_project(
            name="media",
            content="services:\n  app:\n    image: caddy:latest\n",
            enable_service_portal=False,
        )

    assert result == {"data": {}, "success": True}

    update_data = post.call_args_list[1].kwargs["data"]
    assert update_data["api"] == "SYNO.Docker.Project"
    assert update_data["method"] == "update"
    assert update_data["id"] == '"abc-123"'
    assert update_data["content"] == "services:\n  app:\n    image: caddy:latest\n"
    assert update_data["enable_service_portal"] == "false"


def test_project_get_omits_compose_environment_and_secret_fields():
    """Read-only project details must not expose Compose or container credentials."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            _successful_response(
                {
                    "id": "abc-123",
                    "name": "media",
                    "content": "services:\n  app:\n    environment:\n      TOKEN: secret",
                    "containers": [
                        {
                            "name": "media-app",
                            "status": "running",
                            "env": ["TOKEN=secret"],
                            "password": "secret",
                        }
                    ],
                }
            ),
        ],
    ):
        result = container.get_project("media")

    # `env` is replaced by its variable names; values never reach the caller.
    assert result == {
        "success": True,
        "data": {
            "id": "abc-123",
            "name": "media",
            "containers": [
                {"name": "media-app", "status": "running", "env_keys": ["TOKEN"]}
            ],
        },
    }
    assert "secret" not in json.dumps(result)


def test_project_update_quotes_service_portal_params_like_create():
    """Portal name/protocol must be JSON-quoted on update, matching create."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            _successful_response(),
        ],
    ) as post:
        container.update_project(
            name="media",
            content="services:\n  app:\n    image: caddy:latest\n",
            enable_service_portal=True,
            service_portal_name="media",
            service_portal_port=8080,
            service_portal_protocol="https",
        )

    update_data = post.call_args_list[1].kwargs["data"]
    assert update_data["enable_service_portal"] == "true"
    assert update_data["service_portal_name"] == '"media"'
    assert update_data["service_portal_port"] == "8080"
    assert update_data["service_portal_protocol"] == '"https"'


def _response_with_data(data):
    """Build a success response whose `data` is exactly `data` (no falsy coercion)."""
    fake_response = MagicMock()
    fake_response.json.return_value = {"data": data, "success": True}
    fake_response.raise_for_status = MagicMock()
    return fake_response


@pytest.mark.parametrize(
    "data",
    [
        [{"id": "x", "name": "other"}],  # DSM returns a list
        None,  # DSM returns null
        "unexpected",  # DSM returns something else entirely
    ],
)
def test_project_id_lookup_tolerates_non_dict_data(data):
    """A list/None/other project payload yields a structured not-found, not a crash."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_response_with_data(data),
    ):
        result = container.get_project("missing")

    assert result["success"] is False
    assert result["error"]["code"] == "not_found"


def test_image_prune_removes_only_unreferenced_images():
    """Pruning preserves container image references and deletes the rest."""
    container = _container()

    with patch.object(
        container,
        "list_containers",
        return_value={
            "success": True,
            "data": {"containers": [{"image": "caddy:alpine"}]},
        },
    ), patch.object(
        container,
        "list_images",
        return_value={
            "success": True,
            "data": {
                "images": [
                    {"id": "sha256:used", "repository": "caddy", "tags": ["alpine"]},
                    {"id": "sha256:unused", "repository": "nginx", "tags": ["latest"]},
                    {"id": "sha256:dangling", "repository": "caddy", "tags": ["<none>"]},
                ]
            },
        },
    ), patch.object(
        container,
        "_make_request",
        return_value={"success": True},
    ) as request:
        result = container.prune_images()

    assert result["success"] is True
    assert result["data"]["mode"] == "api"
    assert result["data"]["deleted"] == ["nginx:latest"]
    assert result["data"]["skipped"] == ["caddy:<none>"]
    assert request.call_count == 1
    assert request.call_args.args == ("SYNO.Docker.Image", 1, "delete")
    assert request.call_args.kwargs == {"name": "nginx", "tag": "latest"}


def test_image_prune_preview_is_read_only_and_reports_candidates():
    from container.synology_container import SynologyContainer

    container = SynologyContainer("https://nas.example.com:5001", "sid_xyz")
    containers = {"success": True, "data": {"containers": [{"image": "nginx:latest"}]}}
    images = {
        "success": True,
        "data": {
            "images": [
                {"repository": "nginx", "tags": ["latest"]},
                {"repository": "caddy", "tags": ["alpine"]},
                {"repository": "dangling", "tags": ["<none>"]},
            ]
        },
    }
    with patch.object(container, "list_containers", return_value=containers) as list_containers, patch.object(
        container, "list_images", return_value=images
    ) as list_images, patch.object(container, "_make_request") as request:
        result = container.preview_image_prune()

    assert result == {
        "success": True,
        "data": {
            "mode": "preview",
            "candidates": ["caddy:alpine"],
            "skipped": ["dangling:<none>"],
            "errors": [],
        },
    }
    list_containers.assert_called_once()
    list_images.assert_called_once()
    request.assert_not_called()


def test_image_prune_protects_digest_referenced_repository():
    from container.synology_container import SynologyContainer

    container = SynologyContainer("https://nas.example.com:5001", "sid_xyz")
    with patch.object(container, "list_containers", return_value={"success": True, "data": {"containers": [{"image": "nginx@sha256:" + "a" * 64}]}}), patch.object(
        container, "list_images", return_value={"success": True, "data": {"images": [{"repository": "nginx", "tags": ["latest", "old"]}]}}
    ):
        result = container.preview_image_prune()
    assert result["data"]["candidates"] == []


def test_image_prune_protects_digest_repository_with_registry_port_and_tag():
    """Digest references protect all tags while preserving registry ports."""
    container = _container()
    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": [{"image": "registry.example:5000/nginx:stable@sha256:" + "b" * 64}]}},
    ), patch.object(
        container,
        "list_images",
        return_value={
            "success": True,
            "data": {"images": [{"repository": "registry.example:5000/nginx", "tags": ["stable", "old"]}]},
        },
    ):
        result = container.preview_image_prune()
    assert result["data"]["candidates"] == []


def test_image_prune_canonicalizes_implicit_latest_and_library_aliases():
    container = _container()
    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": [{"image": "docker.io/library/nginx:latest"}, {"image": "busybox"}]}},
    ), patch.object(
        container,
        "list_images",
        return_value={
            "success": True,
            "data": {"images": [
                {"repository": "nginx", "tags": ["latest", "old"]},
                {"repository": "docker.io/library/busybox", "tags": ["latest"]},
                {"repository": "redis", "tags": ["7"]},
            ]},
        },
    ):
        result = container.preview_image_prune()
    assert result["data"]["candidates"] == ["nginx:old", "redis:7"]


def test_image_prune_normalizes_legacy_index_docker_io_alias():
    """index.docker.io and docker.io references protect the same images."""
    container = _container()
    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": [{"image": "index.docker.io/library/nginx:latest"}]}},
    ), patch.object(
        container,
        "list_images",
        return_value={"success": True, "data": {"images": [{"repository": "nginx", "tags": ["latest"]}]}},
    ):
        result = container.preview_image_prune()
    assert result["data"]["candidates"] == []


@pytest.mark.parametrize("reference", ["sha256:" + "a" * 64, "nginx:", "nginx@sha256:not-a-digest"])
def test_image_prune_fails_closed_on_bare_or_unparseable_container_reference(reference):
    container = _container()
    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": [{"image": reference}]}},
    ), patch.object(
        container,
        "list_images",
        return_value={"success": True, "data": {"images": [{"repository": "nginx", "tags": ["latest"]}]}},
    ), patch.object(container, "_make_request") as request:
        result = container.prune_images()
    assert result["success"] is False
    assert result["error"]["code"] == "unsafe_prune"
    request.assert_not_called()


def test_image_prune_reports_partial_deletion_results():
    container = _container()
    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": []}},
    ), patch.object(
        container,
        "list_images",
        return_value={
            "success": True,
            "data": {"images": [{"repository": "nginx", "tags": ["old", "older"]}]},
        },
    ), patch.object(
        container,
        "_make_request",
        side_effect=[
            {"success": False, "error": {"code": "delete_failed", "message": "busy"}},
            {"success": True},
        ],
    ) as request:
        result = container.prune_images()

    assert result["success"] is False
    assert result["error"] == {"code": "partial_prune", "message": "Some unused images could not be deleted"}
    assert result["data"]["deleted"] == ["nginx:older"]
    assert result["data"]["errors"] == [{"image": "nginx:old", "error": {"code": "delete_failed", "message": "busy"}}]
    assert request.call_count == 2


def test_image_prune_fails_closed_on_malformed_image_inventory():
    """Malformed image records never result in deletion requests."""
    container = _container()
    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": []}},
    ), patch.object(
        container,
        "list_images",
        return_value={"success": True, "data": {"images": [{"repository": "nginx", "tags": "latest"}]}},
    ), patch.object(container, "_make_request") as request:
        result = container.prune_images()
    assert result["success"] is False
    assert result["error"]["code"] == "unsafe_prune"
    request.assert_not_called()


def test_image_prune_fails_closed_on_malformed_container_inventory():
    """Malformed container inventories stop pruning before image lookup."""
    container = _container()
    with patch.object(container, "list_containers", return_value={"success": True, "data": {}}), patch.object(
        container, "list_images"
    ) as images:
        result = container.preview_image_prune()
    assert result["success"] is False
    assert result["error"]["code"] == "unsafe_prune"
    images.assert_not_called()


def test_image_prune_fails_closed_when_container_references_are_missing():
    """Pruning never deletes images when the container inventory is incomplete."""
    container = _container()

    with patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": [{"name": "broken"}]}},
    ), patch.object(
        container,
        "list_images",
        return_value={"success": True, "data": {"images": [{"repository": "nginx", "tags": ["latest"]}]}},
    ):
        result = container.prune_images()

    assert result["success"] is False
    assert result["error"]["code"] == "unsafe_prune"


def test_image_methods_wire_format_matches_dsm():
    """Image tools expose local image list/get/delete and pull."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"images": []}),
            _successful_response(),
            _successful_response(
                {
                    "images": [
                        {
                            "id": "sha256:caddy",
                            "repository": "caddy",
                            "tags": ["alpine"],
                        }
                    ]
                }
            ),
            _successful_response(),
            _successful_response({"task_id": "pull-1"}),
        ],
    ) as post:
        assert container.list_images(offset=2, limit=5) == {
            "data": {"images": []},
            "success": True,
        }
        container.get_image("caddy", tag="alpine")
        container.delete_image("caddy", tag="alpine")
        container.pull_image("caddy", tag="alpine")

    list_data = post.call_args_list[0].kwargs["data"]
    assert list_data["api"] == "SYNO.Docker.Image"
    assert list_data["method"] == "list"
    assert list_data["limit"] == "5"
    assert list_data["offset"] == "2"

    get_data = post.call_args_list[1].kwargs["data"]
    assert get_data["method"] == "get"
    assert get_data["image"] == "caddy:alpine"
    assert "name" not in get_data
    assert "tag" not in get_data

    delete_lookup_data = post.call_args_list[2].kwargs["data"]
    assert delete_lookup_data["method"] == "list"
    assert delete_lookup_data["limit"] == "-1"

    delete_data = post.call_args_list[3].kwargs["data"]
    assert delete_data["method"] == "delete"
    assert delete_data["name"] == "caddy"
    assert delete_data["tag"] == "alpine"
    assert "images" not in delete_data

    pull_data = post.call_args_list[4].kwargs["data"]
    assert pull_data["method"] == "pull_start"
    assert pull_data["repository"] == "caddy"
    assert pull_data["tag"] == "alpine"


def test_registry_methods_wire_format_matches_dsm():
    """Registry tools expose registry list, search, tags, and download."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"registries": []}),
            _successful_response({"data": []}),
            _successful_response({"tags": ["latest"]}),
            _successful_response({"task_id": "pull-1"}),
        ],
    ) as post:
        container.list_registries()
        container.search_registry("postgres", offset=10, limit=25)
        container.list_registry_tags("postgres", offset=5, limit=10)
        container.pull_image("postgres", tag="16")

    assert post.call_args_list[0].kwargs["data"]["api"] == "SYNO.Docker.Registry"
    assert post.call_args_list[0].kwargs["data"]["method"] == "get"

    search_data = post.call_args_list[1].kwargs["data"]
    assert search_data["api"] == "SYNO.Docker.Registry"
    assert search_data["method"] == "search"
    assert search_data["q"] == "postgres"
    assert search_data["offset"] == "10"
    assert search_data["limit"] == "25"
    assert search_data["page_size"] == "25"

    tags_data = post.call_args_list[2].kwargs["data"]
    assert tags_data["method"] == "tags"
    assert tags_data["version"] == "2"
    assert tags_data["repository"] == "postgres"
    assert "name" not in tags_data
    assert tags_data["offset"] == "5"
    assert tags_data["limit"] == "10"

    download_data = post.call_args_list[3].kwargs["data"]
    assert download_data["api"] == "SYNO.Docker.Image"
    assert download_data["method"] == "pull_start"
    assert download_data["repository"] == "postgres"
    assert download_data["tag"] == "16"


def test_network_methods_wire_format_matches_dsm():
    """Network tools expose list/get/create/delete by name."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response(
                {"network": [{"id": "net-1", "name": "app_net", "driver": "bridge"}]}
            ),
            _successful_response(
                {"network": [{"id": "net-1", "name": "app_net", "driver": "bridge"}]}
            ),
            _successful_response(),
            _successful_response(
                {"network": [{"id": "net-1", "name": "app_net", "driver": "bridge"}]}
            ),
            _successful_response(),
        ],
    ) as post:
        container.list_networks()
        assert container.get_network("app_net") == {
            "data": {"network": {"id": "net-1", "name": "app_net", "driver": "bridge"}},
            "success": True,
        }
        container.create_network(
            "app_net",
            subnet="172.28.0.0/16",
            gateway="172.28.0.1",
            ip_range="172.28.5.0/24",
            enable_ipv6=True,
        )
        container.delete_network("app_net")

    assert post.call_args_list[0].kwargs["data"]["api"] == "SYNO.Docker.Network"
    assert post.call_args_list[0].kwargs["data"]["method"] == "list"

    create_data = post.call_args_list[2].kwargs["data"]
    assert create_data["method"] == "create"
    assert create_data["name"] == "app_net"
    assert create_data["driver"] == "bridge"
    assert create_data["subnet"] == "172.28.0.0/16"
    assert create_data["gateway"] == "172.28.0.1"
    assert create_data["iprange"] == "172.28.5.0/24"
    assert create_data["enable_ipv6"] == "true"

    delete_lookup_data = post.call_args_list[3].kwargs["data"]
    assert delete_lookup_data["method"] == "list"

    delete_data = post.call_args_list[4].kwargs["data"]
    assert delete_data["method"] == "remove"
    assert json.loads(delete_data["networks"]) == [
        {"id": "net-1", "name": "app_net", "driver": "bridge"}
    ]


def test_container_logs_wire_format_matches_dsm():
    """Logs use the same filter payload as DSM's Container Manager UI."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_successful_response({"logs": []}),
    ) as post:
        container.get_container_logs("watchtower", since="2026-06-13T00:00:00")

    sent_data = post.call_args.kwargs["data"]
    assert sent_data["api"] == "SYNO.Docker.Container.Log"
    assert sent_data["method"] == "get"
    assert sent_data["version"] == "1"
    assert sent_data["name"] == '"watchtower"'
    assert sent_data["from"] == '"2026-06-13T00:00:00"'
    assert sent_data["to"] == '""'
    assert sent_data["level"] == '""'
    assert sent_data["keyword"] == '""'
    assert sent_data["sort_dir"] == '"DESC"'
    assert sent_data["offset"] == "0"
    assert sent_data["limit"] == "1000"
    assert "timestamps" not in sent_data


def test_container_logs_forwards_custom_offset_and_limit():
    """Caller-supplied offset/limit override the DSM pagination defaults."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        return_value=_successful_response({"logs": []}),
    ) as post:
        container.get_container_logs("watchtower", offset=200, limit=50)

    sent_data = post.call_args.kwargs["data"]
    assert sent_data["offset"] == "200"
    assert sent_data["limit"] == "50"


def test_container_tools_are_registered():
    """MCP exposes the container operations."""
    from mcp_server import SynologyMCPServer

    server = SynologyMCPServer()
    names = {tool.name for tool in server._get_tool_definitions()}

    assert {
        "synology_container_list",
        "synology_container_get",
        "synology_container_start",
        "synology_container_stop",
        "synology_container_restart",
        "synology_container_delete",
        "synology_container_logs",
        "synology_container_resource",
        "synology_container_project_list",
        "synology_container_project_get",
        "synology_container_project_create",
        "synology_container_project_update",
        "synology_container_project_start",
        "synology_container_project_stop",
        "synology_container_project_restart",
        "synology_container_project_build",
        "synology_container_project_clean",
        "synology_container_project_delete",
        "synology_container_image_list",
        "synology_container_image_get",
        "synology_container_image_delete",
        "synology_container_image_prune",
        "synology_container_image_prune_preview",
        "synology_container_health_summary",
        "synology_container_disk_usage",
        "synology_container_image_pull",
        "synology_container_registry_list",
        "synology_container_registry_search",
        "synology_container_registry_tags",
        "synology_container_registry_download",
        "synology_container_network_list",
        "synology_container_network_get",
        "synology_container_network_create",
        "synology_container_network_delete",
    }.issubset(names)

    assert "synology_container_api_call" not in names


def test_project_tool_schemas_require_handler_inputs():
    """Schema-valid project writes must include every directly indexed argument."""
    from mcp_server import SynologyMCPServer

    server = SynologyMCPServer()
    tools = {tool.name: tool for tool in server._get_tool_definitions()}

    assert tools["synology_container_project_create"].input_schema["required"] == [
        "name",
        "share_path",
        "content",
    ]
    assert tools["synology_container_project_update"].input_schema["required"] == [
        "name",
        "content",
    ]


@pytest.mark.asyncio
async def test_project_stream_operation_keeps_event_loop_responsive():
    """A blocked DSM stream runs outside the MCP event loop."""
    import asyncio
    import threading

    from mcp_server import SynologyMCPServer

    server = SynologyMCPServer()
    container = MagicMock()
    started = threading.Event()
    release = threading.Event()

    def blocking_build(name):
        assert name == "media"
        started.set()
        release.wait(timeout=1)
        return {"success": True, "data": {"exit_code": 0}}

    container.build_project.side_effect = blocking_build

    with (
        patch.object(server, "_get_base_url", return_value="https://nas.example.com:5001"),
        patch.object(server, "_get_container", return_value=container),
    ):
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        task = asyncio.create_task(
            server._handle_container_call({"name": "media"}, method_name="project_build")
        )
        try:
            await asyncio.sleep(0.02)
            assert started.is_set()
            assert loop.time() - started_at < 0.5
        finally:
            release.set()
        result = await task

    assert json.loads(result[0].text)["success"] is True


@pytest.mark.asyncio
async def test_legacy_single_nas_auto_login_registers_default_name():
    """Legacy single-NAS config should match synology_list_nas' default name."""
    from mcp_server import SynologyMCPServer

    server = SynologyMCPServer()
    auth = MagicMock()
    auth.login.return_value = {"success": True, "data": {"sid": "sid_xyz", "synotoken": "tok_abc"}}

    with (
        patch("mcp_server.SynologyAuth", return_value=auth),
        patch("mcp_server.config") as fake_config,
    ):
        fake_config.auto_login = True
        fake_config.has_synology_credentials.return_value = True
        fake_config.get_nas_names.return_value = []
        fake_config.get_synology_config.return_value = {
            "base_url": "http://nas.example.com:5000/",
            "username": "user",
            "password": "pass",
        }
        fake_config.verify_ssl = False
        fake_config.debug = False

        await server._auto_login_if_configured()

    assert server.nas_name_map["default"] == "http://nas.example.com:5000"


def test_container_health_summary_is_compact_and_read_only():
    container = _container()
    with patch.object(container, "list_containers", return_value={"success": True, "data": {"containers": [{"name": "plex", "status": "running", "health": "healthy", "restartCount": 2, "image": "plex:latest"}]}}):
        assert container.health_summary() == {"success": True, "data": {"count": 1, "containers": [{"name": "plex", "status": "running", "health": "healthy", "restart_count": 2, "image": "plex:latest"}]}}


def test_container_disk_usage_uses_read_only_api_calls():
    container = _container()
    with patch.object(container, "list_images", return_value={"success": True, "data": {"images": [{"size": 100}]}}), patch.object(
        container, "list_containers", return_value={"success": True, "data": {"containers": [{"size": 20}]}}
    ):
        result = container.disk_usage()
    assert result["success"] is True
    assert result["data"]["mode"] == "api"
    assert result["data"]["images"]["size_bytes"] == 100
    assert result["data"]["containers"]["size_bytes"] == 20


def test_container_disk_usage_rejects_null_inventory_payloads():
    container = _container()
    with patch.object(container, "list_images", return_value={"success": True, "data": None}), patch.object(
        container, "list_containers", return_value={"success": True, "data": None}
    ):
        result = container.disk_usage()
    assert result == {
        "success": False,
        "error": {"code": "invalid_inventory", "message": "DSM returned an invalid Container Manager inventory"},
    }


@pytest.mark.parametrize("payload", [None, []])
def test_container_disk_usage_rejects_non_dictionary_image_payloads(payload):
    container = _container()
    with patch.object(container, "list_images", return_value={"success": True, "data": payload}), patch.object(
        container, "list_containers", return_value={"success": True, "data": {"containers": []}}
    ):
        result = container.disk_usage()
    assert result["success"] is False
    assert result["error"]["code"] == "invalid_inventory"


def test_container_disk_usage_rejects_non_dictionary_container_payload():
    container = _container()
    with patch.object(container, "list_images", return_value={"success": True, "data": {"images": []}}), patch.object(
        container, "list_containers", return_value={"success": True, "data": None}
    ):
        result = container.disk_usage()
    assert result["success"] is False
    assert result["error"]["code"] == "invalid_inventory"


@pytest.mark.parametrize(
    ("image_sizes", "container_sizes", "expected_images", "expected_containers"),
    [
        ([100, "20", "1.5", True, -3, "invalid"], ["4.5", False, None], 121, 4),
    ],
)
def test_container_disk_usage_coerces_numeric_sizes(
    image_sizes, container_sizes, expected_images, expected_containers
):
    container = _container()
    with patch.object(
        container,
        "list_images",
        return_value={"success": True, "data": {"images": [{"size": size} for size in image_sizes]}},
    ), patch.object(
        container,
        "list_containers",
        return_value={"success": True, "data": {"containers": [{"size": size} for size in container_sizes]}},
    ):
        result = container.disk_usage()

    assert result["data"]["images"]["size_bytes"] == expected_images
    assert result["data"]["containers"]["size_bytes"] == expected_containers


def test_container_health_summary_rejects_non_dictionary_inventory_payload():
    container = _container()
    with patch.object(container, "list_containers", return_value={"success": True, "data": None}):
        result = container.health_summary()
    assert result["success"] is False
    assert result["error"]["code"] == "invalid_inventory"


@pytest.mark.parametrize("containers", [None, "running", {"name": "plex"}])
def test_container_health_summary_rejects_non_list_containers_field(containers):
    container = _container()
    with patch.object(container, "list_containers", return_value={"success": True, "data": {"containers": containers}}):
        result = container.health_summary()
    assert result["success"] is False
    assert result["error"]["code"] == "invalid_inventory"


def test_project_update_omits_container_environment_from_response():
    """DSM echoes full container inspect output on update; env values must not reach the caller."""
    container = _container()

    with patch(
        "utils.synology_api.requests.post",
        side_effect=[
            _successful_response({"abc-123": {"id": "abc-123", "name": "media"}}),
            _successful_response(
                {
                    "id": "abc-123",
                    "name": "media",
                    "content": "services:\n  app:\n    environment:\n      TOKEN: secret",
                    "containers": [
                        {
                            "Name": "/media-app",
                            "Config": {"Image": "caddy:latest", "Env": ["TOKEN=secret", "DB_PASSWORD=secret"]},
                        }
                    ],
                }
            ),
        ],
    ):
        result = container.update_project(name="media", content="services: {}\n")

    assert result["success"] is True
    assert "secret" not in json.dumps(result)
    assert result["data"]["containers"][0]["Config"]["Image"] == "caddy:latest"


def test_unbounded_inventory_opts_out_of_the_session_retry():
    """A whole-inventory list must not be repeated after a session error.

    The shared client reissues a request once when DSM answers 106/107/119.
    For an unbounded list that would do DSM's expensive work twice (#157), so
    `limit=-1` opts out and a bounded page keeps the retry.
    """
    container = _container()
    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs)
        return {"success": True, "data": {}}

    container._api = MagicMock()
    container._api.post.side_effect = capture

    container.list_containers(limit=-1)
    container.list_containers(offset=0, limit=50)
    container.list_images(limit=-1)
    container.list_images(offset=0, limit=50)

    assert [c.get("session_retry") for c in calls] == [False, True, False, True]


def test_no_reissue_still_recovers_the_session():
    """session_retry=False skips the expensive reissue, never the relogin.

    Skipping the relogin too would strand every later call on the dead SID:
    the shared client is cached per base_url and nothing else refreshes it.
    """
    from utils.synology_api import SynologyAPIClient

    client = SynologyAPIClient("https://nas.example.com:5001", "dead-sid", syno_token="old")
    expired = {"success": False, "error": {"code": 106}}
    with patch.object(client, "_do_request", return_value=expired) as do_request, patch(
        "utils.synology_api._try_relogin", return_value=("fresh-sid", "new-token")
    ) as relogin:
        result = client.request(
            "SYNO.Docker.Container", "list", 1, None, use_post=True, session_retry=False
        )

    assert result["error"]["code"] == 106  # the caller sees the failure
    relogin.assert_called_once()  # the session is recovered regardless
    assert do_request.call_count == 1  # ...but the call is not repeated
    assert client.session_id == "fresh-sid"


def test_the_reissue_still_happens_by_default():
    """A bounded call keeps the whole recovery: relogin, then retry once."""
    from utils.synology_api import SynologyAPIClient

    client = SynologyAPIClient("https://nas.example.com:5001", "dead-sid", syno_token="old")
    expired = {"success": False, "error": {"code": 106}}
    ok = {"success": True, "data": {}}
    with patch.object(client, "_do_request", side_effect=[expired, ok]) as do_request, patch(
        "utils.synology_api._try_relogin", return_value=("fresh-sid", "new-token")
    ) as relogin:
        result = client.request("SYNO.Docker.Container", "list", 1, None, use_post=True)

    assert result["success"] is True
    relogin.assert_called_once()
    assert do_request.call_count == 2
