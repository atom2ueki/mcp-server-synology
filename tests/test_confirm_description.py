"""The confirmation sentence in tool descriptions follows MCP_CONFIRM."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from config import config  # noqa: E402
from mcp_server import SynologyMCPServer  # noqa: E402

SENTENCE = "confirmation form"


def _description(monkeypatch, mode, name):
    monkeypatch.setattr(config, "confirm_mode", mode)
    tool, _ = SynologyMCPServer()._tool_registry[name]
    return tool.description


def test_confirmation_sentence_present_when_confirmation_is_on(monkeypatch):
    assert SENTENCE in _description(monkeypatch, "mrtr", "delete")
    assert SENTENCE in _description(monkeypatch, "mrtr", "create_file")


def test_confirmation_sentence_absent_when_confirmation_is_off(monkeypatch):
    assert SENTENCE not in _description(monkeypatch, "off", "delete")
    assert SENTENCE not in _description(monkeypatch, "off", "create_file")
