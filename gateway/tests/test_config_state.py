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
import whenever as we

from clawp import config as config_module
from clawp import model as mdl
from clawp import state
from clawp.model.config import FileSecretValue


class TestSecrets:
    def test_environment_secret_is_resolved(self, monkeypatch):
        monkeypatch.setenv("CLAWP_TEST_SECRET", "secret")
        assert (
            mdl.EnvironmentSecretValue(variable_name="CLAWP_TEST_SECRET").value
            == "secret"
        )

    def test_missing_environment_secret_fails_validation(self, monkeypatch):
        monkeypatch.delenv("CLAWP_TEST_SECRET", raising=False)
        with pytest.raises(pydantic.ValidationError, match="doesn't exist"):
            mdl.EnvironmentSecretValue(variable_name="CLAWP_TEST_SECRET")

    def test_file_secret_is_resolved(self, tmp_path):
        path = tmp_path / "secret"
        path.write_text("secret")
        assert FileSecretValue(path=path).value == "secret"

    def test_missing_file_secret_has_context(self, tmp_path):
        with pytest.raises(
            pydantic.ValidationError, match="error reading secret file"
        ):
            FileSecretValue(path=tmp_path / "missing")


class TestModelValidation:
    @pytest.mark.parametrize(
        "include,exclude", [("*", "*"), (["shell"], ["shell"])]
    )
    def test_contradictory_tool_specification_is_rejected(
        self, include, exclude
    ):
        with pytest.raises(
            pydantic.ValidationError, match="both include and exclude"
        ):
            mdl.ToolSpecification(include=include, exclude=exclude, options={})

    @pytest.mark.parametrize("extension", ["py", ".", ".tar.gz", ".a b"])
    def test_save_action_extension_must_be_single_dotted_suffix(
        self, extension
    ):
        with pytest.raises(pydantic.ValidationError):
            mdl.SaveActionConfig(save_actions={extension: ["format"]})

    @pytest.mark.parametrize("seconds", [4, 5])
    def test_request_timeout_must_exceed_send_timeout(self, seconds):
        with pytest.raises(pydantic.ValidationError, match="request timeout"):
            mdl.ModelConfig(
                name="test",
                doom_loop_max_requests=5,
                message_send_timeout=we.TimeDelta(seconds=5),
                request_timeout=we.TimeDelta(seconds=seconds),
            )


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


class TestConfigLoading:
    def test_yaml_config_is_validated_and_paths_are_derived(
        self, tmp_path, monkeypatch
    ):
        import pathlib

        import ruamel.yaml

        monkeypatch.setenv("CLAWP_OPENROUTER_API_KEY", "unused")
        monkeypatch.setenv("CLAWP_MATRIX_PASSWORD", "unused")
        key = tmp_path / "key.pem"
        key.write_text("unused")
        yaml = ruamel.yaml.YAML()
        example = pathlib.Path(__file__).parents[2] / "config.yaml.example"
        data = yaml.load(example)
        data["gateway"]["files_base_dir"] = str(tmp_path)
        data["gateway"]["channels"]["github"]["accounts"][0]["private_key"][
            "path"
        ] = str(key)
        path = tmp_path / "config.yaml"
        yaml.dump(data, path)
        config = config_module.load_config(path)
        assert config.gateway.agents_base_dir == tmp_path / "agents"
        assert (
            config.gateway.channels.matrix.store_dir == tmp_path / "matrix_nio"
        )

    def test_unsupported_config_version_is_rejected(self, tmp_path):
        path = tmp_path / "config.yaml"
        path.write_text("config_version: 999")
        with pytest.raises(pydantic.ValidationError):
            config_module.load_config(path)
