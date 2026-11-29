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

import pytest

import clawp.agent
import clawp.file
from clawp import channel as chan
from clawp import message as msg
from clawp import model as mdl


def reply(content):
    return [msg.AgentMessageContentPart([content])]


class TestCompaction:
    async def test_summary_starts_new_session(self, make_agent, provider):
        async with make_agent() as agent:
            provider.replies = [reply("remember this")]
            await agent.compact_session()
            newest = [
                m
                for m in agent.messages()
                if m.message_offset.session_seq == 1
            ]
            assert newest
            assert "remember this" in await newest[-1].message.content

    async def test_summary_uses_system_chat_without_changing_active_chat(
        self, make_agent, provider
    ):
        async with make_agent() as agent:
            provider.replies = [reply("summary")]
            await agent.compact_session()
            summaries = [
                await m.message.model
                for m in agent.messages()
                if m.message.role == "agent"
            ]
            assert summaries[0].metadata.chat == mdl.SystemChatDescriptor(
                chat_id=""
            )
            assert agent.state.active_chat == mdl.WebUiChatDescriptor(
                chat_id=""
            )

    async def test_empty_summaries_have_bounded_retries(
        self, make_agent, provider
    ):
        attempts = clawp.agent.Agent.MAX_REQUEST_COMPACTION_SUMMARY_ATTEMPTS
        async with make_agent() as agent:
            provider.replies = [[] for _ in range(attempts)]
            with pytest.raises(
                clawp.agent.CompactionError, match="no compaction summary"
            ):
                await agent.compact_session()
            assert len(provider.requests) == attempts
            assert {
                m.message_offset.session_seq for m in agent.messages()
            } == {0}

    async def test_provider_failure_preserves_old_session(
        self, make_agent, provider
    ):
        async def fail(*_args):
            raise ValueError("provider failed")

        async with make_agent() as agent:
            provider.stream_agent_message = fail
            with pytest.raises(clawp.agent.CompactionError):
                await agent.compact_session()
            assert agent.state.active_chat == mdl.WebUiChatDescriptor(
                chat_id=""
            )
            assert {
                m.message_offset.session_seq for m in agent.messages()
            } == {0}

    async def test_response_waiting_for_compaction_writes_to_new_session(
        self, make_agent, provider
    ):
        started = asyncio.Event()
        release = asyncio.Event()
        original = provider.stream_agent_message

        async def gated(parts, messages, tools):
            if not started.is_set():
                started.set()
                await release.wait()
            return await original(parts, messages, tools)

        async with make_agent() as agent:
            provider.replies = [reply("summary"), reply("after rollover")]
            provider.stream_agent_message = gated
            compact = asyncio.create_task(agent.compact_session())
            await started.wait()
            respond = asyncio.create_task(
                agent.request_response(), eager_start=True
            )
            try:
                assert not respond.done()
            finally:
                release.set()
                await compact
                await respond
            last = list(agent.messages())[-1]
            assert last.message_offset.session_seq == 1
            assert await last.message.content == "after rollover"

    async def test_subscription_continues_in_order_across_rollover(
        self, make_agent, provider
    ):
        async with make_agent() as agent:
            observed = []
            finished = asyncio.Event()

            async def collect():
                async for entry in agent.subscribe():
                    observed.append(entry.message_offset)
                    if await entry.message.content == "after rollover":
                        finished.set()
                        break

            task = asyncio.create_task(collect(), eager_start=True)
            try:
                provider.replies = [reply("summary"), reply("after rollover")]
                await agent.compact_session()
                await agent.request_response()
                async with asyncio.timeout(5):
                    await finished.wait()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert observed == sorted(observed)
            assert {offset.session_seq for offset in observed} == {0, 1}


class TestChatSwitching:
    async def test_same_chat_is_rejected(self, make_agent):
        agent = make_agent()
        tx = Mock()
        tx.active_chat = agent.state.active_chat
        with pytest.raises(ValueError, match="same"):
            agent.switch_active_chat(agent.state.active_chat, tx)

    async def test_system_chat_cannot_be_selected(self, make_agent):
        agent = make_agent()
        tx = Mock()
        tx.active_chat = agent.state.active_chat
        with pytest.raises(clawp.agent.ChatSwitchError):
            agent.switch_active_chat(mdl.SystemChatDescriptor(chat_id=""), tx)

    async def test_switch_updates_transaction_and_persistent_state(
        self, make_agent
    ):
        agent = make_agent()
        tx = Mock()
        tx.active_chat = agent.state.active_chat
        chat = mdl.AgentChatDescriptor(chat_id="peer")
        agent.switch_active_chat(chat, tx)
        assert tx.active_chat == chat
        assert agent.state.active_chat == chat

    async def test_cannot_remove_builtin_channel(self, make_agent):
        async with make_agent() as agent:
            with pytest.raises(ValueError, match="no channel"):
                await agent.remove_channel("web_ui")

    async def test_cannot_add_channel_without_identity(self, make_agent):
        async with make_agent() as agent:
            with pytest.raises(ValueError, match="without ID"):
                await agent.add_channel(chan.SystemChannel())


class TestRepository:
    async def test_hatching_requires_running_repository(self, make_repository):
        with pytest.raises(RuntimeError, match="not running"):
            await make_repository().hatch_agent("Local", "software_engineer")

    async def test_unknown_agent_raises_keyerror(self, make_repository):
        async with make_repository() as repo:
            with pytest.raises(KeyError):
                repo.get_agent(uuid.uuid4())

    async def test_missing_personality_does_not_register_agent(
        self, make_repository
    ):
        async with make_repository() as repo:
            with pytest.raises(clawp.file.PersonalityNotFoundError):
                await repo.hatch_agent("Local", "not-a-personality")
            assert list(repo.iter_agents()) == []

    async def test_discovery_ignores_invalid_directories(
        self, make_repository, tmp_path
    ):
        base = tmp_path / "agents"
        base.mkdir()
        (base / "not-a-uuid").mkdir()
        (base / "not-a-directory").write_text("ignored")
        async with make_repository() as repo:
            assert list(repo.iter_agents()) == []


class TestChannelAssignment:
    @pytest.fixture
    async def channel(self):
        channel = Mock(spec_set=chan.MatrixChannel)
        channel.id = "account"
        channel.type = "matrix"
        channel.required_tools = frozenset()
        channel.info_message_specs = frozenset()
        channel.start = AsyncMock()
        channel.stop = AsyncMock()
        channel.get_extra_shell_env = AsyncMock(
            return_value={"EXTERNAL": "value"}
        )
        channel.status = asyncio.get_running_loop().create_future()
        channel.status.set_result(
            mdl.MatrixChannelStatus(available=True, username="account")
        )

        async def incoming():
            await asyncio.Future()
            yield

        channel.incoming_messages.side_effect = incoming
        return channel

    async def test_assignment_records_claim_and_starts_channel(
        self, make_agent, channel
    ):
        async with make_agent() as agent:
            await agent.add_channel(channel)
            assert agent.channels["matrix"] is channel
            assert agent.state.claimed_channels == {"matrix": "account"}
            channel.start.assert_awaited_once_with(agent)

    async def test_removal_clears_claim_and_stops_channel(
        self, make_agent, channel
    ):
        async with make_agent() as agent:
            await agent.add_channel(channel)
            await agent.remove_channel("matrix")
            assert "matrix" not in agent.channels
            assert agent.state.claimed_channels == {}
            channel.stop.assert_awaited_once()

    async def test_required_tools_are_checked_before_assignment(
        self, make_agent, channel
    ):
        channel.required_tools = frozenset(["unavailable"])
        async with make_agent() as agent:
            with pytest.raises(clawp.agent.MissingToolError):
                await agent.add_channel(channel)
            channel.start.assert_not_awaited()
