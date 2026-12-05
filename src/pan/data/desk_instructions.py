from __future__ import annotations

from pathlib import Path

from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# The pan desk's AGENTS.md, installed with the running pan code. `pan up` copies it into the
# desk's folder (config `orchestrator.cwd`) on every run, so an upgrade lands there.
DESK_INSTRUCTIONS_PATH = Path(__file__).resolve().parent.parent / "desk" / "AGENTS.md"
# Every copy pan writes starts with this; an AGENTS.md that does not is someone else's.
DESK_INSTRUCTIONS_MARKER = "<!-- written by pan up"
_FILE_NAME = "AGENTS.md"
_FOLDER_MODE = 0o700


class FileDeskInstructions:
    def __init__(self, source: Path = DESK_INSTRUCTIONS_PATH) -> None:
        self._source = source

    def install(self, folder: Path) -> bool:
        # Write the packaged instructions into `folder`, creating it private (0700) when
        # missing; an existing folder keeps its mode. An AGENTS.md there that pan did not
        # write (no marker on its first line) is kept, so a folder that is a repo never loses
        # its own guide. Never raises: an unreadable template or a failed write is logged and
        # gives False, and the desk still starts. True when the file was written.
        target = folder / _FILE_NAME
        try:
            text = self._source.read_text()
            if target.exists() and not target.read_text().startswith(DESK_INSTRUCTIONS_MARKER):
                logger.warning(
                    "desk folder has an AGENTS.md pan did not write; leaving it as it is"
                )
                return False
            folder.mkdir(mode=_FOLDER_MODE, parents=True, exist_ok=True)
            temp_path = target.with_name(f"{_FILE_NAME}.tmp")
            temp_path.write_text(text)
            temp_path.replace(target)
        except (OSError, UnicodeDecodeError) as error:
            logger.warning(f"could not write the desk instructions: {type(error).__name__}")
            return False
        logger.info("desk instructions written")
        return True
