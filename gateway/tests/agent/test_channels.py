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
import contextlib
from unittest.mock import AsyncMock, Mock

import pytest
import whenever as we
from fastmcp.client.client import CallToolResult

from clawp import channel as chan
from clawp import message as msg
from clawp import model as mdl
from clawp import tool
from clawp.agent import Agent, AgentRepository


@pytest.fixture
def router(tmp_path):
    state = mdl.WebUiChannelState()
    web = chan.WebUiChannel(tmp_path / "web", state)
    system = chan.SystemChannel()
    peer = chan.AgentChannel(
        Mock(spec_set=AgentRepository),
        tmp_path / "peer",
        mdl.AgentChannelState(),
    )
    return chan.ChannelRouter(Mock(spec_set=Agent), [system, web, peer]), web


class TestRouter:
    async def test_routes_incoming_chat_notifications(self, router):
        router, web = router
        async with router:
            stream = router.unread_message_chats()
            next_chat = asyncio.create_task(anext(stream), eager_start=True)
            # Subscribe the channel reader before producing its message.
            await web.add_incoming_user_message(we.Instant.now(), "hello")
            async with asyncio.timeout(5):
                assert await next_chat == mdl.WebUiChatDescriptor(chat_id="")
            await stream.aclose()

    async def test_unread_messages_are_marked_read(self, router):
        router, web = router
        async with router:
            await web.add_incoming_user_message(we.Instant.now(), "hello")
            chat = mdl.WebUiChatDescriptor(chat_id="")
            messages = await router.get_unread_messages(chat)
            assert [m.message.content for m in messages] == ["hello"]
            assert await router.get_unread_messages(chat) == []

    async def test_unknown_channel_metadata_is_rejected(self, router):
        router, _ = router
        with pytest.raises(chan.NoSuchChannelError):
            router.make_outgoing_start_metadata(
                mdl.MatrixChatDescriptor(chat_id="room", room_name="Room")
            )

    async def test_sending_failure_is_wrapped(self, router, monkeypatch):
        router, web = router
        monkeypatch.setattr(
            web, "send", AsyncMock(side_effect=ValueError("delivery failed"))
        )
        message = msg.AgentMessage.from_model(
            mdl.AgentMessage(
                metadata=mdl.WebUiChatMessageMetadata(
                    chat=mdl.WebUiChatDescriptor(chat_id=""),
                    time=we.Instant.now(),
                ),
                content="hello",
                reasoning="",
                tool_calls=[],
                errors=[],
            )
        )
        async with router:
            with pytest.raises(chan.SendError, match="delivery failed"):
                await router.send(message)
        await message.wait_finalized()

    async def test_duplicate_channel_type_is_rejected(self):
        with pytest.raises(ValueError, match="specified twice"):
            chan.ChannelRouter(
                Mock(spec_set=Agent),
                [chan.SystemChannel(), chan.SystemChannel()],
            )


class TestInbox:
    async def test_active_chat_message_is_appended_before_provider_request(
        self, make_agent, provider
    ):
        seen = asyncio.Event()
        original = provider.stream_agent_message

        async def observe(*args):
            result = await original(*args)
            seen.set()
            return result

        async with make_agent() as agent:
            provider.replies = [[]]
            provider.stream_agent_message = observe
            await agent.web_ui_channel.add_incoming_user_message(
                we.Instant.now(), "hello"
            )
            async with asyncio.timeout(5):
                await seen.wait()
            assert provider.requests[0][-1].role == "user"
            assert provider.requests[0][-1].content == "hello"

    async def test_messages_arriving_while_busy_are_batched(
        self, make_agent, provider
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        batched = asyncio.Event()
        original = provider.stream_agent_message
        count = 0

        async def observe(*args):
            nonlocal count
            count += 1
            if count == 1:
                started.set()
                await release.wait()
            result = await original(*args)
            if count == 2:
                batched.set()
            return result

        async with make_agent() as agent:
            provider.replies = [[], []]
            provider.stream_agent_message = observe
            busy = asyncio.create_task(agent.request_response())
            await started.wait()
            await agent.web_ui_channel.add_incoming_user_message(
                we.Instant.now(), "first"
            )
            await agent.web_ui_channel.add_incoming_user_message(
                we.Instant.now(), "second"
            )
            release.set()
            await busy
            async with asyncio.timeout(5):
                await batched.wait()
            assert [
                m.content for m in provider.requests[1] if m.role == "user"
            ] == ["first", "second"]

    async def test_router_can_stop_before_reader_tasks_first_run(
        self, router, monkeypatch
    ):
        router, _ = router

        async def incoming():
            await asyncio.Future()
            yield

        # No startup I/O yields: cancellation may precede first reader run.
        for channel in router.channels.values():
            monkeypatch.setattr(channel, "start", AsyncMock())
            monkeypatch.setattr(channel, "stop", AsyncMock())
            monkeypatch.setattr(channel, "incoming_messages", incoming)
        async with router:
            pass
        for channel in router.channels.values():
            channel.stop.assert_awaited_once()

    @pytest.mark.parametrize("after_compaction", [False, True])
    async def test_busy_arrival_is_deferred_until_current_work_finishes(
        self,
        make_agent,
        provider,
        client_factory,
        monkeypatch,
        after_compaction,
    ):
        inbox_processed = asyncio.Event()
        async with make_agent() as agent:
            if after_compaction:
                provider.replies = [[msg.AgentMessageContentPart(["summary"])]]
                await agent.compact_session()
            client = client_factory.constructions[0].client
            tool_context = Mock(spec_set=tool.ClientSessionTransactionContext)
            tool_context.call_tool.return_value = tool.ToolResult(
                raw_result=CallToolResult(
                    content=[], structured_content=None, meta=None
                ),
                content_string="finished local work",
            )
            monkeypatch.setattr(
                client,
                "with_session_transaction",
                Mock(return_value=contextlib.nullcontext(tool_context)),
            )
            web = agent.web_ui_channel
            send = AsyncMock(wraps=web.send)
            monkeypatch.setattr(web, "send", send)
            handle = agent._handle_first_unread_chat_locked

            async def observe_inbox(*args):
                await handle(*args)
                inbox_processed.set()

            monkeypatch.setattr(
                agent, "_handle_first_unread_chat_locked", observe_inbox
            )
            stream = provider.stream_agent_message

            async def arrive_while_streaming(*args):
                stream_reply = await stream(*args)

                async def produce():
                    if len(provider.requests) <= 2:
                        await web.add_incoming_user_message(
                            we.Instant.now(),
                            f"new instruction {len(provider.requests)}",
                        )
                    await stream_reply

                return produce()

            provider.requests.clear()
            provider.stream_agent_message = arrive_while_streaming
            provider.replies = [
                [
                    msg.AgentMessageToolPart(
                        [
                            msg.ToolCall(
                                function=msg.ToolCallFunction(
                                    name="local", arguments="{}"
                                )
                            )
                        ]
                    )
                ],
                [msg.AgentMessageContentPart(["current response"])],
                [msg.AgentMessageContentPart(["updated response"])],
                *[[] for _ in range(5)],
            ]
            await agent.request_response()
            async with asyncio.timeout(5):
                await inbox_processed.wait()
            assert [
                m.content for m in provider.requests[2] if m.role == "user"
            ] == ["new instruction 1", "new instruction 2"]
            assert not any(m.role == "user" for m in provider.requests[1])
            assert len(provider.requests) == 3
            assert not any(
                "error delivering" in content
                for content in [
                    await item.message.content
                    for item in agent.messages()
                    if item.message.role == "system"
                ]
            )
            assert [
                await call.args[0].content for call in send.await_args_list
            ] == ["current response", "updated response"]
            assert await web.num_unread_messages("") == 0
            assert [
                await item.message.content
                for item in agent.messages()
                if item.message.role == "user"
            ] == ["new instruction 1", "new instruction 2"]
