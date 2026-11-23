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

import collections.abc as cl_abc
import dataclasses as dc
import typing as t
import uuid
from unittest.mock import Mock

import mcp.types
import pytest

from clawp import channel as chan
from clawp import message as msg
from clawp import model as mdl
from clawp import store, tool
from clawp.agent import Agent, AgentRepository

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
