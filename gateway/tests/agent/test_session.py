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
import itertools as it
from unittest.mock import AsyncMock, Mock

import mcp.types
import pytest
import whenever as we
from fastmcp.client.client import CallToolResult
from hamcrest import assert_that, contains_exactly, has_properties

from clawp import channel as chan
from clawp import file, store, tool, util
from clawp import message as msg
from clawp import model as mdl
from clawp.agent import ChatSwitchError
from clawp.agent.session import Session
from clawp.provider import OpenrouterStreamReader

from .helper import ScriptedProvider, equivalent_message


class RecordingSender(chan.MessageSender):
    def __init__(self):
        self.sent = []

    def make_outgoing_start_metadata(self, chat):
        assert isinstance(chat, mdl.WebUiChatDescriptor)
        return (
            mdl.WebUiStartMessageMetadata(chat=chat),
            mdl.WebUiChatMessageMetadata,
        )

    async def send(self, message):
        assert message.finalized()
        self.sent.append(await message.model)


class FakeToolClient:
    def __init__(self):
        self.tools = {
            "lookup": mcp.types.Tool(
                name="lookup", inputSchema={"type": "object"}
            )
        }
        self.calls = []
        self.error = None

    @contextlib.contextmanager
    def with_session_transaction(self, tx):
        assert not tx.is_complete()
        yield self

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.error:
            raise self.error
        return tool.ToolResult(
            raw_result=CallToolResult(
                content=[], structured_content=None, meta=None
            ),
            content_string="found it",
        )


def lookup_call():
    return msg.AgentMessageToolPart(
        [
            msg.ToolCall(
                id="lookup-1",
                function=msg.ToolCallFunction(
                    name="lookup", arguments='{"query": "clawp"}'
                ),
            )
        ]
    )


class TestSession:
    @pytest.fixture
    def provider(self):
        return ScriptedProvider()

    @pytest.fixture
    def sender(self):
        return RecordingSender()

    @pytest.fixture
    def tool_client(self):
        return FakeToolClient()

    @pytest.fixture
    async def sessions_store(self, tmp_path):
        async with store.SessionsStore(tmp_path / "sessions") as sessions:
            yield sessions

    @pytest.fixture
    def incoming_getter(self):
        return AsyncMock(return_value=[])

    @pytest.fixture
    async def session(
        self, sessions_store, provider, sender, tool_client, incoming_getter
    ):
        info_manager = Mock(spec=file.InfoManager)
        info_manager.missing_messages = AsyncMock(return_value=[])
        async with Session(
            0,
            model_config=mdl.ModelConfig(
                name="scripted",
                doom_loop_max_requests=5,
                message_send_timeout=we.TimeDelta(seconds=5),
                request_timeout=we.TimeDelta(seconds=10),
            ),
            sessions_store=sessions_store.for_session(0),
            message_sender=sender,
            info_manager=info_manager,
            provider=provider,
            mcp_client=tool_client,
            active_chat=mdl.WebUiChatDescriptor(chat_id=""),
            incoming_message_getter=incoming_getter,
        ) as session:
            yield session

    async def test_append_user_message_prepends_metadata_without_responding(
        self, session, provider, sender
    ):
        chat = mdl.WebUiChatDescriptor(chat_id="")
        metadata = mdl.WebUiChatMessageMetadata(
            chat=chat, time=we.Instant.from_utc(2026, 1, 1)
        )
        async with await session.transaction() as tx:
            await tx.append_incoming_message(
                mdl.IncomingMessage(
                    chat=chat,
                    message=mdl.UserMessage(
                        metadata=metadata, content="hello"
                    ),
                )
            )

        messages = list(session.messages())
        assert session.num_messages == 2
        assert_that(
            messages,
            contains_exactly(
                has_properties(
                    message=has_properties(role="system"),
                    message_offset=mdl.MessageOffset(
                        session_seq=0, message_seq=0
                    ),
                ),
                has_properties(
                    message=has_properties(role="user"),
                    message_offset=mdl.MessageOffset(
                        session_seq=0, message_seq=1
                    ),
                ),
            ),
        )
        assert metadata.model_dump_json() in await messages[0].message.content
        assert await messages[1].message.model == mdl.UserMessage(
            metadata=metadata, content="hello"
        )
        assert provider.requests == []
        assert sender.sent == []

    async def test_append_system_message_does_not_add_chat_metadata(
        self, session, provider
    ):
        message = mdl.SystemMessage(
            metadata=mdl.InternalMessageMetadata(
                time=we.Instant.from_utc(2026, 1, 1)
            ),
            content="channel available",
        )
        async with await session.transaction() as tx:
            await tx.append_incoming_message(
                mdl.IncomingMessage(
                    chat=mdl.WebUiChatDescriptor(chat_id=""), message=message
                )
            )

        assert session.num_messages == 1
        assert await next(session.messages()).message.model == message
        assert provider.requests == []

    @pytest.mark.parametrize("role", ["user", "system"])
    async def test_append_incoming_message_serializes_messages_in_order(
        self, session, sessions_store, role
    ):
        chat = mdl.WebUiChatDescriptor(chat_id="")
        time = we.Instant.from_utc(2026, 1, 1, nanosecond=123456789)
        if role == "user":
            message = mdl.UserMessage(
                metadata=mdl.WebUiChatMessageMetadata(chat=chat, time=time),
                content="hello",
            )
        else:
            message = mdl.SystemMessage(
                metadata=mdl.InternalMessageMetadata(time=time),
                content="channel available",
            )
        async with await session.transaction() as tx:
            await tx.append_incoming_message(
                mdl.IncomingMessage(chat=chat, message=message)
            )

        _, persisted = await sessions_store.load_or_create(0)
        persisted_models = [await m.model for m in persisted]
        messages = [await m.message.model for m in session.messages()]
        assert messages
        assert all(
            equivalent_message(p, m)
            for p, m in it.zip_longest(persisted_models, messages)
        )

    @pytest.mark.parametrize("content", ["hello", "", None])
    async def test_response_is_finalized_and_stored_but_only_content_is_sent(
        self, session, sessions_store, provider, sender, tool_client, content
    ):
        parts: list[msg.AgentMessagePart] = [
            msg.AgentMessageReasoningPart(["thinking"])
        ]
        if content is not None:
            parts.append(msg.AgentMessageContentPart([content]))
        provider.replies = [parts]
        async with await session.transaction() as tx:
            await tx.append_internal_message(msg.SystemMessage, "context")
            await tx.request_responses()

        assert len(provider.requests) == 1
        assert_that(
            provider.requests[0],
            contains_exactly(has_properties(role="system", content="context")),
        )
        assert provider.offered_tools == [list(tool_client.tools.values())]
        response = list(session.messages())[-1].message
        assert response.finalized()
        model = await response.model
        assert model.reasoning == "thinking"
        assert model.metadata.chat == mdl.WebUiChatDescriptor(chat_id="")
        assert model.content == (content or "")
        assert sender.sent == ([model] if content else [])
        _, persisted = await sessions_store.load_or_create(0)
        assert equivalent_message(await persisted[-1].model, model)

    @pytest.mark.parametrize("fails", [False, True])
    async def test_tool_result_is_correlated_and_in_next_provider_context(
        self, session, provider, sender, tool_client, fails
    ):
        if fails:
            tool_client.error = ValueError("lookup unavailable")
        provider.replies = [
            [lookup_call()],
            [msg.AgentMessageContentPart(["answer"])],
        ]
        async with await session.transaction() as tx:
            await tx.request_responses()

        assert tool_client.calls == [("lookup", {"query": "clawp"})]
        assert len(provider.requests) == 2
        assert_that(
            provider.requests[1],
            contains_exactly(
                has_properties(
                    role="agent",
                    tool_calls=contains_exactly(has_properties(id="lookup-1")),
                ),
                has_properties(
                    role="tool",
                    tool_call_id="lookup-1",
                    content=(
                        "Error in tool call: lookup unavailable"
                        if fails
                        else "found it"
                    ),
                ),
            ),
        )
        assert [entry.message.role for entry in session.messages()] == [
            "agent",
            "tool",
            "agent",
        ]
        assert_that(
            sender.sent, contains_exactly(has_properties(content="answer"))
        )

    async def test_append_agent_message_handles_tools_without_continuation(
        self, session, provider, sender, tool_client
    ):
        async with await session.transaction() as tx:
            await tx.append_agent_message(
                util.StreamableList(
                    [msg.AgentMessageContentPart(["checking"]), lookup_call()]
                )
            )

        assert provider.requests == []
        assert tool_client.calls == [("lookup", {"query": "clawp"})]
        assert_that(
            sender.sent, contains_exactly(has_properties(content="checking"))
        )
        assert [entry.message.role for entry in session.messages()] == [
            "agent",
            "tool",
        ]

    async def test_completed_transaction_cannot_be_reused(self, session):
        tx = await session.transaction()
        async with tx:
            pass
        with pytest.raises(RuntimeError, match="already completed"):
            async with tx:
                pass

    async def test_inactive_transaction_rejects_write(self, session):
        tx = await session.transaction()
        with pytest.raises(RuntimeError, match="not active"):
            await tx.append_internal_message(msg.SystemMessage, "outside")
        async with tx:
            pass

    async def test_transaction_wait_completes_after_exception(self, session):
        tx = await session.transaction()
        with pytest.raises(ValueError):
            async with tx:
                raise ValueError("failed operation")
        await tx.wait()
        assert tx.is_complete()

    async def test_system_transaction_prevents_chat_switching(self, session):
        async with await session.system_channel_transaction() as tx:
            with pytest.raises(ChatSwitchError):
                tx.active_chat = mdl.WebUiChatDescriptor(chat_id="")
            assert tx.active_chat == mdl.SystemChatDescriptor(chat_id="")

    async def test_system_transaction_restores_chat_after_error(self, session):
        with pytest.raises(ValueError):
            async with await session.system_channel_transaction():
                raise ValueError("system operation failed")
        async with await session.transaction() as tx:
            assert tx.active_chat == mdl.WebUiChatDescriptor(chat_id="")

    async def test_system_transaction_records_entry_and_exit(self, session):
        async with await session.system_channel_transaction():
            pass
        contents = [await m.message.content for m in session.messages()]
        assert len(contents) == 2
        assert "cannot switch away" in contents[0]
        assert "switched back" in contents[1]

    async def test_provider_request_error_releases_transaction(
        self, session, provider
    ):
        provider.stream_agent_message = AsyncMock(
            side_effect=ValueError("provider failed")
        )
        with pytest.raises(ValueError, match="provider failed"):
            async with await session.transaction() as tx:
                await tx.request_responses()
        async with await session.transaction() as tx:
            await tx.append_internal_message(msg.SystemMessage, "recovered")
        assert (
            await list(session.messages())[-1].message.content == "recovered"
        )

    async def test_send_error_is_reported_in_continuation_context(
        self, session, provider, sender
    ):
        sender.send = AsyncMock(
            side_effect=[ValueError("delivery failed"), None]
        )
        provider.replies = [
            [msg.AgentMessageContentPart(["first"])],
            [msg.AgentMessageContentPart(["retry"])],
        ]
        async with await session.transaction() as tx:
            await tx.request_responses()
        context = provider.requests[1]
        assert context[-1].role == "system"
        assert "delivery failed" in context[-1].content
        assert context[-2].content == "first"

    async def test_storage_error_does_not_discard_in_memory_message(
        self, session, sessions_store, monkeypatch
    ):
        monkeypatch.setattr(
            sessions_store,
            "append_message",
            AsyncMock(side_effect=OSError("disk full")),
        )
        async with await session.transaction() as tx:
            await tx.append_internal_message(msg.SystemMessage, "retained")
        assert await next(session.messages()).message.content == "retained"

    async def test_request_loop_stops_at_configured_bound(
        self, session, provider, incoming_getter
    ):
        provider.replies = [[lookup_call()] for _ in range(6)]
        async with await session.transaction() as tx:
            await tx.request_responses()
        assert len(provider.requests) == 5
        assert incoming_getter.await_count == 5

    async def test_malformed_tool_arguments_become_correlated_error(
        self, session, provider, tool_client
    ):
        provider.replies = [
            [
                msg.AgentMessageToolPart(
                    [
                        msg.ToolCall(
                            id="invalid",
                            function=msg.ToolCallFunction(
                                name="lookup", arguments="{"
                            ),
                        )
                    ]
                )
            ],
            [],
        ]
        async with await session.transaction() as tx:
            await tx.request_responses()
        result = provider.requests[1][-1]
        assert result.role == "tool"
        assert result.tool_call_id == "invalid"
        assert result.content.startswith("Error in tool call:")
        assert tool_client.calls == []

    async def test_request_timeout_cancels_provider(
        self, session, provider, monkeypatch
    ):
        timeout = asyncio.timeout
        cancelled = asyncio.Event()

        async def blocked_request(*_args):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        provider.stream_agent_message = blocked_request

        def immediate_timeout(_delay):
            return timeout(0)

        monkeypatch.setattr(asyncio, "timeout", immediate_timeout)
        async with await session.transaction() as tx:
            await tx.request_responses()
        assert cancelled.is_set()

    async def test_cancelled_request_releases_transaction(
        self, session, provider
    ):
        started = asyncio.Event()

        async def blocked_request(*_args):
            started.set()
            await asyncio.Future()

        provider.stream_agent_message = blocked_request

        async def request():
            async with await session.transaction() as tx:
                await tx.request_responses()

        task = asyncio.create_task(request())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with await session.transaction() as tx:
            await tx.append_internal_message(
                msg.SystemMessage, "after cancellation"
            )
        assert session.num_messages == 1

    async def test_transaction_holds_compound_writes_together(self, session):
        waiting = asyncio.Event()

        async def second_writer():
            waiting.set()
            async with await session.transaction() as tx:
                await tx.append_internal_message(msg.SystemMessage, "second")

        async with await session.transaction() as tx:
            await tx.append_internal_message(msg.SystemMessage, "first-a")
            task = asyncio.create_task(second_writer(), eager_start=True)
            await waiting.wait()
            assert not task.done()
            await tx.append_internal_message(msg.SystemMessage, "first-b")
        await task
        assert [await m.message.content for m in session.messages()] == [
            "first-a",
            "first-b",
            "second",
        ]

    async def test_shutdown_waits_for_transaction_completion(
        self, sessions_store, provider, sender, tool_client
    ):
        info = Mock(spec_set=file.InfoManager)
        info.missing_messages = AsyncMock(return_value=[])
        session = Session(
            0,
            model_config=mdl.ModelConfig(
                name="test",
                doom_loop_max_requests=5,
                message_send_timeout=we.TimeDelta(seconds=5),
                request_timeout=we.TimeDelta(seconds=10),
            ),
            sessions_store=sessions_store.for_session(0),
            message_sender=sender,
            info_manager=info,
            provider=provider,
            mcp_client=tool_client,
            active_chat=mdl.WebUiChatDescriptor(chat_id=""),
        )
        await session.__aenter__()
        tx = await session.transaction()
        async with tx:
            shutdown = asyncio.create_task(
                session.__aexit__(None, None, None), eager_start=True
            )
            assert not shutdown.done()
            await tx.append_internal_message(msg.SystemMessage, "final")
        await shutdown
        assert tx.is_complete()

    async def test_stream_is_published_before_finalization_and_persisted_after(
        self, session, provider, sessions_store, sender
    ):
        release = asyncio.Event()
        published = asyncio.Event()
        observations = []

        async def subscribe():
            async for entry in session.subscribe():
                observations.append(entry)
                published.set()
                break

        async def stream_agent_message(parts, *_args):
            async def stream():
                await parts.append(msg.AgentMessageContentPart(["hello"]))
                await release.wait()
                await parts.finalize()

            return stream()

        async def request():
            async with await session.transaction() as tx:
                await tx.request_responses()

        provider.stream_agent_message = stream_agent_message
        subscriber = asyncio.create_task(subscribe(), eager_start=True)
        task = asyncio.create_task(request())
        try:
            await published.wait()
            (entry,) = observations
            assert not entry.message.finalized()
            assert sender.sent == []
            _, persisted = await sessions_store.load_or_create(0)
            assert persisted == []
        finally:
            release.set()
            await task
            await subscriber
        assert entry.message.finalized()
        _, persisted = await sessions_store.load_or_create(0)
        assert equivalent_message(
            await persisted[0].model, await entry.message.model
        )

    async def test_send_timeout_reports_error_and_cancels_send(
        self, session, provider, sender, monkeypatch
    ):
        timeout = asyncio.timeout
        cancelled = asyncio.Event()

        async def send(_message):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        sender.send = send
        provider.replies = [[msg.AgentMessageContentPart(["hello"])], []]

        def immediate_send_timeout(delay):
            return timeout(0 if delay == 5 else delay)

        monkeypatch.setattr(asyncio, "timeout", immediate_send_timeout)
        async with await session.transaction() as tx:
            await tx.request_responses()
        assert cancelled.is_set()
        assert "TimeoutError" in provider.requests[1][-1].content

    async def test_multiple_waiting_transactions_do_not_interleave(
        self, session
    ):
        first_acquired = asyncio.Event()
        finish_first = asyncio.Event()
        second_acquired = asyncio.Event()

        async def first_waiter():
            async with await session.transaction():
                first_acquired.set()
                await finish_first.wait()

        async def second_waiter():
            async with await session.transaction():
                second_acquired.set()

        async with await session.transaction():
            first = asyncio.create_task(first_waiter(), eager_start=True)
            second = asyncio.create_task(second_waiter(), eager_start=True)
        try:
            await first_acquired.wait()
            assert not second_acquired.is_set()
        finally:
            finish_first.set()
            await asyncio.gather(first, second)

    async def test_session_operation_runs_after_correlated_tool_result(
        self, session, provider, tool_client
    ):
        observed = []

        async def operation(tx):
            observed.extend(entry.message.role for entry in tx.messages())
            await tx.append_internal_message(msg.SystemMessage, "operation")

        tool_client.call_tool = AsyncMock(
            return_value=tool.SessionOperationToolResult(
                raw_result=CallToolResult(
                    content=[], structured_content=None, meta=None
                ),
                content_string="result",
                operation=operation,
            )
        )
        provider.replies = [[lookup_call()], []]
        async with await session.transaction() as tx:
            await tx.request_responses()
        assert observed == ["agent", "tool"]
        assert provider.requests[1][-1].content == "operation"

    async def test_cancelling_stream_finalizes_partial_message(
        self, session, provider, sender
    ):
        started = asyncio.Event()

        async def chunks():
            started.set()
            await asyncio.Future()
            yield

        async def stream(parts, *_args):
            # SDK stream is an async iterable; use the real reader with a
            # local blocked iterator rather than opening an HTTP response.
            reader = OpenrouterStreamReader(parts, chunks())  # pyright: ignore[reportArgumentType]
            return reader.read_message()

        provider.stream_agent_message = stream

        async def request():
            async with await session.transaction() as tx:
                await tx.request_responses()

        task = asyncio.create_task(request())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        message = list(session.messages())[-1].message
        await message.wait_finalized()
        assert message.finalized()
        assert sender.sent == []

    async def test_provider_stream_failure_finalizes_without_sending(
        self, session, provider, sender
    ):
        async def chunks():
            raise OSError("stream failed")
            yield  # pyright: ignore[reportUnreachable]

        async def stream(parts, *_args):
            reader = OpenrouterStreamReader(parts, chunks())  # pyright: ignore[reportArgumentType]
            return reader.read_message()

        provider.stream_agent_message = stream
        with pytest.raises(ExceptionGroup) as error:
            async with await session.transaction() as tx:
                await tx.request_responses()
        assert error.value.subgroup(OSError) is not None
        message = list(session.messages())[-1].message
        await message.wait_finalized()
        assert message.finalized()
        assert sender.sent == []

    async def test_multiple_tool_calls_preserve_call_order_in_continuation(
        self, session, provider
    ):
        calls = [
            msg.ToolCall(
                id=id,
                function=msg.ToolCallFunction(name="lookup", arguments="{}"),
            )
            for id in ["first", "second"]
        ]
        provider.replies = [[msg.AgentMessageToolPart(calls)], []]
        async with await session.transaction() as tx:
            await tx.request_responses()
        assert [
            m.tool_call_id
            for m in provider.requests[1]
            if isinstance(m, mdl.ToolMessage)
        ] == ["first", "second"]

    async def test_incoming_message_follows_complete_tool_batch(
        self, session, provider, tool_client, incoming_getter
    ):
        chat = mdl.WebUiChatDescriptor(chat_id="")
        incoming = mdl.IncomingMessage(
            chat=chat,
            message=mdl.UserMessage(
                metadata=mdl.WebUiChatMessageMetadata(
                    chat=chat, time=we.Instant.now()
                ),
                content="arrived during tools",
            ),
        )
        original = tool_client.call_tool

        async def arrive_during_tool(*args):
            incoming_getter.return_value = [incoming]
            return await original(*args)

        tool_client.call_tool = arrive_during_tool
        calls = [
            msg.ToolCall(
                id=id,
                function=msg.ToolCallFunction(name="lookup", arguments="{}"),
            )
            for id in ["first", "second"]
        ]
        provider.replies = [[msg.AgentMessageToolPart(calls)], []]
        async with await session.transaction() as tx:
            await tx.request_responses()
        context = provider.requests[1]
        assert [m.role for m in context] == [
            "agent",
            "tool",
            "tool",
            "system",
            "user",
        ]
        assert [m.tool_call_id for m in context if m.role == "tool"] == [
            "first",
            "second",
        ]
        assert context[-1].content == "arrived during tools"

    async def test_system_response_does_not_consume_channel_input(
        self, session, provider, incoming_getter, sender, monkeypatch
    ):
        monkeypatch.setattr(
            sender,
            "make_outgoing_start_metadata",
            chan.SystemChannel().make_outgoing_start_metadata,
        )
        provider.replies = [[]]
        async with await session.system_channel_transaction() as tx:
            await tx.request_responses()
        incoming_getter.assert_not_awaited()
