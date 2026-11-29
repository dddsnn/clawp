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

from clawp import model as mdl
from clawp import provider as prov


class ScriptedProvider(prov.Provider):
    """Record finalized request contexts and stream one scripted reply each."""

    def __init__(self):
        self.replies = []
        self.requests = []
        self.offered_tools = []

    async def stream_agent_message(self, message_parts, messages, tools):
        self.requests.append([await message.model for message in messages])
        self.offered_tools.append(list(tools))
        reply = self.replies.pop(0)

        async def stream():
            for part in reply:
                await message_parts.append(part)
            await message_parts.finalize()

        return stream()


def equivalent_message(left: mdl.Message | None, right: mdl.Message | None):
    if left is None or right is None:
        return False
    # Persistence truncates timestamps to milliseconds; compare their
    # serialized representation rather than the higher-precision in-memory
    # instants.
    return left.model_dump(mode="json") == right.model_dump(mode="json")
