from __future__ import annotations

import os
import re
import shutil
from collections.abc import Collection
from datetime import datetime
from pathlib import Path

from pan.core.models import Conversation
from pan.utils.config import (
    ATTACHMENT_FILE_MODE,
    ATTACHMENT_FILE_NAME_MAX_LENGTH,
    ATTACHMENT_FOLDER_MODE,
    ATTACHMENT_RETENTION,
)
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# Anything but letters, digits, `_`, `-`, `.` and spaces in a file name, and anything but
# letters, digits, `_` and `-` in a folder name, becomes `_`.
_UNSAFE_FILE_CHARACTERS = re.compile(r"[^\w .-]")
_UNSAFE_FOLDER_CHARACTERS = re.compile(r"[^\w-]")
_FALLBACK_FILE_NAME = "file"


def attachments_path(threads_path: Path) -> Path:
    # Kept next to the thread map (~/.pan/attachments).
    return threads_path.with_name("attachments")


def safe_file_name(file_name: str) -> str:
    # The last part of the name only (no folders, no `..`), unsafe characters replaced, no
    # leading dots, at most ATTACHMENT_FILE_NAME_MAX_LENGTH characters (its extension kept).
    last_part = re.split(r"[/\\]", file_name)[-1]
    cleaned = _UNSAFE_FILE_CHARACTERS.sub("_", last_part).strip().lstrip(".").strip()
    if len(cleaned) > ATTACHMENT_FILE_NAME_MAX_LENGTH:
        cleaned = _shortened(cleaned)
    return cleaned or _FALLBACK_FILE_NAME


def _shortened(name: str) -> str:
    # Cut to the maximum length, keeping the last suffix (`.pdf`) so the file still opens as
    # what it is; a suffix too long to keep is cut with the rest.
    suffix = Path(name).suffix
    if suffix and len(suffix) < ATTACHMENT_FILE_NAME_MAX_LENGTH // 2:
        stem = name[: -len(suffix)]
        return f"{stem[: ATTACHMENT_FILE_NAME_MAX_LENGTH - len(suffix)]}{suffix}"
    return name[:ATTACHMENT_FILE_NAME_MAX_LENGTH].strip()


def _folder_name(conversation: Conversation) -> str:
    raw_name = f"{conversation.source.value}-{conversation.place or ''}-{conversation.id}"
    return _UNSAFE_FOLDER_CHARACTERS.sub("_", raw_name)


class FileAttachmentStore:
    # The AttachmentStore seam over a folder (~/.pan/attachments): one folder per conversation
    # (mode 0700), each file in it mode 0600 with a safe name. Nothing outside the base folder
    # is ever written or deleted, and a link inside it is never followed.
    def __init__(self, base: Path) -> None:
        self._base = base

    def new_file(self, conversation: Conversation, file_name: str) -> Path:
        # An empty file reserved for a download (created here, so it is 0600 from the start
        # and no other file of that name is overwritten). Raises OSError.
        self._base.mkdir(mode=ATTACHMENT_FOLDER_MODE, parents=True, exist_ok=True)
        self._base.chmod(ATTACHMENT_FOLDER_MODE)
        folder = self._base / _folder_name(conversation)
        if folder.is_symlink():
            raise OSError("attachment folder is a link")
        folder.mkdir(mode=ATTACHMENT_FOLDER_MODE, exist_ok=True)
        folder.chmod(ATTACHMENT_FOLDER_MODE)
        name = safe_file_name(file_name)
        number = 1
        while True:
            candidate = folder / (name if number == 1 else f"{number}-{name}")
            try:
                descriptor = os.open(
                    candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, ATTACHMENT_FILE_MODE
                )
            except FileExistsError:
                number += 1
                continue
            os.close(descriptor)
            return candidate

    def discard(self, path: Path) -> None:
        # One file new_file gave out (a download that failed); anything else is left alone.
        if not self._inside_base(path.parent) or path.is_symlink():
            return
        path.unlink(missing_ok=True)

    def remove(self, conversation: Conversation) -> bool:
        # The conversation's folder and everything in it; True when there was one.
        folder = self._base / _folder_name(conversation)
        removed = self._remove_folder(folder)
        if removed:
            logger.info(f"attachments removed conversation={conversation.key}")
        return removed

    def prune(self, now: datetime, keep: Collection[Conversation] = ()) -> int:
        # Every folder last changed more than ATTACHMENT_RETENTION ago, except those of the
        # `keep` conversations (still tied to a live session); the number removed.
        if not self._base.is_dir() or self._base.is_symlink():
            return 0
        oldest_kept = (now - ATTACHMENT_RETENTION).timestamp()
        kept_names = {_folder_name(conversation) for conversation in keep}
        removed = 0
        for folder in self._base.iterdir():
            if folder.is_symlink() or not folder.is_dir() or folder.name in kept_names:
                continue
            if folder.stat().st_mtime < oldest_kept and self._remove_folder(folder):
                removed += 1
        logger.info(f"attachments pruned count={removed}")
        return removed

    def _inside_base(self, folder: Path) -> bool:
        # A folder directly in the base folder, after resolving links.
        try:
            return folder.resolve().parent == self._base.resolve()
        except OSError:
            return False

    def _remove_folder(self, folder: Path) -> bool:
        if folder.is_symlink():
            # A link is removed itself, never what it points to.
            if folder.parent == self._base:
                folder.unlink()
                return True
            return False
        if not folder.is_dir() or not self._inside_base(folder):
            return False
        shutil.rmtree(folder)
        return True
