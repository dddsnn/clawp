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
import uuid
from unittest.mock import Mock

import mcp.types
import pytest

from clawp import channel as chan
from clawp import message as msg
from clawp import model as mdl
from clawp import store, tool
from clawp.agent import Agent, AgentRepository

from .test_session import ScriptedProvider, equivalent_message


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


class TestAgentConstruction:
    async def test_local_client_supports_real_agent_lifecycle_and_response(
        self, tmp_path, config, provider, client_factory
    ):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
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
        web_ui = EnvironmentWebUiChannel(
            tmp_path / "web_ui", state.web_ui_channel
        )
        agent = Agent(
            mdl.AgentInformation(
                id=uuid.uuid4(), name="Local", personality=personality
            ),
            state,
            config=config,
            workspace_dir=workspace,
            sessions_store=store.SessionsStore(tmp_path / "sessions"),
            memory_store=store.JsonlMemoryStore(tmp_path / "memory"),
            channels=[
                chan.SystemChannel(),
                web_ui,
                chan.AgentChannel(
                    Mock(spec=AgentRepository),
                    tmp_path / "chats",
                    state.agent_channel,
                ),
            ],
            provider=provider,
            tool_client_factory=client_factory,
        )
        (construction,) = client_factory.constructions
        assert construction.agent is agent
        assert not construction.client.started
        async with agent:
            assert construction.client.started
            assert not construction.client.stopped
            assert agent.enabled_tools == frozenset(["local"])
            assert await construction.extra_env_getter() == {
                "LOCAL_CHANNEL": "available"
            }
            assert (
                mdl.InfoMessageSpecTutorial(topic="memory")
                in agent.info_message_specs
            )
            contents = [await m.message.content for m in agent.messages()]
            assert any("first session ever" in content for content in contents)
            provider.replies = [[msg.AgentMessageContentPart(["hello"])]]
            await agent.request_response()
            assert provider.offered_tools == [
                list(construction.client.tools.values())
            ]
            assert await list(agent.messages())[-1].message.content == "hello"
        assert construction.client.stopped
        # Reopening the real stores demonstrates that shutdown released them
        # and that both the session and routed web-UI reply were persisted.
        async with store.SessionsStore(tmp_path / "sessions") as sessions:
            _, messages = await sessions.load_or_create(0)
            assert await messages[-1].content == "hello"
        reopened_web_ui = chan.WebUiChannel(
            tmp_path / "web_ui", mdl.WebUiChannelState()
        )
        await reopened_web_ui.start(agent)
        try:
            assert await reopened_web_ui.num_unread_messages("") == 1
        finally:
            await reopened_web_ui.stop()

    async def test_repository_uses_factory_for_hatching_and_discovery(
        self, tmp_path, config, provider, client_factory
    ):
        def repository():
            return AgentRepository(
                base_dir=tmp_path / "agents",
                channel_pool=chan.ChannelPool(
                    config.channels, mdl.GatewayState()
                ),
                provider=provider,
                config=config,
                tool_client_factory=client_factory,
            )

        agent_id = None
        original_messages = []
        async with repository() as repo:
            agent = await repo.hatch_agent("Local", "software_engineer")
            agent_id = agent.information.id
            assert repo.get_agent(agent_id) is agent
            original_messages = [
                await m.message.model for m in agent.messages()
            ]
            assert original_messages
            (construction,) = client_factory.constructions
            assert construction.agent is agent
            assert construction.client.started
            assert not construction.client.stopped
            assert (agent.workspace_dir / "AGENTS.md").is_file()
            assert agent.state.tools == agent.information.personality.tools
        (construction,) = client_factory.constructions
        assert construction.client.stopped

        async with repository() as repo:
            (discovered,) = repo.iter_agents()
            assert discovered.information.id == agent_id
            assert len(client_factory.constructions) == 2
            latest = client_factory.constructions[-1]
            assert latest.agent is discovered
            assert latest.client is not construction.client
            assert latest.client.started
            restored_messages = [
                await m.message.model for m in discovered.messages()
            ]
            assert len(restored_messages) == len(original_messages)
            assert all(
                equivalent_message(p, m)
                for p, m in zip(
                    restored_messages, original_messages, strict=True
                )
            )
        assert client_factory.constructions[-1].client.stopped

    async def test_repository_defaults_to_configured_production_client(
        self, tmp_path, config, provider, client_factory, monkeypatch
    ):
        # Replace only the infrastructure constructor, not Agent internals.
        def make_client(config_arg, agent, extra_env_getter):
            assert config_arg is config
            return client_factory(agent, extra_env_getter)

        production_client = Mock(side_effect=make_client)
        monkeypatch.setattr(tool, "Client", production_client)

        def repository():
            return AgentRepository(
                base_dir=tmp_path / "agents",
                channel_pool=chan.ChannelPool(
                    config.channels, mdl.GatewayState()
                ),
                provider=provider,
                config=config,
            )

        async with repository() as repo:
            agent = await repo.hatch_agent("Local", "software_engineer")
            assert production_client.call_count == 1
            assert client_factory.constructions[-1].agent is agent
            assert (
                await client_factory.constructions[-1].extra_env_getter() == {}
            )
        async with repository() as repo:
            (discovered,) = repo.iter_agents()
            assert production_client.call_count == 2
            assert client_factory.constructions[-1].agent is discovered
        assert all(c.client.stopped for c in client_factory.constructions)
