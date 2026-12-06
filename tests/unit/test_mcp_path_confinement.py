"""A built-in MCP tool reads files only under the project root, and an error says nothing.

``config_path`` and ``schema_file`` come from the MCP client: a path that resolves
outside the root the server was started in — absolute, through ``..`` or through a
symlink — is refused before anything opens it. A failed call answers with fixed
text; what went wrong (a path, a server message) goes to the server's log only.
"""

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from confiture.core.mcp_server import MCPServer


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / "db" / "environments").mkdir(parents=True)
    (project / "db" / "environments" / "local.yaml").write_text("database_url: x\n")
    (tmp_path / "outside.yaml").write_text("database_url: secret\n")
    (project / "db" / "link.yaml").symlink_to(tmp_path / "outside.yaml")
    return project


def _server(root: Path) -> MCPServer:
    return MCPServer(MagicMock(), expose_confiture_tools=True, project_root=root)


def _call(server: MCPServer, tool: str, arguments: dict[str, str]) -> dict:
    msg = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    return server.handle_message(msg)


ESCAPES = ["../outside.yaml", "db/../../outside.yaml", "db/link.yaml", "/etc/passwd"]


@pytest.mark.parametrize("path", ESCAPES)
@pytest.mark.parametrize(
    ("tool", "key"),
    [
        ("confiture__migrate_status", "config_path"),
        ("confiture__migrate_up", "config_path"),
        ("confiture__migrate_down", "config_path"),
        ("confiture__drift_check", "schema_file"),
    ],
)
def test_a_path_outside_the_project_root_is_refused_unopened(
    root: Path, tool: str, key: str, path: str
) -> None:
    server = _server(root)
    with (
        patch("confiture.core.mcp_server._core_migrator.Migrator.from_config") as from_config,
        patch("confiture.core.mcp_server.SchemaDriftDetector") as detector,
    ):
        response = _call(server, tool, {key: path})
    from_config.assert_not_called()
    detector.assert_not_called()
    assert response["error"]["code"] == -32602
    assert "outside" not in response["error"]["message"]
    assert path not in response["error"]["message"]


def test_a_path_inside_the_project_root_is_used_resolved(root: Path) -> None:
    server = _server(root)
    with patch("confiture.core.mcp_server._core_migrator.Migrator.from_config") as from_config:
        from_config.return_value.__enter__.return_value.status.return_value.to_dict.return_value = {}
        response = _call(
            server, "confiture__migrate_status", {"config_path": "db/environments/local.yaml"}
        )
    assert response["result"]
    from_config.assert_called_once_with(root.resolve() / "db" / "environments" / "local.yaml")


def test_a_failed_call_answers_with_fixed_text_and_logs_the_detail(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    server = _server(root)
    with (
        patch(
            "confiture.core.mcp_server._core_migrator.Migrator.from_config",
            side_effect=RuntimeError("password authentication failed for user admin at 10.0.0.5"),
        ),
        caplog.at_level(logging.ERROR, logger="confiture.core.mcp_server"),
    ):
        response = _call(
            server, "confiture__migrate_status", {"config_path": "db/environments/local.yaml"}
        )
    assert response["error"] == {"code": -32603, "message": "Tool call failed"}
    assert "password authentication failed" in caplog.text


def test_an_unknown_tool_name_is_not_echoed(root: Path) -> None:
    response = _call(_server(root), "<script>", {})
    assert "<script>" not in response["error"]["message"]
