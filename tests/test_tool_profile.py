"""Opt-in tool profiles: which tools exist at all.

Filtering happens at registration, so a withheld tool is absent from
tools/list and cannot be called. Every `ToolSpec` carries its annotations, so
there is no unclassified path that a profile could hide.
"""

import sys
from pathlib import Path

import mcp.types as types
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from config import config  # noqa: E402
from mcp_server import SynologyMCPServer  # noqa: E402
from tools import ADDITIVE, ALL_TOOLS, LOGIN_TOOL, LOGOUT_TOOL, ToolSpec  # noqa: E402

_ANNOTATIONS = {
    spec.name: spec.annotations
    for spec in (*ALL_TOOLS, LOGIN_TOOL, LOGOUT_TOOL)
}


def server_for(profile, monkeypatch):
    monkeypatch.setattr(config, "tool_profile", profile)
    return SynologyMCPServer()


class TestProfiles:
    def test_full_exposes_everything(self, monkeypatch):
        srv = server_for("full", monkeypatch)
        names = set(srv._tool_registry)
        assert "delete" in names
        assert "list_directory" in names
        assert srv._withheld_tools == 0

    def test_read_only_hides_everything_that_writes(self, monkeypatch):
        # Force the no-credentials branch so login/logout are registered, as
        # they are on CI and on any deployment without stored credentials.
        monkeypatch.setattr(config, "has_synology_credentials", lambda: False)
        srv = server_for("read_only", monkeypatch)
        names = set(srv._tool_registry)
        session_tools = {"synology_login", "synology_logout"}
        assert session_tools <= names
        for name in names - session_tools:
            assert _ANNOTATIONS[name].read_only_hint is True, name
        assert "delete" not in names
        assert "create_directory" not in names
        assert "list_directory" in names
        assert srv._withheld_tools > 0

    def test_no_destructive_keeps_additive_hides_destructive(self, monkeypatch):
        srv = server_for("no_destructive", monkeypatch)
        names = set(srv._tool_registry)
        for name in names:
            assert _ANNOTATIONS[name].destructive_hint is not True, name
        assert "delete" not in names
        assert "create_directory" in names
        assert "list_directory" in names

    def test_no_destructive_cannot_grant_access(self, monkeypatch):
        names = set(server_for("no_destructive", monkeypatch)._tool_registry)
        assert not names & {
            "synology_create_user",
            "synology_add_user_to_group",
            "synology_set_user_permissions",
            "synology_autoblock_allow_add",
            "synology_target_map_lun",
            "synology_reverse_proxy_create",
        }

    def test_profiles_are_nested(self, monkeypatch):
        full = set(server_for("full", monkeypatch)._tool_registry)
        no_dest = set(server_for("no_destructive", monkeypatch)._tool_registry)
        read_only = set(server_for("read_only", monkeypatch)._tool_registry)
        assert read_only <= no_dest <= full

    def test_session_tools_survive_read_only(self, monkeypatch):
        # With auto-login off, login is the only way a client can read anything;
        # a read-only profile must not hide it.
        monkeypatch.setattr(config, "auto_login", False)
        srv = server_for("read_only", monkeypatch)
        assert "synology_login" in srv._tool_registry
        assert "synology_logout" in srv._tool_registry
        assert "delete" not in srv._tool_registry

    def test_unknown_profile_falls_back_to_full(self, monkeypatch):
        srv = server_for("YOLO", monkeypatch)
        assert srv.tool_profile == "full"
        assert "delete" in srv._tool_registry

    def test_annotations_are_required_at_construction(self):
        # The old name table failed at registration; now a spec cannot exist
        # without a classification at all.
        with pytest.raises(TypeError):
            ToolSpec("brand_new_tool", "d", {"type": "object"}, lambda a: a)

    def test_incomplete_hints_are_withheld_by_no_destructive(self, monkeypatch):
        # destructive_hint=None means the protocol default (destructive).
        srv = server_for("no_destructive", monkeypatch)
        before = srv._withheld_tools
        srv._register_tool(
            ToolSpec(
                "incomplete_write", "d", {"type": "object"},
                lambda a: a, types.ToolAnnotations(read_only_hint=False),
            )
        )
        assert "incomplete_write" not in srv._tool_registry
        assert srv._withheld_tools == before + 1

    def test_a_new_spec_is_still_filtered_by_profile(self, monkeypatch):
        srv = server_for("read_only", monkeypatch)
        before = srv._withheld_tools
        srv._register_tool(
            ToolSpec("brand_new_tool", "d", {"type": "object"}, lambda a: a, ADDITIVE)
        )
        assert "brand_new_tool" not in srv._tool_registry
        assert srv._withheld_tools == before + 1


def test_no_destructive_refuses_an_escalated_additive_call(monkeypatch):
    """A listed additive tool that turns destructive through its arguments is refused.

    Registration filters on annotations, so an additive tool survives
    `no_destructive`; `risk_for` then escalates it per call. Dispatch has to
    apply the profile as well, or the profile's promise does not hold. No
    shipped tool has that shape today, so the escalation is injected.
    """
    import asyncio

    import tool_policy
    from mcp_server import ToolFailureError
    from tests.test_confirmation_flow import FakeContext

    monkeypatch.setattr(tool_policy, "_OVERWRITE_TOOLS", frozenset({"escalating_additive"}))
    calls = []

    async def reached(arguments):
        calls.append(arguments)
        return ["reached the handler"]

    srv = server_for("no_destructive", monkeypatch)
    srv._register_tool(
        ToolSpec("escalating_additive", "d", {"type": "object"}, reached, ADDITIVE)
    )
    assert "escalating_additive" in srv._tool_registry  # additive: listed
    with pytest.raises(ToolFailureError, match="does not allow"):
        asyncio.run(
            srv._dispatch_tool(
                "escalating_additive",
                {"path": "/media/a.bin", "overwrite": True},
                FakeContext(),
            )
        )
    assert calls == []  # refused before the handler ran, not after it

    # The same tool without the escalating argument stays additive and must run:
    # without this half, a guard that refuses every call under a restricted
    # profile would still satisfy the assertion above.
    result = asyncio.run(
        srv._dispatch_tool("escalating_additive", {"path": "/media/a.bin"}, FakeContext())
    )
    assert result == ["reached the handler"]
    assert len(calls) == 1


class TestDisabledDomains:
    """MCP_DISABLED_TOOL_DOMAINS withholds a whole domain at registration."""

    def test_disabling_container_withholds_only_container_tools(self, monkeypatch):
        monkeypatch.setattr(config, "disabled_tool_domains", ("container",))
        # Force the no-credentials branch so login/logout are registered, as
        # they are on CI and on any deployment without stored credentials.
        monkeypatch.setattr(config, "has_synology_credentials", lambda: False)
        srv = SynologyMCPServer()
        names = set(srv._tool_registry)

        assert "synology_container_health_summary" not in names
        assert "synology_container_list" not in names
        # The rest of the catalog is untouched, and the session tools survive:
        # without them a server with auto-login off could not log in at all.
        assert "list_directory" in names
        assert "synology_status" in names
        assert "synology_login" in names

    def test_a_disabled_tool_is_absent_not_just_blocked(self, monkeypatch):
        monkeypatch.setattr(config, "disabled_tool_domains", ("container",))
        srv = SynologyMCPServer()
        # Absent from the registry is the point: the profile filter's contract is
        # that a withheld tool is not listed and cannot be called.
        assert not any(n.startswith("synology_container_") for n in srv._tool_registry)

    def test_unknown_domain_aborts_startup(self, monkeypatch):
        monkeypatch.setattr(config, "disabled_tool_domains", ("contaner",))
        with pytest.raises(ValueError, match="contaner"):
            SynologyMCPServer()

    def test_several_domains_and_no_leak_between_them(self, monkeypatch):
        monkeypatch.setattr(config, "disabled_tool_domains", ("container", "nfs"))
        names = set(SynologyMCPServer()._tool_registry)
        assert not any(n.startswith("synology_container_") for n in names)
        assert not any(n.startswith("synology_nfs_") for n in names)
        assert "list_directory" in names

    def test_empty_withholds_nothing_and_one_domain_withholds_exactly_its_tools(self, monkeypatch):
        from tools import DOMAINS

        # Pin the profile: without it a documented MCP_TOOL_PROFILE=read_only
        # withholds part of the container domain first and the deltas below
        # no longer hold, while both filters are behaving correctly.
        monkeypatch.setattr(config, "tool_profile", "full")
        monkeypatch.setattr(config, "disabled_tool_domains", ())
        baseline = SynologyMCPServer()
        base_names = set(baseline._tool_registry)
        base_withheld = baseline._withheld_tools

        monkeypatch.setattr(config, "disabled_tool_domains", ("container",))
        filtered = SynologyMCPServer()
        # Exactly the domain's tools go away, and exactly that many are counted
        # as withheld -- so the filter neither leaks a tool nor over-reaches.
        assert base_names - set(filtered._tool_registry) == {
            s.name for s in DOMAINS["container"]
        }
        assert filtered._withheld_tools == base_withheld + len(DOMAINS["container"])


def test_domains_partition_the_catalog():
    """DOMAINS is a second table over the catalog; its coverage must not drift.

    A new `tools/foo.py` added to `_ALL` but not to DOMAINS would silently
    become undisableable: `MCP_DISABLED_TOOL_DOMAINS=foo` would abort as an
    unknown domain and the README table would go stale, with nothing failing.
    """
    from tools import ALL_TOOLS, DOMAINS, LOGIN_TOOL, LOGOUT_TOOL

    catalog = [s.name for s in ALL_TOOLS] + [LOGIN_TOOL.name, LOGOUT_TOOL.name]
    in_domains = [s.name for specs in DOMAINS.values() for s in specs]
    assert sorted(in_domains) == sorted(catalog), "DOMAINS does not cover the catalog exactly"
    assert len(in_domains) == len(set(in_domains)), "a spec appears in two domains"


def test_startup_log_names_each_filter_separately(monkeypatch, caplog):
    """The two withholding causes must stay distinguishable in the log.

    One combined number under the profile label made `full` read as a
    contradiction when a domain was disabled.
    """
    import logging

    from tools import DOMAINS

    monkeypatch.setattr(config, "disabled_tool_domains", ("container",))
    monkeypatch.setattr(config, "tool_profile", "full")
    monkeypatch.setattr(config, "has_synology_credentials", lambda: False)
    with caplog.at_level(logging.INFO):
        srv = SynologyMCPServer()

    n = len(DOMAINS["container"])
    line = next(r.getMessage() for r in caplog.records if "tools registered" in r.getMessage())
    assert f"(0 by profile, {n} by MCP_DISABLED_TOOL_DOMAINS)" in line
    # The counters themselves must split, or the line is cosmetic.
    assert srv._withheld_by_domain == n
    assert srv._withheld_tools == srv._withheld_by_domain
