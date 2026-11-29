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
from clawp import model as mdl
from clawp import store, tool
from clawp.agent import Agent, AgentRepository

from .helper import ScriptedProvider


class LocalToolClient(tool.Client):
    """
    Implement the client boundary without constructing MCP infrastructure.
    """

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
