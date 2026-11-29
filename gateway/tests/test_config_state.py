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

import textwrap

import pydantic
import pytest
import ruamel.yaml
import whenever as we

from clawp import config as config_module
from clawp import model as mdl
from clawp import state
from clawp.model.config import FileSecretValue


@pytest.fixture
def example_config_path(tmp_path):
    # ruff: disable[E501]
    path = tmp_path / "config.yaml.example"
    path.write_text(
        textwrap.dedent(
            """
            config_version: 0
            gateway:
              files_base_dir: "/tmp/clawp"
              umask: 0o0007
              openrouter:
                api_key:
                  type: "environment"
                  variable_name: "CLAWP_OPENROUTER_API_KEY"
                model:
                  name: "stepfun/step-3.5-flash:free"
                  doom_loop_max_requests: 10
                  message_send_timeout: "PT30S"
                  request_timeout: "PT2M"
              api:
                host: "0.0.0.0"
                port: 8000
                log_level: "info"
              channels:
                github:
                  accounts:
                    - app_id: 1234
                      installation_id: 5678
                      private_key:
                        type: "file"
                        path: "path/to/key.pem"
                      organization: "my-org"
                      agent_email: "my-agent@some-domain.org"
                      poll_interval: "PT1M"
                matrix:
                  accounts:
                    - homeserver: "https://matrix.org"
                      username: "@your-user:matrix.org"
                      password:
                        type: "environment"
                        variable_name: "CLAWP_MATRIX_PASSWORD"
                      device_id: "clawp"
              tools:
                client_timeout: "PT2M"
                shell:
                  ssh:
                    host: "shell-sandbox"
                    port: 22
                    username: "root"
                    key_filename: "/app/clawp_files/shell_sandbox/id_shell_sandbox"
                  path: "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            """
        )
    )
    return path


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

    @pytest.mark.parametrize("extension", [".py", ".tar.gz"])
    def test_save_action_extension_can_be_a_dotted_suffix(self, extension):
        config = mdl.SaveActionConfig(save_actions={extension: ["format"]})
        assert config.save_actions[extension] == ["format"]

    @pytest.mark.parametrize("extension", ["py", ".", ".a b"])
    def test_save_action_extension_must_be_a_dotted_suffix(self, extension):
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
        self, example_config_path, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("CLAWP_OPENROUTER_API_KEY", "unused")
        monkeypatch.setenv("CLAWP_MATRIX_PASSWORD", "unused")
        key = tmp_path / "key.pem"
        key.write_text("unused")
        yaml = ruamel.yaml.YAML()
        data = yaml.load(example_config_path)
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
