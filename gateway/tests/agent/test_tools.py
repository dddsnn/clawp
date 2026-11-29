# Copyright 2026 Marc Lehmann

# This file is part of clawp.
#
# clawp is free software: you can redistribute it and/or modify it under the
# terms of the GNU Affero General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version.
#
# clawp is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR
# A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with clawp. If not, see <https://www.gnu.org/licenses/>.

import asyncio
import pathlib
import shlex
from unittest.mock import AsyncMock, Mock

import fastmcp
import fastmcp.tools
import mcp.types
import pytest
from fastmcp.client.client import CallToolResult

from clawp import model as mdl
from clawp.tool import base, builtin, shell
from clawp.tool import client as client_module


@pytest.fixture
def shell_server(make_agent, config, monkeypatch):
    connection = Mock()
    connection.run.return_value = Mock(
        stdout="output", stderr="error", exited=7, shell="/bin/bash"
    )
    monkeypatch.setattr(
        shell.fabric, "Connection", Mock(return_value=connection)
    )
    agent = make_agent()
    environment = AsyncMock(return_value={"CHANNEL": "value"})
    return (
        shell.SandboxShellMcpServer(agent, config, environment),
        connection,
        agent,
        environment,
    )


class TestShell:
    async def test_connection_is_owned_by_server(self, shell_server):
        server, connection, *_ = shell_server
        async with server:
            connection.open.assert_called_once()
        connection.close.assert_called_once()

    async def test_result_preserves_output_and_exit_status(self, shell_server):
        server, *_ = shell_server
        result = await server.shell("false")
        assert result == mdl.ShellResult(
            stdout="output", stderr="error", exit_code=7, shell="/bin/bash"
        )

    async def test_command_is_passed_as_single_quoted_argument(
        self, shell_server
    ):
        server, connection, *_ = shell_server
        command = "echo 'hello'; cat < input"
        await server.shell(command)
        assert shlex.split(connection.run.call_args.args[0])[-1] == command

    async def test_home_relative_cwd_is_expanded(self, shell_server):
        server, connection, agent, _ = shell_server
        await server.shell("pwd", cwd="~/subdir")
        assert shlex.split(connection.run.call_args.args[0])[-2] == str(
            agent.workspace_dir / "subdir"
        )

    async def test_channel_environment_is_fetched_on_every_call(
        self, shell_server
    ):
        server, connection, _, environment = shell_server
        await server.shell("true")
        environment.return_value = {"CHANNEL": "updated"}
        await server.shell("true")
        assert environment.await_count == 2
        assert connection.run.call_args.kwargs["env"]["CHANNEL"] == "updated"

    @pytest.mark.parametrize("name", ["PATH", "HOME"])
    async def test_reserved_environment_is_rejected(self, shell_server, name):
        server, connection, *_ = shell_server
        with pytest.raises(ValueError, match="can't be changed"):
            await server.shell("true", env={name: "override"})
        connection.run.assert_not_called()

    async def test_relative_cwd_is_rejected(self, shell_server):
        server, connection, *_ = shell_server
        with pytest.raises(ValueError, match="absolute"):
            await server.shell("true", cwd="relative")
        connection.run.assert_not_called()


class TestToolRegistry:
    def test_complex_metadata_is_consumed_once(self):
        registry = base.ComplexToolResultMetadataRegistry()
        value = object()
        result = registry.make_result("result", operation=value)
        client_result = CallToolResult(
            content=result.content, structured_content=None, meta=result.meta
        )
        assert registry.pop_for_result(client_result) == {"operation": value}
        assert registry.pop_for_result(client_result) == {}

    def test_plain_result_has_no_complex_metadata(self):
        registry = base.ComplexToolResultMetadataRegistry()
        assert (
            registry.pop_for_result(
                CallToolResult(content=[], structured_content=None, meta=None)
            )
            == {}
        )


@pytest.fixture
def filesystem_server(make_agent, monkeypatch):
    # Replace the process boundary only; retain FastMCP and save-action logic.
    def make_proxy(_server):
        return fastmcp.FastMCP("local files")

    monkeypatch.setattr(
        builtin.FileSystemMcpServer, "_make_filesystem_proxy", make_proxy
    )
    agent = make_agent()
    execute = AsyncMock(
        return_value=mdl.ShellResult(
            stdout="", stderr="", exit_code=0, shell="bash"
        )
    )
    return builtin.FileSystemMcpServer(agent, execute), agent, execute


class TestSaveActions:
    async def test_only_failing_action_output_is_reported(
        self, filesystem_server
    ):
        server, agent, execute = filesystem_server
        (agent.workspace_dir / ".clawp_save_actions.yaml").write_text(
            "save_actions:\n  .py: [format, lint]\n"
        )
        execute.side_effect = [
            mdl.ShellResult(
                stdout="ignored", stderr="", exit_code=0, shell="bash"
            ),
            mdl.ShellResult(
                stdout="details", stderr="failed", exit_code=1, shell="bash"
            ),
        ]
        output = await server._apply_save_actions(
            pathlib.Path("/workspace/code.py")
        )
        assert "failed" in output and "details" in output
        assert "ignored" not in output
        assert execute.await_args_list[0].args == (
            "format code.py",
            "/workspace",
        )

    async def test_unmatched_extension_runs_nothing(self, filesystem_server):
        server, agent, execute = filesystem_server
        (agent.workspace_dir / ".clawp_save_actions.yaml").write_text(
            "save_actions:\n  .py: [format]\n"
        )
        assert await server._apply_save_actions(pathlib.Path("code.txt")) == ""
        execute.assert_not_awaited()

    async def test_invalid_config_is_reported_to_agent(
        self, filesystem_server
    ):
        server, agent, execute = filesystem_server
        (agent.workspace_dir / ".clawp_save_actions.yaml").write_text(
            "invalid: config"
        )
        assert (
            "Error loading save action config"
            in await server._apply_save_actions(pathlib.Path("code.py"))
        )
        execute.assert_not_awaited()


class TestBuiltinTools:
    async def test_missing_tutorial_becomes_tool_error(self, make_agent):
        server = builtin.ClawpMcpServer(
            make_agent(), base.ComplexToolResultMetadataRegistry()
        )
        with pytest.raises(ValueError, match="doesn't exist"):
            await server.read_tutorial("not-a-tutorial")

    async def test_memory_tool_uses_real_memory_store(self, make_agent):
        server = builtin.ClawpMcpServer(
            make_agent(), base.ComplexToolResultMetadataRegistry()
        )
        await server.log_memory("remember me")
        result = await server.search_memory()
        assert "remember me" in str(result)

    async def test_switch_chat_returns_deferred_unread_operation(
        self, make_agent
    ):
        agent = make_agent()
        registry = base.ComplexToolResultMetadataRegistry()
        server = builtin.ClawpMcpServer(agent, registry)
        tx = Mock()
        tx.active_chat = mdl.AgentChatDescriptor(chat_id="peer")
        tx.append_incoming_message = AsyncMock()
        server.set_session_transaction(tx)
        async with agent:
            result = await server.switch_chat("web_ui", "")
            metadata = registry.pop_for_result(
                CallToolResult(
                    content=result.content,
                    structured_content=None,
                    meta=result.meta,
                )
            )
            assert "No unread messages" in str(result.content)
            await metadata["session_operation"](tx)
            tx.append_incoming_message.assert_not_awaited()

    async def test_unknown_channel_is_rejected(self, make_agent):
        server = builtin.ClawpMcpServer(
            make_agent(), base.ComplexToolResultMetadataRegistry()
        )
        with pytest.raises(ValueError, match="no such channel"):
            await server.switch_chat("unknown", "")


@pytest.fixture
def tool_client(make_agent, config, monkeypatch):
    # Replace composed servers/client at the MCP/process boundary. Exercise
    # the real client filtering, result wrapping and configuration setup.
    system = Mock()
    system.config_file_paths = frozenset()
    system.info_message_specs = frozenset()
    shell_server = Mock()
    shell_server.config_file_paths = frozenset()
    shell_server.info_message_specs = frozenset()
    filesystem = Mock()
    filesystem.config_file_paths = frozenset()
    filesystem.info_message_specs = frozenset()
    servers = [system, shell_server, filesystem]
    for server in servers:
        server.__aenter__ = AsyncMock(return_value=server)
        server.__aexit__ = AsyncMock(return_value=False)
    remote = Mock()
    remote.__aenter__ = AsyncMock(return_value=remote)
    remote.__aexit__ = AsyncMock(return_value=False)
    remote.list_tools = AsyncMock(
        return_value=[
            mcp.types.Tool(name=name, inputSchema={})
            for name in ["allowed", "excluded", "other"]
        ]
    )
    remote.call_tool = AsyncMock(
        return_value=CallToolResult(
            content=[mcp.types.TextContent(type="text", text="result")],
            structured_content=None,
            meta=None,
        )
    )
    monkeypatch.setattr(
        client_module.builtin, "ClawpMcpServer", Mock(return_value=system)
    )
    monkeypatch.setattr(
        client_module.shell,
        "SandboxShellMcpServer",
        Mock(return_value=shell_server),
    )
    monkeypatch.setattr(
        client_module.builtin,
        "FileSystemMcpServer",
        Mock(return_value=filesystem),
    )
    combined = Mock()
    monkeypatch.setattr(
        client_module.fastmcp, "FastMCP", Mock(return_value=combined)
    )
    monkeypatch.setattr(
        client_module.fastmcp, "Client", Mock(return_value=remote)
    )
    agent = make_agent()
    agent.state.tools = mdl.ToolSpecification(
        include="*", exclude=["excluded"], options={}
    )
    return (
        client_module.Client(config, agent, AsyncMock(return_value={})),
        remote,
        servers,
        agent,
    )


class TestClient:
    async def test_filter_excludes_configured_tools(self, tool_client):
        client, *_ = tool_client
        async with client:
            assert set(client.tools) == {"allowed", "other"}

    async def test_explicit_include_limits_tools(self, tool_client):
        client, _, _, agent = tool_client
        agent.state.tools = mdl.ToolSpecification(
            include=["allowed"], exclude=[], options={}
        )
        async with client:
            assert set(client.tools) == {"allowed"}

    async def test_disabled_tool_is_not_forwarded(self, tool_client):
        client, remote, *_ = tool_client
        async with client:
            with pytest.raises(ValueError, match="unknown tool"):
                await client.call_tool("excluded", {})
            remote.call_tool.assert_not_awaited()

    async def test_allowed_tool_result_is_wrapped(self, tool_client):
        client, remote, *_ = tool_client
        async with client:
            result = await client.call_tool("allowed", {"value": 1})
            assert result.content_string == "result"
            remote.call_tool.assert_awaited_once_with("allowed", {"value": 1})

    async def test_remote_call_failure_propagates(self, tool_client):
        client, remote, *_ = tool_client
        remote.call_tool.side_effect = ValueError("MCP failed")
        async with client:
            with pytest.raises(ValueError, match="MCP failed"):
                await client.call_tool("allowed", {})

    async def test_transaction_context_resets_after_error(self, tool_client):
        client, _, servers, _ = tool_client
        tx = Mock()
        with pytest.raises(ValueError), client.with_session_transaction(tx):
            raise ValueError("tool failed")
        assert servers[0].set_session_transaction.call_args_list[-1].args == (
            None,
        )

    async def test_client_closes_owned_resources(self, tool_client):
        client, remote, servers, _ = tool_client
        async with client:
            pass
        remote.__aexit__.assert_awaited_once()
        servers[1].__aexit__.assert_awaited_once()
        servers[2].__aexit__.assert_awaited_once()
        with pytest.raises(ValueError, match="not initialized"):
            _ = client.tools


class TestToolCancellation:
    async def test_cancelled_client_call_propagates_to_remote(
        self, tool_client
    ):
        client, remote, *_ = tool_client
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def blocked(*_args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        remote.call_tool.side_effect = blocked
        async with client, asyncio.timeout(5):
            task = asyncio.create_task(client.call_tool("allowed", {}))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cancelled.is_set()

    async def test_cancelled_environment_lookup_does_not_execute_shell(
        self, shell_server
    ):
        server, connection, _, environment = shell_server
        started = asyncio.Event()

        async def blocked():
            started.set()
            await asyncio.Future()

        environment.side_effect = blocked
        async with asyncio.timeout(5):
            task = asyncio.create_task(server.shell("true"))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        connection.run.assert_not_called()


class TestSaveActionForwarding:
    async def test_write_forwards_before_running_actions(
        self, filesystem_server, monkeypatch
    ):
        server, *_ = filesystem_server
        events = []
        result = fastmcp.tools.ToolResult(content="written")

        async def forward(**kwargs):
            events.append(("write", kwargs))
            return result

        async def actions(path):
            events.append(("actions", path))
            return "\nlint failed"

        monkeypatch.setattr(builtin.tool_tf, "forward", forward)
        monkeypatch.setattr(server, "_apply_save_actions", actions)
        output = await server._wrap_write_file("code.py", "content")
        assert events == [
            ("write", {"path": "code.py", "content": "content"}),
            ("actions", pathlib.Path("code.py")),
        ]
        assert output.content[0].text == "written\nlint failed"

    async def test_failed_write_does_not_run_save_actions(
        self, filesystem_server, monkeypatch
    ):
        server, *_ = filesystem_server
        monkeypatch.setattr(
            builtin.tool_tf,
            "forward",
            AsyncMock(side_effect=OSError("write failed")),
        )
        actions = AsyncMock()
        monkeypatch.setattr(server, "_apply_save_actions", actions)
        with pytest.raises(OSError, match="write failed"):
            await server._wrap_write_file("code.py", "content")
        actions.assert_not_awaited()
