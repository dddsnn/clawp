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

import pytest
import whenever as we

from clawp import message as msg
from clawp import model as mdl
from clawp import provider as prov
from clawp import util


@pytest.fixture
def metadata():
    return mdl.WebUiChatMessageMetadata(
        chat=mdl.WebUiChatDescriptor(chat_id=""),
        time=we.Instant.from_utc(2026, 1, 1),
    )


class TestMessageRoundTrip:
    @pytest.mark.parametrize("role", ["user", "system", "developer", "tool"])
    async def test_nonstreamed_message_roundtrip(self, metadata, role):
        if role == "user":
            model = mdl.UserMessage(metadata=metadata, content="hello")
        else:
            cls = {
                "system": mdl.SystemMessage,
                "developer": mdl.DeveloperMessage,
                "tool": mdl.ToolMessage,
            }[role]
            kwargs = {"tool_call_id": "call-1"} if role == "tool" else {}
            model = cls.model_validate(
                {
                    "metadata": mdl.InternalMessageMetadata(
                        time=metadata.time
                    ),
                    "content": "hello",
                    **kwargs,
                }
            )
        message = msg.Message.from_model(model)
        assert message.finalized()
        assert await message.model == model

    async def test_agent_content_reasoning_and_tools_roundtrip(self, metadata):
        model = mdl.AgentMessage(
            metadata=metadata,
            content="answer",
            reasoning="thinking",
            tool_calls=[
                mdl.ToolCall(
                    id="call-1",
                    function=mdl.ToolCallFunction(
                        name="lookup", arguments="{}"
                    ),
                )
            ],
            errors=[],
        )
        message = msg.AgentMessage.from_model(model)
        await message.wait_finalized()
        assert await message.model == model

    async def test_known_error_preserves_finish_reason(self, metadata):
        message = msg.AgentMessage(
            msg.ChatMessageMetadata.from_model(metadata),
            util.StreamableList(
                [
                    msg.AgentMessageErrorPart(
                        [prov.FinishReasonError("truncated", "length")]
                    )
                ]
            ),
        )
        await message.wait_finalized()
        restored = msg.AgentMessage.from_model(await message.model)
        await restored.wait_finalized()
        (error,) = await restored.errors
        assert isinstance(error, prov.FinishReasonError)
        assert error.finish_reason == "length"

    async def test_multiple_text_parts_are_concatenated_by_type(
        self, metadata
    ):
        message = msg.AgentMessage(
            msg.ChatMessageMetadata.from_model(metadata),
            util.StreamableList(
                [
                    msg.AgentMessageContentPart(["a", "b"]),
                    msg.AgentMessageReasoningPart(["why"]),
                    msg.AgentMessageContentPart(["c"]),
                ]
            ),
        )
        await message.wait_finalized()
        assert await message.content == "abc"
        assert await message.reasoning == "why"


class TestMessageOffsets:
    def test_session_order_precedes_message_sequence(self):
        assert mdl.MessageOffset(
            session_seq=0, message_seq=999
        ) < mdl.MessageOffset(session_seq=1, message_seq=0)

    def test_prehistoric_offset_precedes_first_message(self):
        assert mdl.MessageOffset.prehistoric() < mdl.MessageOffset(
            session_seq=0, message_seq=0
        )
