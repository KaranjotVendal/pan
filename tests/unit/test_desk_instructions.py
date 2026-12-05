from __future__ import annotations

import logging
import stat
from pathlib import Path

import pytest

from pan.data import desk_instructions
from pan.data.desk_instructions import (
    DESK_INSTRUCTIONS_MARKER,
    DESK_INSTRUCTIONS_PATH,
    FileDeskInstructions,
)

_PACKAGED_TEXT = f"{DESK_INSTRUCTIONS_MARKER} edit the template -->\n# The pan desk\n"


def _source(tmp_path: Path, text: str = _PACKAGED_TEXT) -> Path:
    source = tmp_path / "template" / "AGENTS.md"
    source.parent.mkdir()
    source.write_text(text)
    return source


def test_install_creates_a_private_folder_and_writes_the_instructions(tmp_path: Path) -> None:
    folder = tmp_path / "pan-data" / "desk"

    written = FileDeskInstructions(_source(tmp_path)).install(folder)

    assert written is True
    assert (folder / "AGENTS.md").read_text() == _PACKAGED_TEXT
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_install_replaces_an_older_copy_pan_wrote(tmp_path: Path) -> None:
    folder = tmp_path / "desk"
    folder.mkdir()
    (folder / "AGENTS.md").write_text(f"{DESK_INSTRUCTIONS_MARKER} an older copy -->\n# old\n")

    written = FileDeskInstructions(_source(tmp_path)).install(folder)

    assert written is True
    assert (folder / "AGENTS.md").read_text() == _PACKAGED_TEXT


@pytest.mark.parametrize(
    "existing_text", ["# This repo's own guide\n", ""], ids=["own-guide", "empty"]
)
def test_install_keeps_an_agents_file_pan_did_not_write(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, existing_text: str
) -> None:
    folder = tmp_path / "some-repo"
    folder.mkdir()
    (folder / "AGENTS.md").write_text(existing_text)
    desk_instructions.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING):
            written = FileDeskInstructions(_source(tmp_path)).install(folder)
    finally:
        desk_instructions.logger.removeHandler(caplog.handler)

    assert written is False
    assert (folder / "AGENTS.md").read_text() == existing_text
    assert caplog.messages == [
        "desk folder has an AGENTS.md pan did not write; leaving it as it is"
    ]


def test_install_leaves_an_existing_folders_mode_alone(tmp_path: Path) -> None:
    folder = tmp_path / "desk"
    folder.mkdir(mode=0o755)

    FileDeskInstructions(_source(tmp_path)).install(folder)

    assert stat.S_IMODE(folder.stat().st_mode) == 0o755


def test_install_with_an_unreadable_template_writes_nothing(tmp_path: Path) -> None:
    folder = tmp_path / "desk"

    written = FileDeskInstructions(tmp_path / "missing" / "AGENTS.md").install(folder)

    assert written is False
    assert not (folder / "AGENTS.md").exists()


def test_the_packaged_instructions_start_with_pans_marker() -> None:
    text = DESK_INSTRUCTIONS_PATH.read_text()

    assert text.startswith(DESK_INSTRUCTIONS_MARKER)
    assert "orchestrating skill" in text
