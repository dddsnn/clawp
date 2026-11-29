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

import pydantic
import pytest

from clawp import model as mdl
from clawp import state


class TestGatewayState:
    async def test_new_state_is_empty(self, tmp_path):
        async with state.GatewayStateManager(tmp_path) as manager:
            assert manager.state == mdl.GatewayState()

    async def test_mutations_are_persisted_on_exceptional_exit(self, tmp_path):
        with pytest.raises(ValueError):
            async with state.GatewayStateManager(tmp_path) as manager:
                manager.state.github_channels[123] = mdl.GithubChannelState()
                raise ValueError("body failed")
        async with state.GatewayStateManager(tmp_path) as manager:
            assert 123 in manager.state.github_channels

    async def test_invalid_json_is_not_silently_reset(self, tmp_path):
        (tmp_path / "gateway_state.json").write_text("invalid")
        with pytest.raises(pydantic.ValidationError):
            async with state.GatewayStateManager(tmp_path):
                pass

    async def test_directory_at_state_path_is_rejected(self, tmp_path):
        (tmp_path / "gateway_state.json").mkdir()
        with pytest.raises(ValueError, match="not a file"):
            async with state.GatewayStateManager(tmp_path):
                pass
