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
import uuid
from unittest.mock import AsyncMock, Mock

import fastapi
import pytest
import whenever as we
from fastapi.testclient import TestClient

from clawp import channel as chan
from clawp import file, util
from clawp import message as msg
from clawp import model as mdl
from clawp.agent import Agent, AgentRepository, MessageInSession
from clawp.api.api import router


@pytest.fixture
def agent():
    agent = Mock(spec_set=Agent)
    agent.information = mdl.AgentInformation(
        id=uuid.uuid4(),
        name="Local",
        personality=mdl.AgentPersonality(
            name="local",
            personality_files=[],
            tools=mdl.ToolSpecification(include="*", exclude=[], options={}),
        ),
    )
    agent.messages.return_value = []
    return agent


@pytest.fixture
def repo(agent):
    repo = Mock(spec_set=AgentRepository)
    repo.iter_agents.return_value = [agent]

    def get_agent(id):
        if id != agent.information.id:
            raise KeyError(id)
        return agent

    repo.get_agent.side_effect = get_agent
    repo.hatch_agent = AsyncMock(return_value=agent)
    return repo


@pytest.fixture
def client(repo):
    app = fastapi.FastAPI()
    app.state.agent_repo = repo
    app.state.channel_pool = chan.ChannelPool(
        mdl.ChannelsConfig(
            github=mdl.GithubConfig(accounts=[]),
            matrix=mdl.MatrixConfig(accounts=[]),
        ),
        mdl.GatewayState(),
    )
    app.include_router(router)
    with TestClient(app) as client:
        yield client


class TestRest:
    def test_health(self, client):
        assert client.get("/api/v1/healthz").json() == {"status": "ok"}

    def test_lists_materialized_agent_information(self, client, agent):
        assert client.get("/api/v1/agents").json() == [
            agent.information.model_dump(mode="json")
        ]

    def test_unknown_agent_is_not_found(self, client):
        assert (
            client.get(f"/api/v1/agents/{uuid.uuid4()}/messages").status_code
            == 404
        )

    def test_invalid_agent_id_is_rejected(self, client):
        assert (
            client.get("/api/v1/agents/not-a-uuid/messages").status_code == 422
        )

    def test_hatching_forwards_requested_name_and_personality(
        self, client, repo
    ):
        response = client.get(
            "/api/v1/agents/hatch",
            params={"agent_name": "Local", "personality_name": "local"},
        )
        assert response.status_code == 200
        repo.hatch_agent.assert_awaited_once_with("Local", "local")

    def test_missing_personality_is_not_found(self, client, repo):
        repo.hatch_agent.side_effect = file.PersonalityNotFoundError("missing")
        assert (
            client.get(
                "/api/v1/agents/hatch",
                params={"agent_name": "Local", "personality_name": "missing"},
            ).status_code
            == 404
        )

    def test_empty_name_is_rejected_before_hatching(self, client, repo):
        assert (
            client.get(
                "/api/v1/agents/hatch",
                params={"agent_name": "", "personality_name": "local"},
            ).status_code
            == 422
        )
        repo.hatch_agent.assert_not_awaited()

    def test_history_filters_time_and_exclusive_sequence_bound(
        self, client, agent
    ):
        agent.messages.return_value = [
            MessageInSession(
                message=msg.SystemMessage(
                    msg.InternalMessageMetadata(
                        we.Instant.from_utc(2026, 1, day)
                    ),
                    content=str(day),
                ),
                message_offset=mdl.MessageOffset(
                    session_seq=0, message_seq=day - 1
                ),
            )
            for day in [1, 2, 3]
        ]
        response = client.get(
            f"/api/v1/agents/{agent.information.id}/messages",
            params={"ge_time": "2026-01-02T00:00:00Z", "lt_message_seq": 2},
        )
        assert [m["message"]["content"] for m in response.json()] == ["2"]

    def test_compaction_endpoint_awaits_agent(self, client, agent):
        agent.compact_session = AsyncMock()
        assert (
            client.post(
                f"/api/v1/agents/{agent.information.id}/compact-session"
            ).status_code
            == 200
        )
        agent.compact_session.assert_awaited_once()

    def test_builtin_assignment_is_rejected(self, client, agent):
        assert (
            client.post(
                f"/api/v1/channels/web_ui/unused/assignment/{agent.information.id}"
            ).status_code
            == 409
        )

    def test_unknown_channel_assignment_is_not_found(self, client, agent):
        assert (
            client.post(
                f"/api/v1/channels/matrix/unused/assignment/{agent.information.id}"
            ).status_code
            == 404
        )

    def test_lists_packaged_personalities(self, client):
        response = client.get("/api/v1/personalities")
        assert response.status_code == 200
        assert "software_engineer" in [p["name"] for p in response.json()]

    def test_unknown_personality_returns_not_found(self, client):
        assert client.get("/api/v1/personalities/missing").status_code == 404


class TestWebSocket:
    def test_internal_message_is_sent_as_full_message(self, client, agent):
        async def messages():
            yield MessageInSession(
                message=msg.SystemMessage(
                    msg.InternalMessageMetadata(
                        we.Instant.from_utc(2026, 1, 1)
                    ),
                    content="hello",
                ),
                message_offset=mdl.MessageOffset(session_seq=0, message_seq=0),
            )
            await asyncio.Future()

        agent.subscribe.side_effect = messages
        with client.websocket_connect(
            f"/api/v1/agents/{agent.information.id}/stream/any"
        ) as ws:
            chunk = ws.receive_json()
            assert chunk["chunk_type"] == "full_message"
            assert chunk["payload"]["message"]["content"] == "hello"

    def test_agent_message_markers_and_fragments_are_ordered(
        self, client, agent
    ):
        async def messages():
            message = msg.AgentMessage(
                msg.ChatMessageMetadata.from_model(
                    mdl.WebUiChatMessageMetadata(
                        chat=mdl.WebUiChatDescriptor(chat_id=""),
                        time=we.Instant.from_utc(2026, 1, 1),
                    )
                ),
                util.StreamableList(
                    [
                        msg.AgentMessageReasoningPart(["thinking"]),
                        msg.AgentMessageContentPart(["hello"]),
                    ]
                ),
            )
            yield MessageInSession(
                message=message,
                message_offset=mdl.MessageOffset(session_seq=1, message_seq=2),
            )
            await asyncio.Future()

        agent.subscribe.side_effect = messages
        with client.websocket_connect(
            f"/api/v1/agents/{agent.information.id}/stream/any"
        ) as ws:
            chunks = []
            while True:
                chunk = ws.receive_json()
                chunks.append(chunk)
                if chunk["payload"].get("marker_type") == "message_end":
                    break
            assert [
                c["payload"].get("marker_type", "fragment") for c in chunks
            ] == [
                "message_start",
                "part_start",
                "fragment",
                "part_end",
                "part_start",
                "fragment",
                "part_end",
                "message_end",
            ]
            assert [
                c["payload"]["fragment"]
                for c in chunks
                if c["chunk_type"] == "agent_message_fragment"
            ] == ["thinking", "hello"]

    def test_disconnect_closes_subscription(self, client, agent):
        closed = []

        async def messages():
            try:
                yield MessageInSession(
                    message=msg.SystemMessage(
                        msg.InternalMessageMetadata(
                            we.Instant.from_utc(2026, 1, 1)
                        ),
                        content="ready",
                    ),
                    message_offset=mdl.MessageOffset(
                        session_seq=0, message_seq=0
                    ),
                )
                await asyncio.Future()
            finally:
                closed.append(True)

        agent.subscribe.side_effect = messages
        with client.websocket_connect(
            f"/api/v1/agents/{agent.information.id}/stream/any"
        ) as ws:
            ws.receive_json()
        assert closed == [True]

    def test_invalid_input_closes_with_server_error(self, client, agent):
        async def messages():
            await asyncio.Future()
            yield

        agent.subscribe.side_effect = messages
        with client.websocket_connect(
            f"/api/v1/agents/{agent.information.id}/stream/any"
        ) as ws:
            ws.send_json({"type": "invalid"})
            assert ws.receive()["code"] == 1011

    def test_request_response_input_is_forwarded(self, client, agent):
        async def messages():
            await asyncio.Future()
            yield

        agent.subscribe.side_effect = messages
        agent.request_response = AsyncMock()
        with client.websocket_connect(
            f"/api/v1/agents/{agent.information.id}/stream/any"
        ) as ws:
            ws.send_json({"type": "request_response"})
            # A subsequent invalid message is an explicit processing barrier.
            ws.send_json({"type": "invalid"})
            assert ws.receive()["code"] == 1011
        agent.request_response.assert_awaited_once()

    def test_user_content_input_is_forwarded_to_channel(self, client, agent):
        async def messages():
            await asyncio.Future()
            yield

        agent.subscribe.side_effect = messages
        web = Mock(spec_set=chan.WebUiChannel)
        web.add_incoming_user_message = AsyncMock()
        agent.web_ui_channel = web
        with client.websocket_connect(
            f"/api/v1/agents/{agent.information.id}/stream/any"
        ) as ws:
            ws.send_json({"type": "message_content", "content": "hello"})
            ws.send_json({"type": "invalid"})
            assert ws.receive()["code"] == 1011
        assert web.add_incoming_user_message.await_args.args[1] == "hello"
