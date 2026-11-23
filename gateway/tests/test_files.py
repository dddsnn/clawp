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

import pathlib
from unittest.mock import Mock

import pytest

from clawp import file
from clawp import message as msg
from clawp import model as mdl
from clawp.agent import Agent


class TestTemplates:
    def test_substitutes_named_values(self):
        assert (
            file.Template("hello {name}").render(name="world") == "hello world"
        )

    def test_missing_substitution_raises(self):
        with pytest.raises(KeyError):
            file.Template("{name}").render()

    async def test_missing_template_raises(self):
        with pytest.raises(FileNotFoundError):
            await file.read_message_template("not-a-template")

    @pytest.mark.parametrize(
        "content, expected",
        [
            (None, "<file does not exist>"),
            ("", "<file is empty>"),
            ("hello", "hello"),
        ],
    )
    async def test_file_rendering_handles_missing_empty_and_nonempty(
        self, tmp_path, content, expected
    ):
        if content is not None:
            (tmp_path / "file.txt").write_text(content)
        rendered = await file.render_file_content(
            tmp_path, pathlib.Path("file.txt")
        )
        assert expected in rendered

    async def test_tutorial_list_is_sorted_and_renderable(self):
        topics = await file.list_tutorial_topics()
        assert topics == sorted(topics)
        assert "sessions" in topics
        for topic in topics:
            assert await file.render_tutorial(topic)


class TestPersonalities:
    async def test_packaged_personalities_include_declared_file_contents(self):
        for name in await file.list_personalities():
            personality = await file.read_personality_with_file_contents(name)
            assert set(personality.personality_file_contents) == {
                p.path for p in personality.personality_files
            }
            assert (
                personality.get_personality()
                == await file.read_personality(name)
            )

    async def test_missing_personality_raises_contextual_error(self):
        with pytest.raises(
            file.PersonalityNotFoundError, match="missing-personality"
        ):
            await file.read_personality("missing-personality")

    async def test_resource_read_rejects_absolute_path(self):
        with pytest.raises(ValueError, match="relative"):
            await file.read_file(
                "message_templates", pathlib.Path("/tmp/file")
            )


class TestInfoManager:
    async def test_required_messages_are_sorted_before_file_content(
        self, tmp_path
    ):
        specs = frozenset(
            [
                mdl.InfoMessageSpecFileContent(
                    file_path=pathlib.Path("notes.txt")
                ),
                mdl.InfoMessageSpecTutorial(topic="sessions"),
                mdl.InfoMessageSpecInit(),
            ]
        )
        manager = file.InfoManager(
            Mock(
                spec_set=Agent,
                info_message_specs=specs,
                workspace_dir=tmp_path,
            )
        )
        messages = await manager.missing_messages(mdl.SessionState())
        assert [m.spec for m in messages] == [
            mdl.InfoMessageSpecInit(),
            mdl.InfoMessageSpecTutorial(topic="sessions"),
            mdl.InfoMessageSpecFileContent(
                file_path=pathlib.Path("notes.txt")
            ),
        ]
        assert messages[0].message_type is msg.DeveloperMessage
        assert messages[-1].message_type is msg.SystemMessage

    async def test_shown_specs_are_not_returned_again(self, tmp_path):
        spec = mdl.InfoMessageSpecTutorial(topic="sessions")
        manager = file.InfoManager(
            Mock(
                spec_set=Agent,
                info_message_specs=frozenset([spec]),
                workspace_dir=tmp_path,
            )
        )
        state = mdl.SessionState()
        state.info_messages_shown.add(spec)
        assert await manager.missing_messages(state) == []

    async def test_file_content_is_read_fresh(self, tmp_path):
        spec = mdl.InfoMessageSpecFileContent(
            file_path=pathlib.Path("notes.txt")
        )
        manager = file.InfoManager(
            Mock(
                spec_set=Agent,
                info_message_specs=frozenset([spec]),
                workspace_dir=tmp_path,
            )
        )
        path = tmp_path / "notes.txt"
        path.write_text("first")
        (first,) = await manager.missing_messages(mdl.SessionState())
        path.write_text("second")
        (second,) = await manager.missing_messages(mdl.SessionState())
        assert "first" in first.content
        assert "second" in second.content
