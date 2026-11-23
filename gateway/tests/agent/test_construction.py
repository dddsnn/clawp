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
import collections.abc as cl_abc
import dataclasses as dc
import typing as t
import uuid
from unittest.mock import AsyncMock, Mock

import mcp.types
import pytest

from clawp import channel as chan
from clawp import message as msg
from clawp import model as mdl
from clawp import store, tool
from clawp.agent import Agent, AgentRepository
from clawp.agent import session as sess

from .helper import ScriptedProvider, equivalent_message


class LocalToolClient(tool.Client):
    """Implement the client boundary without constructing MCP infrastructure."""

    def __init__(self):  # pyright: ignore[reportMissingSuperCall]
        self.started = False
        self.stopped = False

    async def __aenter__(self):
        assert not self.started
        self.started = True
        return self

    async def __aexit__(self, *args):
        self.stopped = True
        return False

    @property
    def tools(self):
        assert self.started and not self.stopped
        return {"local": mcp.types.Tool(name="local", inputSchema={})}

    @property
    def info_message_specs(self):
        return frozenset([mdl.InfoMessageSpecTutorial(topic="memory")])


@dc.dataclass
class ClientConstruction:
    agent: Agent
    extra_env_getter: cl_abc.Callable[[], cl_abc.Awaitable[dict[str, str]]]
    client: LocalToolClient


class LocalClientFactory:
    def __init__(self):
        self.constructions = []

    def __call__(self, agent, extra_env_getter):
        client = LocalToolClient()
        self.constructions.append(
            ClientConstruction(agent, extra_env_getter, client)
        )
        return client


class EnvironmentWebUiChannel(chan.WebUiChannel):
    async def get_extra_shell_env(self):
        return {"LOCAL_CHANNEL": "available"}


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAWP_TEST_API_KEY", "unused")
    return mdl.GatewayConfig.model_validate(
        {
            "files_base_dir": tmp_path,
            "umask": 0o007,
            "openrouter": {
                "api_key": {
                    "type": "environment",
                    "variable_name": "CLAWP_TEST_API_KEY",
                },
                "model": {
                    "name": "scripted",
                    "doom_loop_max_requests": 5,
                    "message_send_timeout": "PT5S",
                    "request_timeout": "PT10S",
                },
            },
            "api": {"host": "127.0.0.1", "port": 8000, "log_level": "info"},
            "channels": {
                "github": {"accounts": []},
                "matrix": {"accounts": []},
            },
            "tools": {
                "client_timeout": "PT10S",
                "shell": {
                    "path": "/bin",
                    "ssh": {
                        "host": "unused",
                        "port": 22,
                        "username": "unused",
                        "key_filename": tmp_path / "unused",
                    },
                },
            },
        }
    )


@pytest.fixture
def client_factory():
    return LocalClientFactory()


@pytest.fixture
def provider():
    return ScriptedProvider()


@pytest.fixture
def make_agent(tmp_path, config, provider, client_factory):
    def make_agent(**overrides):
        base_dir = tmp_path / str(uuid.uuid4())
        workspace = base_dir / "workspace"
        workspace.mkdir(parents=True)
        personality = mdl.AgentPersonality(
            name="local",
            personality_files=[],
            tools=mdl.ToolSpecification(include="*", exclude=[], options={}),
        )
        state = mdl.AgentState(
            active_chat=mdl.WebUiChatDescriptor(chat_id=""),
            web_ui_channel=mdl.WebUiChannelState(),
            agent_channel=mdl.AgentChannelState(),
            tools=personality.tools,
        )
        kwargs: dict[str, t.Any] = {
            "config": config,
            "workspace_dir": workspace,
            "sessions_store": store.SessionsStore(base_dir / "sessions"),
            "memory_store": store.JsonlMemoryStore(base_dir / "memory"),
            "channels": [
                chan.SystemChannel(),
                EnvironmentWebUiChannel(
                    base_dir / "web_ui", state.web_ui_channel
                ),
                chan.AgentChannel(
                    Mock(spec_set=AgentRepository),
                    base_dir / "chats",
                    state.agent_channel,
                ),
            ],
            "provider": provider,
            "tool_client_factory": client_factory,
        }
        kwargs.update(overrides)
        return Agent(
            mdl.AgentInformation(
                id=uuid.uuid4(), name="Local", personality=personality
            ),
            state,
            **kwargs,
        )

    return make_agent


@pytest.fixture
def make_repository(tmp_path, config, provider, client_factory):
    def make_repository(**overrides):
        kwargs: dict[str, t.Any] = {
            "base_dir": tmp_path / "agents",
            "channel_pool": chan.ChannelPool(
                config.channels, mdl.GatewayState()
            ),
            "provider": provider,
            "config": config,
            "tool_client_factory": client_factory,
        }
        kwargs.update(overrides)
        return AgentRepository(**kwargs)

    return make_repository


class TestAgentConstruction:
    async def test_factory_receives_agent_before_client_start(
        self, make_agent, client_factory
    ):
        agent = make_agent()
        (construction,) = client_factory.constructions
        assert construction.agent is agent
        assert not construction.client.started

    async def test_agent_owns_client_lifecycle(
        self, make_agent, client_factory
    ):
        agent = make_agent()
        client = client_factory.constructions[0].client
        async with agent:
            assert client.started and not client.stopped
        assert client.stopped

    async def test_enabled_tools_come_from_client(self, make_agent):
        async with make_agent() as agent:
            assert agent.enabled_tools == frozenset(["local"])

    async def test_environment_getter_reads_current_channels(
        self, make_agent, client_factory
    ):
        async with make_agent():
            assert await client_factory.constructions[
                0
            ].extra_env_getter() == {"LOCAL_CHANNEL": "available"}

    async def test_client_info_specs_are_included(self, make_agent):
        async with make_agent() as agent:
            assert (
                mdl.InfoMessageSpecTutorial(topic="memory")
                in agent.info_message_specs
            )

    async def test_first_session_is_initialized(self, make_agent):
        async with make_agent() as agent:
            contents = [await m.message.content for m in agent.messages()]
            assert any("first session ever" in content for content in contents)

    async def test_provider_receives_client_tool_definitions(
        self, make_agent, provider, client_factory
    ):
        async with make_agent() as agent:
            provider.replies = [[msg.AgentMessageContentPart(["hello"])]]
            await agent.request_response()
            assert provider.offered_tools == [
                list(client_factory.constructions[0].client.tools.values())
            ]

    async def test_response_is_persisted_across_shutdown(
        self, make_agent, provider
    ):
        agent = make_agent()
        async with agent:
            provider.replies = [[msg.AgentMessageContentPart(["hello"])]]
            await agent.request_response()
        async with store.SessionsStore(
            agent.workspace_dir.parent / "sessions"
        ) as sessions:
            _, messages = await sessions.load_or_create(0)
            assert await messages[-1].content == "hello"

    async def test_response_is_routed_to_web_ui(self, make_agent, provider):
        agent = make_agent()
        async with agent:
            provider.replies = [[msg.AgentMessageContentPart(["hello"])]]
            await agent.request_response()
        reopened = chan.WebUiChannel(
            agent.workspace_dir.parent / "web_ui", mdl.WebUiChannelState()
        )
        await reopened.start(agent)
        try:
            assert await reopened.num_unread_messages("") == 1
        finally:
            await reopened.stop()

    @pytest.mark.parametrize(
        "discover", [False, True], ids=["hatching", "discovery"]
    )
    async def test_repository_uses_override(
        self, make_repository, client_factory, discover
    ):
        if discover:
            async with make_repository() as repo:
                await repo.hatch_agent("Local", "software_engineer")
            client_factory.constructions.clear()
        async with make_repository() as repo:
            if discover:
                (agent,) = repo.iter_agents()
            else:
                agent = await repo.hatch_agent("Local", "software_engineer")
            (construction,) = client_factory.constructions
            assert construction.agent is agent
            assert construction.client.started
        assert client_factory.constructions[0].client.stopped

    async def test_hatching_preserves_personality_files(self, make_repository):
        async with make_repository() as repo:
            agent = await repo.hatch_agent("Local", "software_engineer")
            assert (agent.workspace_dir / "AGENTS.md").is_file()

    async def test_hatching_preserves_tool_specification(
        self, make_repository
    ):
        async with make_repository() as repo:
            agent = await repo.hatch_agent("Local", "software_engineer")
            assert agent.state.tools == agent.information.personality.tools

    async def test_discovery_restores_history_without_reinitializing(
        self, make_repository
    ):
        original_messages = []
        async with make_repository() as repo:
            agent = await repo.hatch_agent("Local", "software_engineer")
            original_messages = [
                await m.message.model for m in agent.messages()
            ]
        async with make_repository() as repo:
            (discovered,) = repo.iter_agents()
            restored = [await m.message.model for m in discovered.messages()]
            assert len(restored) == len(original_messages)
            assert all(
                equivalent_message(p, m)
                for p, m in zip(restored, original_messages, strict=True)
            )

    @pytest.mark.parametrize(
        "discover", [False, True], ids=["hatching", "discovery"]
    )
    async def test_repository_defaults_to_configured_production_client(
        self, make_repository, config, client_factory, monkeypatch, discover
    ):
        if discover:
            async with make_repository() as repo:
                await repo.hatch_agent("Local", "software_engineer")

        def make_client(_cfg, agent, env):
            return client_factory(agent, env)

        production_client = Mock(spec_set=tool.Client, side_effect=make_client)
        monkeypatch.setattr(tool, "Client", production_client)
        async with make_repository(tool_client_factory=None) as repo:
            if discover:
                (agent,) = repo.iter_agents()
            else:
                agent = await repo.hatch_agent("Local", "software_engineer")
            production_client.assert_called_once_with(
                config,
                agent,
                client_factory.constructions[-1].extra_env_getter,
            )


@pytest.fixture
def lifecycle_dependencies(make_agent, monkeypatch):
    # Mock only collaborator boundaries; no Agent private attributes replaced.
    dependencies = Mock()
    sessions = Mock(spec_set=store.SessionsStore)
    client = Mock(spec_set=tool.Client)
    router = Mock(spec_set=chan.ChannelRouter)
    for name, dependency in [
        ("store", sessions),
        ("client", client),
        ("router", router),
    ]:
        dependency.__aenter__ = AsyncMock(return_value=dependency)
        dependency.__aexit__ = AsyncMock(return_value=False)
        dependencies.attach_mock(dependency.__aenter__, name + "_start")
        dependencies.attach_mock(dependency.__aexit__, name + "_stop")
    # Session loading fails before constructing a session, after all three
    # dependencies enter. Other cases fail in an earlier dependency instead.
    sessions.get_active_session_seq.side_effect = ValueError(
        "session load failed"
    )
    monkeypatch.setattr(chan, "ChannelRouter", Mock(return_value=router))

    def make_client(*_args):
        return client

    agent = make_agent(
        sessions_store=sessions, tool_client_factory=make_client
    )
    return agent, dependencies, sessions, client, router


class TestAgentStartupCleanup:
    @pytest.mark.parametrize(
        "failed", ["store", "client", "router", "session"]
    )
    async def test_failed_startup_unwinds_entered_dependencies(
        self, lifecycle_dependencies, failed
    ):
        agent, calls, sessions, client, router = lifecycle_dependencies
        deps = {"store": sessions, "client": client, "router": router}
        if failed != "session":
            deps[failed].__aenter__.side_effect = ValueError("startup failed")
        with pytest.raises(ValueError):
            await agent.__aenter__()
        starts = ["store", "client", "router"]
        entered = (
            starts if failed == "session" else starts[: starts.index(failed)]
        )
        attempted = (
            starts
            if failed == "session"
            else starts[: starts.index(failed) + 1]
        )
        assert [c[0] for c in calls.mock_calls] == [
            name + "_start" for name in attempted
        ] + [name + "_stop" for name in reversed(entered)]

    async def test_cleanup_error_does_not_hide_startup_error_or_skip_store(
        self, lifecycle_dependencies
    ):
        agent, _, sessions, client, _ = lifecycle_dependencies
        client.__aexit__.side_effect = RuntimeError("cleanup failed")
        with pytest.raises(ValueError, match="session load failed"):
            await agent.__aenter__()
        sessions.__aexit__.assert_awaited_once()

    async def test_startup_cancellation_unwinds_entered_dependencies(
        self, lifecycle_dependencies
    ):
        agent, _, sessions, client, _ = lifecycle_dependencies
        client.__aenter__.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await agent.__aenter__()
        sessions.__aexit__.assert_awaited_once()


@pytest.fixture
def loaded_lifecycle(lifecycle_dependencies, monkeypatch, make_agent):
    agent, calls, sessions, client, router = lifecycle_dependencies
    sessions.get_active_session_seq.side_effect = None
    sessions.get_active_session_seq.return_value = 0
    session = Mock(spec_set=sess.Session)
    session.load = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    tx = AsyncMock(spec_set=sess.SessionTransaction)
    tx.__aenter__.return_value = tx
    tx.num_messages = 1
    session.transaction = AsyncMock(return_value=tx)
    monkeypatch.setattr(sess, "Session", Mock(return_value=session))

    def make_client(*_args):
        return client

    agent = make_agent(
        sessions_store=sessions, tool_client_factory=make_client
    )
    calls.attach_mock(session.__aenter__, "session_start")
    calls.attach_mock(session.__aexit__, "session_stop")
    return agent, calls, sessions, client, router, session, tx


class TestAgentShutdown:
    async def test_dependencies_stop_in_reverse_startup_order(
        self, loaded_lifecycle
    ):
        agent, calls, *_ = loaded_lifecycle
        async with agent:
            pass
        assert [c[0] for c in calls.mock_calls] == [
            "store_start",
            "client_start",
            "router_start",
            "session_start",
            "session_stop",
            "router_stop",
            "client_stop",
            "store_stop",
        ]

    async def test_initialization_failure_closes_entered_session(
        self, loaded_lifecycle
    ):
        agent, calls, _, _, _, session, tx = loaded_lifecycle
        tx.__aenter__.side_effect = ValueError("onboarding failed")
        with pytest.raises(ValueError, match="onboarding failed"):
            await agent.__aenter__()
        session.__aexit__.assert_awaited_once()
        assert [c[0] for c in calls.mock_calls][-4:] == [
            "session_stop",
            "router_stop",
            "client_stop",
            "store_stop",
        ]

    async def test_session_entry_failure_only_unwinds_entered_dependencies(
        self, loaded_lifecycle
    ):
        agent, _, sessions, client, router, session, _ = loaded_lifecycle
        session.__aenter__.side_effect = ValueError("session start failed")
        with pytest.raises(ValueError, match="session start failed"):
            await agent.__aenter__()
        session.__aexit__.assert_not_awaited()
        router.__aexit__.assert_awaited_once()
        client.__aexit__.assert_awaited_once()
        sessions.__aexit__.assert_awaited_once()

    @pytest.mark.parametrize("failed", ["session", "router", "client"])
    async def test_shutdown_error_does_not_skip_remaining_cleanup(
        self, loaded_lifecycle, failed
    ):
        agent, _, sessions, client, router, session, _ = loaded_lifecycle
        deps = {"session": session, "router": router, "client": client}
        deps[failed].__aexit__.side_effect = RuntimeError("shutdown failed")
        async with agent:
            pass
        sessions.__aexit__.assert_awaited_once()
        client.__aexit__.assert_awaited_once()
        router.__aexit__.assert_awaited_once()

    async def test_cleanup_preserves_body_exception(self, loaded_lifecycle):
        agent, _, sessions, *_ = loaded_lifecycle
        with pytest.raises(ValueError, match="body failed"):
            async with agent:
                raise ValueError("body failed")
        args = sessions.__aexit__.await_args.args
        assert args[0] is ValueError
        assert str(args[1]) == "body failed"

    async def test_shutdown_timeout_does_not_skip_remaining_cleanup(
        self, loaded_lifecycle, monkeypatch
    ):
        agent, _, sessions, _, router, _, _ = loaded_lifecycle
        timeout = asyncio.timeout

        def immediate_router_timeout(delay):
            return timeout(0 if delay == 5 else delay)

        async def never_exits(*_args):
            await asyncio.Future()

        monkeypatch.setattr(asyncio, "timeout", immediate_router_timeout)
        router.__aexit__.side_effect = never_exits
        async with agent:
            pass
        sessions.__aexit__.assert_awaited_once()

    async def test_cancellation_of_body_still_cleans_up(
        self, loaded_lifecycle
    ):
        agent, _, sessions, client, router, session, _ = loaded_lifecycle
        with pytest.raises(asyncio.CancelledError):
            async with agent:
                raise asyncio.CancelledError()
        session.__aexit__.assert_awaited_once()
        router.__aexit__.assert_awaited_once()
        client.__aexit__.assert_awaited_once()
        sessions.__aexit__.assert_awaited_once()


class TestRealStartupCleanup:
    async def test_client_start_failure_releases_real_store(self, make_agent):
        client = Mock(spec_set=tool.Client)
        client.__aenter__ = AsyncMock(side_effect=ValueError("client failed"))

        def make_client(*_args):
            return client

        agent = make_agent(tool_client_factory=make_client)
        with pytest.raises(ValueError, match="client failed"):
            await agent.__aenter__()
        async with store.SessionsStore(
            agent.workspace_dir.parent / "sessions"
        ) as sessions:
            assert sessions.get_active_session_seq() == 0
