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

# Channel-boundary tests inspect queued state and persist/reload it directly.
# pyright: reportPrivateUsage=false

import asyncio
import collections.abc as cl_abc
import dataclasses as dc
import threading
import uuid
from unittest.mock import AsyncMock, Mock

import pytest
import whenever as we

from clawp import channel as chan
from clawp import message as msg
from clawp import model as mdl
from clawp.agent import Agent, AgentRepository
from clawp.channel import github, matrix


def outgoing(channel, chat, content="reply"):
    start, full_type = channel.make_outgoing_start_metadata(chat)
    return msg.AgentMessage.from_model(
        mdl.AgentMessage(
            metadata=full_type(**start.model_dump(), time=we.Instant.now()),
            content=content,
            reasoning="",
            tool_calls=[],
            errors=[],
        )
    )


def agent_identity(name):
    agent = Mock(spec_set=Agent)
    agent.information = mdl.AgentInformation(
        id=uuid.uuid4(),
        name=name,
        personality=mdl.AgentPersonality(
            name="local",
            personality_files=[],
            tools=mdl.ToolSpecification(include="*", exclude=[], options={}),
        ),
    )
    return agent


@dc.dataclass
class BuiltinChat:
    channel: chan.WebUiChannel | chan.AgentChannel
    chat: mdl.WebUiChatDescriptor | mdl.AgentChatDescriptor
    receive: cl_abc.Callable[[str], cl_abc.Awaitable[None]]

    async def count(self):
        return await self.channel.num_unread_messages(self.chat.chat_id)

    async def read(self):
        return await self.channel.get_unread_messages(self.chat.chat_id)

    async def send(self, content="reply"):
        message = outgoing(self.channel, self.chat, content)
        await self.channel.send(message)
        await message.wait_finalized()


@pytest.fixture(params=["web_ui", "agent"])
async def builtin_chat(request, tmp_path):
    local = agent_identity("Local")
    if request.param == "web_ui":
        channel = chan.WebUiChannel(tmp_path, mdl.WebUiChannelState())
        chat = mdl.WebUiChatDescriptor(chat_id="")

        async def receive(content):
            await channel.add_incoming_user_message(we.Instant.now(), content)

    else:
        peer = agent_identity("Peer")
        repo = Mock(spec_set=AgentRepository)
        repo.get_agent.return_value = peer
        channel = chan.AgentChannel(repo, tmp_path, mdl.AgentChannelState())
        peer_channel = Mock(spec_set=chan.AgentChannel)
        peer.channels = {"agent": peer_channel}
        chat = mdl.AgentChatDescriptor(chat_id=str(peer.information.id))

        async def receive(content):
            message = outgoing(channel, chat, content)
            await channel.add_incoming_agent_message(message, peer)
            await message.wait_finalized()

    await channel.start(local)
    try:
        yield BuiltinChat(channel, chat, receive)
    finally:
        await channel.stop()


class TestBuiltinSend:
    async def test_send_keeps_pending_input_unread(self, builtin_chat):
        await builtin_chat.receive("first")
        await builtin_chat.send()
        await builtin_chat.receive("second")
        await builtin_chat.send("another reply")
        assert await builtin_chat.count() == 2
        assert [m.message.content for m in await builtin_chat.read()] == [
            "first",
            "second",
        ]
        assert await builtin_chat.count() == 0
        assert await builtin_chat.read() == []

    async def test_outgoing_only_suffix_is_not_unread(self, builtin_chat):
        await builtin_chat.send()
        await builtin_chat.send("another reply")
        assert await builtin_chat.count() == 0
        assert await builtin_chat.read() == []

    @pytest.mark.parametrize("pause_after_append", [False, True])
    async def test_input_arriving_during_send_remains_unread(
        self, builtin_chat, monkeypatch, pause_after_append
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        original = builtin_chat.channel._append_message

        async def pause_outgoing(*args):
            if pause_after_append:
                await original(*args)
            if isinstance(args[-1], mdl.AgentMessage):
                started.set()
                await release.wait()
            if not pause_after_append:
                await original(*args)

        monkeypatch.setattr(
            builtin_chat.channel, "_append_message", pause_outgoing
        )
        sending = asyncio.create_task(builtin_chat.send())
        await started.wait()
        await builtin_chat.receive("arrived during send")
        release.set()
        await sending
        assert await builtin_chat.count() == 1
        assert [m.message.content for m in await builtin_chat.read()] == [
            "arrived during send"
        ]

    async def test_restart_keeps_input_before_and_after_outgoing(
        self, builtin_chat
    ):
        await builtin_chat.receive("already read")
        await builtin_chat.read()
        await builtin_chat.receive("pending before send")
        await builtin_chat.send()
        await builtin_chat.receive("pending after send")
        channel = builtin_chat.channel
        # Reload both persisted history and serialized cursor state.
        state = type(channel._state).model_validate_json(
            channel._state.model_dump_json()
        )
        agent = channel._agent
        await channel.stop()
        channel._state = state
        await channel.start(agent)
        assert await builtin_chat.count() == 2
        assert [m.message.content for m in await builtin_chat.read()] == [
            "pending before send",
            "pending after send",
        ]

    @pytest.mark.parametrize("incoming_first", [False, True])
    async def test_concurrent_first_writes_survive_reload(
        self, builtin_chat, monkeypatch, incoming_first
    ):
        channel = builtin_chat.channel
        if isinstance(channel, chan.WebUiChannel):
            io = channel._messages_io
        else:
            io = channel._io_for_chat(uuid.UUID(builtin_chat.chat.chat_id))
        entered = asyncio.Queue()
        original = channel._append_message

        async def observe_append(*args):
            entered.put_nowait(None)
            await original(*args)

        monkeypatch.setattr(channel, "_append_message", observe_append)
        notifications = channel.incoming_messages()
        published = asyncio.create_task(anext(notifications), eager_start=True)
        try:
            # Both operations start before the first append/create/retry can
            # complete. Use the real file IO lock, not simulated disk writes.
            async with io._lock:
                operations = [
                    builtin_chat.send(),
                    builtin_chat.receive("concurrent input"),
                ]
                if incoming_first:
                    operations.reverse()
                first = asyncio.create_task(operations[0])
                await entered.get()
                second = asyncio.create_task(operations[1])
                await entered.get()
            await asyncio.gather(first, second)
            async with asyncio.timeout(5):
                assert (await published).message.content == "concurrent input"
        finally:
            published.cancel()
            await asyncio.gather(published, return_exceptions=True)
            await notifications.aclose()

        state = type(channel._state).model_validate_json(
            channel._state.model_dump_json()
        )
        agent = channel._agent
        await channel.stop()
        channel._state = state
        await channel.start(agent)
        if isinstance(channel, chan.WebUiChannel):
            history = channel._messages
        else:
            history = channel._messages[uuid.UUID(builtin_chat.chat.chat_id)]
        expected = ["reply", "concurrent input"]
        if incoming_first:
            expected.reverse()
        assert [m.content for m in history] == expected
        assert await builtin_chat.count() == 1
        assert [m.message.content for m in await builtin_chat.read()] == [
            "concurrent input"
        ]
        assert await builtin_chat.read() == []

    async def test_input_is_not_consumed_before_persistence_finishes(
        self, builtin_chat, monkeypatch
    ):
        channel = builtin_chat.channel
        if isinstance(channel, chan.WebUiChannel):
            io = channel._messages_io
        else:
            io = channel._io_for_chat(uuid.UUID(builtin_chat.chat.chat_id))
        append_entered = asyncio.Event()
        original = io.append

        async def observe_append(message):
            append_entered.set()
            await original(message)

        monkeypatch.setattr(io, "append", observe_append)
        receiving = None
        try:
            async with io._lock:
                receiving = asyncio.create_task(
                    builtin_chat.receive("pending write")
                )
                # Agent-message finalization may yield before persistence;
                # wait for the real append call, not just task startup.
                async with asyncio.timeout(5):
                    await append_entered.wait()
                assert await builtin_chat.count() == 0
                assert await builtin_chat.read() == []
        finally:
            if receiving is not None:
                await receiving
        assert [m.message.content for m in await builtin_chat.read()] == [
            "pending write"
        ]

    @pytest.mark.parametrize("cancellation", ["cancel", "timeout", "repeated"])
    async def test_cancel_after_write_preserves_cursor_alignment(
        self, builtin_chat, monkeypatch, cancellation
    ):
        channel = builtin_chat.channel
        if isinstance(channel, chan.WebUiChannel):
            io = channel._messages_io
        else:
            io = channel._io_for_chat(uuid.UUID(builtin_chat.chat.chat_id))
        loop = asyncio.get_running_loop()
        written = asyncio.Event()
        worker_finished = asyncio.Event()
        release_worker = threading.Event()
        original = io._sync_append

        def pause_after_write(model):
            original(model)
            loop.call_soon_threadsafe(written.set)
            try:
                assert release_worker.wait(5), "test did not release writer"
            finally:
                loop.call_soon_threadsafe(worker_finished.set)

        monkeypatch.setattr(io, "_sync_append", pause_after_write)
        timeout = asyncio.timeout(None)

        async def send():
            async with timeout:
                await builtin_chat.send()

        sending = asyncio.create_task(send())
        try:
            await written.wait()
            if cancellation == "timeout":
                timeout.reschedule(loop.time())
            else:
                sending.cancel()
            # Let cancellation run while the real worker is still blocked.
            checkpoint = asyncio.Event()
            loop.call_soon(checkpoint.set)
            await checkpoint.wait()
            if cancellation == "repeated":
                sending.cancel()
                checkpoint.clear()
                loop.call_soon(checkpoint.set)
                await checkpoint.wait()
            assert not sending.done()
            # A new writer must wait for the cancelled owner's commit, too.
            receiving = asyncio.create_task(
                builtin_chat.receive("new input"), eager_start=True
            )
            assert not receiving.done()
        finally:
            release_worker.set()
        with pytest.raises(
            TimeoutError
            if cancellation == "timeout"
            else asyncio.CancelledError
        ):
            await sending
        await worker_finished.wait()
        await receiving
        monkeypatch.setattr(io, "_sync_append", original)
        assert [m.message.content for m in await builtin_chat.read()] == [
            "new input"
        ]
        state = type(channel._state).model_validate_json(
            channel._state.model_dump_json()
        )
        agent = channel._agent
        await channel.stop()
        channel._state = state
        await channel.start(agent)
        assert await builtin_chat.count() == 0
        assert await builtin_chat.read() == []

    async def test_failed_append_keeps_pending_input(
        self, builtin_chat, monkeypatch
    ):
        await builtin_chat.receive("pending")
        monkeypatch.setattr(
            builtin_chat.channel,
            "_append_message",
            AsyncMock(side_effect=OSError("disk full")),
        )
        with pytest.raises(OSError, match="disk full"):
            await builtin_chat.send()
        assert [m.message.content for m in await builtin_chat.read()] == [
            "pending"
        ]


async def test_crossed_agent_sends_keep_both_inboxes(tmp_path):
    left, right = agent_identity("Left"), agent_identity("Right")
    repo = Mock(spec_set=AgentRepository)
    agents = {left.information.id: left, right.information.id: right}
    repo.get_agent.side_effect = agents.__getitem__
    left_channel = chan.AgentChannel(
        repo, tmp_path / "left", mdl.AgentChannelState()
    )
    right_channel = chan.AgentChannel(
        repo, tmp_path / "right", mdl.AgentChannelState()
    )
    left.channels = {"agent": left_channel}
    right.channels = {"agent": right_channel}
    await left_channel.start(left)
    await right_channel.start(right)
    try:
        to_right = outgoing(
            left_channel,
            mdl.AgentChatDescriptor(chat_id=str(right.information.id)),
            "from left",
        )
        to_left = outgoing(
            right_channel,
            mdl.AgentChatDescriptor(chat_id=str(left.information.id)),
            "from right",
        )
        await asyncio.gather(
            left_channel.send(to_right), right_channel.send(to_left)
        )
        assert (
            await left_channel.num_unread_messages(str(right.information.id))
            == 1
        )
        assert (
            await right_channel.num_unread_messages(str(left.information.id))
            == 1
        )
        assert [
            m.message.content
            for m in await left_channel.get_unread_messages(
                str(right.information.id)
            )
        ] == ["from right"]
        assert [
            m.message.content
            for m in await right_channel.get_unread_messages(
                str(left.information.id)
            )
        ] == ["from left"]
    finally:
        await left_channel.stop()
        await right_channel.stop()


@pytest.fixture(params=["github", "matrix"])
async def external_chat(request, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAWP_CHANNEL_TEST_SECRET", "unused")
    secret = mdl.EnvironmentSecretValue(
        variable_name="CLAWP_CHANNEL_TEST_SECRET"
    )
    local = agent_identity("Local")
    if request.param == "github":
        client = Mock(spec_set=github.GithubAppClient)
        client.login = "local[bot]"
        monkeypatch.setattr(
            github, "GithubAppClient", Mock(return_value=client)
        )
        state = mdl.GithubChannelState()
        channel = chan.GithubChannel(
            mdl.GithubAccountConfig(
                app_id=1,
                installation_id=2,
                private_key=secret,
                organization="owner",
                agent_email="local@example.org",
            ),
            state,
        )
        chat = mdl.GithubChatDescriptor(
            chat_id="owner/repo#1",
            repo_full_name="owner/repo",
            issue_type="issue",
            issue_number=1,
            issue_title="Issue",
            issue_author="author",
        )
        monkeypatch.setattr(
            channel, "get_chat_descriptor", AsyncMock(return_value=chat)
        )
        transport = Mock()
        monkeypatch.setattr(channel, "_create_comment_sync", transport)

        def receive(content):
            message = mdl.UserMessage(
                metadata=mdl.GithubChatMessageMetadata(
                    chat=chat,
                    time=we.Instant.now(),
                    comment_author_login="author",
                    comment_type="comment",
                ),
                content=content,
            )
            state.unread_messages.setdefault(chat.chat_id, []).append(
                mdl.IncomingMessage(chat=chat, message=message)
            )
    else:
        client = Mock(spec_set=matrix.nio.AsyncClient)
        monkeypatch.setattr(
            matrix.nio, "AsyncClient", Mock(return_value=client)
        )
        channel = chan.MatrixChannel(
            tmp_path,
            mdl.MatrixAccountConfig(
                homeserver="https://matrix.example.org",
                username="@local:example.org",
                password=secret,
                device_id="id",
            ),
        )
        channel._agent = local
        chat = mdl.MatrixChatDescriptor(chat_id="!room", room_name="Room")
        transport = client.room_send
        channel._unread_message_events[chat.chat_id] = []

        def receive(content):
            metadata = mdl.MatrixChatMessageMetadata(
                chat=chat,
                time=we.Instant.now(),
                sender_id="@peer:example.org",
                sender_name="Peer",
            )
            channel._unread_message_events[chat.chat_id].append(
                matrix.MatrixChannel.RoomMessageEvent(
                    room=Mock(spec_set=matrix.nio.MatrixRoom),
                    event=Mock(event_id=content),
                    incoming_message=mdl.IncomingMessage(
                        chat=chat,
                        message=mdl.MatrixChatMessage(
                            role="user", metadata=metadata, content=content
                        ),
                    ),
                )
            )

    yield channel, chat, receive, transport


class TestExternalSend:
    async def test_send_does_not_consume_pending_input(self, external_chat):
        channel, chat, receive, transport = external_chat
        receive("pending")
        message = outgoing(channel, chat)
        await channel.send(message)
        transport.assert_called_once()
        assert await channel.num_unread_messages(chat.chat_id) == 1
        assert [
            m.message.content
            for m in await channel.get_unread_messages(chat.chat_id)
        ] == ["pending"]
        assert await channel.get_unread_messages(chat.chat_id) == []

    async def test_failed_send_does_not_consume_input(self, external_chat):
        channel, chat, receive, transport = external_chat
        receive("pending")
        transport.side_effect = OSError("transport failed")
        message = outgoing(channel, chat)
        with pytest.raises(OSError, match="transport failed"):
            await channel.send(message)
        assert [
            m.message.content
            for m in await channel.get_unread_messages(chat.chat_id)
        ] == ["pending"]

    async def test_input_arriving_during_transport_remains_unread(
        self, external_chat
    ):
        channel, chat, receive, transport = external_chat
        receive("before send")

        def arrive_during_send(*_args, **_kwargs):
            receive("during send")

        transport.side_effect = arrive_during_send
        message = outgoing(channel, chat)
        await channel.send(message)
        assert await channel.num_unread_messages(chat.chat_id) == 2
        assert [
            m.message.content
            for m in await channel.get_unread_messages(chat.chat_id)
        ] == ["before send", "during send"]
