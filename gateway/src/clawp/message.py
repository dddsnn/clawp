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

import abc
import asyncio
import collections.abc as cl_abc
import dataclasses as dc
import logging
import random
import string
import typing as t

import whenever as we

from . import model as mdl
from . import provider as prov
from . import util


class InternalMessageMetadata:
    """Message metadata for internal messages."""

    def __init__(self, time: we.Instant | util.Value[we.Instant]) -> None:
        """
        :param time: The time the message was fully received.
        """
        if not isinstance(time, util.Value):
            time = util.ImmediateValue(time)
        self.time = time

    @staticmethod
    def from_model(
        model: mdl.InternalMessageMetadata,
    ) -> InternalMessageMetadata:
        return InternalMessageMetadata(model.time)

    @property
    async def model(self) -> mdl.InternalMessageMetadata:
        return mdl.InternalMessageMetadata(time=await self.time.value)


class ChatMessageMetadata(InternalMessageMetadata):
    """Message metadata for chat messages."""

    def __init__(
        self,
        time: we.Instant | util.Value[we.Instant],
        chat: mdl.ChatDescriptor,
        model_class: type[mdl.ChatMessageMetadata],
        extra_model_kwargs: dict[str, t.Any],
    ) -> None:
        """
        :param time: The time the message was fully received.
        :param chat: The chat the message is a part of.
        :param model_class: The class of the model representing this metadata.
        """
        super().__init__(time)
        self.chat = chat
        self._model_class = model_class
        self._extra_model_kwargs = extra_model_kwargs

    @staticmethod
    def from_model(model: mdl.ChatMessageMetadata) -> ChatMessageMetadata:
        """Create from an existing model."""
        return ChatMessageMetadata._from_time_and_start_metadata(
            util.ImmediateValue(model.time), model, type(model)
        )

    @staticmethod
    def from_start_metadata(
        model: mdl.StartMessageMetadata,
        full_model_class: type[mdl.ChatMessageMetadata],
    ) -> ChatMessageMetadata:
        """
        Create from only the metadata known at the start of a message.

        This is needed for streaming messages.

        :param model: The start message metadata.
        :param full_model_class: The class of the model that also includes the
            end metadata.
        """
        return ChatMessageMetadata._from_time_and_start_metadata(
            util.FutureValue(), model, full_model_class
        )

    @staticmethod
    def _from_time_and_start_metadata(
        time: util.Value[we.Instant],
        model: mdl.StartMessageMetadata,
        model_class: type[mdl.ChatMessageMetadata],
    ) -> ChatMessageMetadata:
        chat = model.chat
        model_kwargs = model.model_dump()
        model_kwargs.pop("time", None)
        del model_kwargs["chat"]
        return ChatMessageMetadata(time, chat, model_class, model_kwargs)

    @property
    async def model(self) -> mdl.ChatMessageMetadata:
        """Create a full metadata model."""
        return self._model_class(
            time=await self.time.value,
            chat=self.chat,  # pyright: ignore[reportArgumentType]
            **self._extra_model_kwargs,
        )

    @property
    def start_model(self) -> mdl.StartMessageMetadata:
        """
        Create a start metadata model.

        The start model only contains data that is available immediately and
        doesn't need to be awaited.
        """
        return self._model_class.start_metadata_class(
            chat=self.chat,  # pyright: ignore[reportArgumentType]
            **self._extra_model_kwargs,
        )


MessageMetadata = InternalMessageMetadata | ChatMessageMetadata


class Message[MetadataType: MessageMetadata](abc.ABC):
    def __init__(self, metadata: MetadataType) -> None:
        self._metadata = metadata

    @property
    def metadata(self) -> MetadataType:
        return self._metadata

    @property
    @abc.abstractmethod
    def role(self) -> mdl.MessageRole:
        raise NotImplementedError

    @property
    @abc.abstractmethod
    async def content(self) -> str:
        """The full content of the message."""
        raise NotImplementedError

    @property
    @abc.abstractmethod
    async def model(self) -> mdl.Message:
        """Model representation of this message."""
        raise NotImplementedError

    @classmethod
    def from_model(
        cls, message_model: mdl.Message
    ) -> Message[MessageMetadata]:
        if isinstance(message_model, mdl.AgentMessage):
            return AgentMessage.from_model(message_model)
        elif isinstance(message_model, mdl.DeveloperMessage):
            return DeveloperMessage.from_model(message_model)
        elif isinstance(message_model, mdl.SystemMessage):
            return SystemMessage.from_model(message_model)
        elif isinstance(message_model, mdl.ToolMessage):
            return ToolMessage.from_model(message_model)
        else:
            assert isinstance(message_model, mdl.UserMessage)
            return UserMessage.from_model(message_model)

    async def wait_finalized(self) -> None:
        """Wait until the message is fully available."""
        return

    def finalized(self) -> bool:
        """Check whether the message is already finalized."""
        return True


class BaseInternalMessage[RoleType: mdl.InternalMessageRole](
    Message[InternalMessageMetadata], metaclass=abc.ABCMeta
):
    """
    A Message that only exists internally.

    This is the base class for system messages etc. that are injected directly
    into an agent's session.
    """

    def __init__(
        self,
        metadata: InternalMessageMetadata,
        role: RoleType,
        content: str,
    ) -> None:
        super().__init__(metadata)
        self._role: RoleType = role
        self._content = content

    @property
    def metadata(self) -> InternalMessageMetadata:
        return super().metadata

    @property
    def role(self) -> RoleType:
        return self._role

    @property
    async def content(self) -> str:
        return self._content

    @property
    @abc.abstractmethod
    async def model(self) -> mdl.InternalMessage[RoleType]:
        raise NotImplementedError


class ChatMessage(Message[ChatMessageMetadata], metaclass=abc.ABCMeta):
    """
    A Message that arrived via a chat.

    This is the base class for user and agent messages which are sent in chats.
    """

    def __init__(self, metadata: ChatMessageMetadata) -> None:
        super().__init__(metadata)

    @property
    def metadata(self) -> ChatMessageMetadata:
        return super().metadata

    @property
    @abc.abstractmethod
    def role(self) -> mdl.ChatMessageRole:
        raise NotImplementedError

    @property
    @abc.abstractmethod
    async def model(self) -> mdl.ChatMessage:
        """Model representation of this message."""
        raise NotImplementedError


class SystemMessage(BaseInternalMessage[t.Literal["system"]]):
    def __init__(
        self, metadata: InternalMessageMetadata, content: str
    ) -> None:
        super().__init__(metadata, "system", content)

    @property
    async def model(self) -> mdl.SystemMessage:
        return mdl.SystemMessage(
            metadata=await self.metadata.model, content=await self.content
        )

    @classmethod
    def from_model(cls, model: mdl.SystemMessage) -> t.Self:
        return cls(
            InternalMessageMetadata.from_model(model.metadata), model.content
        )


class DeveloperMessage(BaseInternalMessage[t.Literal["developer"]]):
    def __init__(
        self, metadata: InternalMessageMetadata, content: str
    ) -> None:
        super().__init__(metadata, "developer", content)

    @property
    async def model(self) -> mdl.DeveloperMessage:
        return mdl.DeveloperMessage(
            metadata=await self.metadata.model, content=await self.content
        )

    @classmethod
    def from_model(cls, model: mdl.DeveloperMessage) -> t.Self:
        return cls(
            InternalMessageMetadata.from_model(model.metadata), model.content
        )


class UserMessage(ChatMessage):
    """Message sent by the user."""

    def __init__(self, metadata: ChatMessageMetadata, content: str) -> None:
        super().__init__(metadata)
        self._content = content

    @property
    def role(self) -> t.Literal["user"]:
        return "user"

    @property
    async def content(self) -> str:
        return self._content

    @property
    async def model(self) -> mdl.UserMessage:
        return mdl.UserMessage(
            metadata=await self.metadata.model, content=self._content
        )

    @classmethod
    def from_model(cls, model: mdl.UserMessage) -> t.Self:
        return cls(
            ChatMessageMetadata.from_model(model.metadata), model.content
        )


class ToolMessage(BaseInternalMessage[t.Literal["tool"]]):
    """Message sent by the system in response to a tool call."""

    def __init__(
        self,
        metadata: InternalMessageMetadata,
        content: str,
        tool_call_id: str,
    ) -> None:
        super().__init__(metadata, "tool", content)
        self._tool_call_id = tool_call_id

    @property
    def tool_call_id(self) -> str:
        return self._tool_call_id

    @property
    async def model(self) -> mdl.ToolMessage:
        return mdl.ToolMessage(
            metadata=await self.metadata.model,
            content=await self.content,
            tool_call_id=self.tool_call_id,
        )

    @classmethod
    def from_model(cls, model: mdl.ToolMessage) -> t.Self:
        return cls(
            InternalMessageMetadata.from_model(model.metadata),
            model.content,
            model.tool_call_id,
        )


InternalMessage = SystemMessage | DeveloperMessage | ToolMessage


@dc.dataclass
class ToolCallFunction:
    """A named function used in the agent's tool call."""

    name: str = ""
    arguments: str = ""


@dc.dataclass
class ToolCall:
    """A tool call requested by the agent."""

    @staticmethod
    def _generate_random_call_id():
        random_string = "".join(
            random.choices(string.ascii_letters + string.digits, k=24)
        )
        return "call_" + random_string

    id: str = dc.field(default_factory=_generate_random_call_id)
    function: ToolCallFunction = dc.field(default_factory=ToolCallFunction)

    @property
    def model(self) -> mdl.ToolCall:
        return mdl.ToolCall(
            id=self.id,
            function=mdl.ToolCallFunction(
                name=self.function.name, arguments=self.function.arguments
            ),
        )


class BaseAgentMessagePart[PartType, FragmentType]:
    """
    One part of an AgentMessage.

    AgentMessageParts consist of fragments that can be streamed. The type of
    these fragments depends on the type of part.

    A part can be initialized with fragments, but then it is immediately
    finalized and nothing more can be appended.
    """

    def __init__(
        self,
        part_type: PartType,
        fragments: list[FragmentType] | None = None,
    ):
        self._type = part_type
        self._fragments = util.StreamableList(fragments)

    @property
    def type(self) -> PartType:
        return self._type

    async def append(self, fragment: FragmentType) -> None:
        await self._fragments.append(fragment)

    async def stream_fragments(
        self,
    ) -> cl_abc.AsyncGenerator[FragmentType]:
        async for fragment in self._fragments.stream():
            yield fragment

    async def finalize(self) -> None:
        await self._fragments.finalize()


class AgentMessageTextPart(
    BaseAgentMessagePart[t.Literal["content", "reasoning"], str]
):
    def __init__(
        self,
        part_type: t.Literal["content", "reasoning"],
        fragments: list[str] | None = None,
    ):
        super().__init__(part_type, fragments)

    async def append(self, text: str) -> None:
        await super().append(text)

    async def stream_fragments(self) -> cl_abc.AsyncGenerator[str]:
        async for fragment in self._fragments.stream():
            yield fragment

    async def finalize(self) -> None:
        await self._fragments.finalize(compact=lambda list_: ["".join(list_)])


class AgentMessageReasoningPart(AgentMessageTextPart):
    def __init__(self, fragments: list[str] | None = None):
        super().__init__("reasoning", fragments)


class AgentMessageContentPart(AgentMessageTextPart):
    def __init__(self, fragments: list[str] | None = None):
        super().__init__("content", fragments)


class AgentMessageToolPart(BaseAgentMessagePart[t.Literal["tool"], ToolCall]):
    def __init__(self, fragments: list[ToolCall] | None = None):
        super().__init__("tool", fragments)

    async def append(self, tool_call: ToolCall) -> None:
        await super().append(tool_call)

    async def stream_fragments(self) -> cl_abc.AsyncGenerator[ToolCall]:
        async for fragment in super().stream_fragments():
            yield fragment


class AgentMessageErrorPart(
    BaseAgentMessagePart[t.Literal["error"], Exception]
):
    def __init__(self, fragments: list[Exception] | None = None):
        super().__init__("error", fragments)

    async def append(self, error: Exception) -> None:
        await super().append(error)

    async def stream_fragments(self) -> cl_abc.AsyncGenerator[Exception]:
        async for fragment in super().stream_fragments():
            yield fragment


AgentMessagePart = (
    AgentMessageReasoningPart
    | AgentMessageContentPart
    | AgentMessageToolPart
    | AgentMessageErrorPart
)


class AgentMessage(ChatMessage):
    """
    A message returned by the agent.

    AgentMessages are more complex than those by the system or the user. In
    addition to content, they also contain reasoning and tool calls (with which
    the agent requests that we execute something for them). These different
    types of content are represented as AgentMessageParts.

    Additionally, AgentMessages are streamed so we can work with them before
    the full output has arrived from the provider. First, parts are streamed as
    they arrive. Then, the fragments of the parts themselves can be streamed.

    Some of the message's metadata isn't immediately available, since part or
    all of it needs to be parsed first. For this reason, the constructor starts
    tasks to set this data once it is available. The properties on the metadata
    will block until then. The tasks are awaited as part of wait_finalized().
    """

    _logger = logging.getLogger("AgentMessage")

    def __init__(
        self,
        metadata: ChatMessageMetadata,
        parts: util.StreamableList[AgentMessagePart],
    ) -> None:
        super().__init__(metadata)
        self._parts = parts
        self._deferred_set_tasks = {
            asyncio.create_task(self._deferred_set(self._set_time()))
        }

    async def _deferred_set(self, setter):
        try:
            await setter
        except Exception:
            self._logger.exception(f"Error running {setter}.")
        assert self._deferred_set_tasks is not None
        self._deferred_set_tasks.discard(asyncio.current_task())
        if not self._deferred_set_tasks:
            self._deferred_set_tasks = None

    async def _set_time(self):
        if isinstance(self.metadata.time, util.ImmediateValue):
            # The time is already available (probably loaded from storage), no
            # need to do anything.
            return
        assert isinstance(self.metadata.time, util.FutureValue)
        await self._parts.wait_finalized()
        self.metadata.time.value = we.Instant.now()

    async def wait_finalized(self) -> None:
        """Wait until the message has finished streaming."""
        await self._parts.wait_finalized()
        for task in list(self._deferred_set_tasks or []):
            await task

    def finalized(self) -> bool:
        """Check whether the message is already finalized."""
        return self._parts.finalized() and not self._deferred_set_tasks

    @property
    def role(self) -> t.Literal["agent"]:
        return "agent"

    @property
    async def content(self) -> str:
        """The final content of the message (the one that "counts")."""
        return await self._concat_part_text(AgentMessageContentPart)

    @property
    async def reasoning(self) -> str:
        """The reasoning of the agent in producing the content."""
        return await self._concat_part_text(AgentMessageReasoningPart)

    async def _concat_part_text(self, part_type: type[AgentMessageTextPart]):
        result = ""
        async for text in self._collect_fragments(part_type, str):
            result += text
        return result

    async def _collect_fragments[FragmentType](
        self,
        part_type: type[BaseAgentMessagePart[t.Any, FragmentType]],
        ft: type[FragmentType],
    ) -> cl_abc.AsyncGenerator[FragmentType]:
        await self._parts.wait_finalized()
        for part in self._parts:
            if not isinstance(part, part_type):
                continue
            async for fragment in part.stream_fragments():
                assert isinstance(fragment, ft)
                yield fragment

    @property
    async def tool_calls(self) -> list[ToolCall]:
        """
        Tool calls made in this message.

        These are not streamed and will only be available once the entire
        message has arrived.
        """
        tool_calls = []
        async for tool_call in self._collect_fragments(
            AgentMessageToolPart, ToolCall
        ):
            tool_calls.append(tool_call)
        return tool_calls

    @property
    async def errors(self) -> list[Exception]:
        """
        Errors in this message.

        These are not streamed and will only be available once the entire
        message has arrived.
        """
        exceptions = []
        async for exception in self._collect_fragments(
            AgentMessageErrorPart, Exception
        ):
            exceptions.append(exception)
        return exceptions

    async def stream_parts(
        self,
    ) -> cl_abc.AsyncGenerator[AgentMessagePart]:
        """Asynchronously iterate over parts as they arrive."""
        async for part in self._parts.stream():
            yield part

    @property
    async def model(self) -> mdl.AgentMessage:
        tool_calls = [tool_call.model for tool_call in await self.tool_calls]
        error_models = [self.error_model(error) for error in await self.errors]
        return mdl.AgentMessage(
            metadata=await self.metadata.model,
            content=await self.content,
            reasoning=await self.reasoning,
            tool_calls=tool_calls,
            errors=error_models,
        )

    @staticmethod
    def error_model(error: Exception) -> mdl.AgentMessageError:
        """Encode an exception into an error model."""
        kwargs = {}
        if isinstance(error, prov.FinishReasonError):
            kwargs["finish_reason"] = error.finish_reason
        if isinstance(error, prov.OpenrouterChunkError):
            kwargs["error_code"] = error.error_code
        return mdl.AgentMessageError(
            type=type(error).__name__, message=str(error), kwargs=kwargs
        )

    @classmethod
    def from_model(cls, model: mdl.AgentMessage) -> t.Self:
        parts: list[AgentMessagePart] = [
            AgentMessageContentPart([model.content])
        ]
        if model.reasoning:
            parts.append(AgentMessageReasoningPart([model.reasoning]))
        tool_calls = []
        for tool_call in model.tool_calls:
            function = ToolCallFunction(
                tool_call.function.name, tool_call.function.arguments
            )
            tool_calls.append(ToolCall(tool_call.id, function))
        if tool_calls:
            parts.append(AgentMessageToolPart(tool_calls))
        for error in cls._parse_error_models(model.errors):
            parts.append(AgentMessageErrorPart([error]))
        return cls(
            ChatMessageMetadata.from_model(model.metadata),
            util.StreamableList(parts),
        )

    @classmethod
    def _parse_error_models(
        cls, error_models: list[mdl.AgentMessageError]
    ) -> list[Exception]:
        errors = []
        for error_model in error_models:
            try:
                if error_model.type == prov.FinishReasonError.__name__:
                    error = prov.FinishReasonError(
                        error_model.message,
                        error_model.kwargs["finish_reason"],
                    )
                elif error_model.type == prov.OpenrouterChunkError.__name__:
                    error = prov.OpenrouterChunkError(
                        error_model.message, error_model.kwargs["error_code"]
                    )
                else:
                    error = Exception(error_model.message)
            except Exception:
                cls._logger.exception(
                    f"Error parsing error model {error_model}."
                )
                error = Exception(error_model.message)
            errors.append(error)
        return errors
