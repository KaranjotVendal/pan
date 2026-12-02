from __future__ import annotations

import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pan.core.models import Conversation
from pan.data.attachments import FileAttachmentStore, attachments_path

_NOW = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
_REQUEST = Conversation.telegram("100", 1234)


def _store(tmp_path: Path) -> FileAttachmentStore:
    return FileAttachmentStore(attachments_path(tmp_path / "threads.json"))


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_attachments_sit_next_to_the_thread_map(tmp_path: Path) -> None:
    assert attachments_path(tmp_path / "threads.json") == tmp_path / "attachments"


def test_a_new_file_is_private_in_its_requests_private_folder(tmp_path: Path) -> None:
    path = _store(tmp_path).new_file(_REQUEST, "report.pdf")

    assert path == tmp_path / "attachments" / "telegram-tg_1234-100" / "report.pdf"
    assert path.exists()
    assert path.read_bytes() == b""
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700
    assert _mode(path.parent.parent) == 0o700


@pytest.mark.parametrize(
    "file_name, expected_name",
    [
        ("../../etc/passwd", "passwd"),
        ("a/b\\c.txt", "c.txt"),
        ("..", "file"),
        ("", "file"),
        (".hidden", "hidden"),
        ("na\x00me<>|.pdf", "na_me___.pdf"),
        ("my report (1).pdf", "my report _1_.pdf"),
        ("x" * 300 + ".pdf", "x" * 96 + ".pdf"),
        ("x" * 300 + ".tar.gz", "x" * 97 + ".gz"),
        ("y" * 300, "y" * 100),
        ("a." + "b" * 200, "a." + "b" * 98),
    ],
    ids=[
        "parent-traversal",
        "separators",
        "dot-dot",
        "empty",
        "hidden",
        "control-and-shell-characters",
        "spaces-and-brackets",
        "too-long-keeps-its-extension",
        "too-long-keeps-the-last-suffix",
        "too-long-without-extension",
        "too-long-extension-is-cut",
    ],
)
def test_a_file_name_is_made_safe(tmp_path: Path, file_name: str, expected_name: str) -> None:
    store = _store(tmp_path)

    path = store.new_file(_REQUEST, file_name)

    assert path.name == expected_name
    assert path.parent == tmp_path / "attachments" / "telegram-tg_1234-100"


def test_an_unsafe_conversation_never_leaves_the_base(tmp_path: Path) -> None:
    unsafe = Conversation.telegram("../../outside", 1234)

    path = _store(tmp_path).new_file(unsafe, "a.txt")

    assert path.parent.parent == tmp_path / "attachments"
    assert ".." not in path.parent.name


def test_the_same_name_twice_gets_a_second_file(tmp_path: Path) -> None:
    store = _store(tmp_path)

    first = store.new_file(_REQUEST, "photo.jpg")
    second = store.new_file(_REQUEST, "photo.jpg")

    assert (first.name, second.name) == ("photo.jpg", "2-photo.jpg")


def test_remove_deletes_the_requests_folder_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.new_file(_REQUEST, "a.txt")
    kept = store.new_file(Conversation.telegram("200", 1234), "b.txt")

    assert store.remove(_REQUEST) is True
    assert store.remove(_REQUEST) is False
    assert not (tmp_path / "attachments" / "telegram-tg_1234-100").exists()
    assert kept.exists()


def test_remove_never_follows_a_link_out_of_the_base(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    base = tmp_path / "attachments"
    base.mkdir()
    (base / "telegram-tg_1234-100").symlink_to(outside)

    _store(tmp_path).remove(_REQUEST)

    assert (outside / "keep.txt").read_text() == "keep"


def test_discard_removes_one_file_inside_the_base_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    path = store.new_file(_REQUEST, "a.txt")
    outside = tmp_path / "outside.txt"
    outside.write_text("keep")

    store.discard(path)
    store.discard(outside)

    assert not path.exists()
    assert outside.read_text() == "keep"


def _age(path: Path, days: int) -> None:
    moment = (_NOW - timedelta(days=days)).timestamp()
    os.utime(path, (moment, moment), follow_symlinks=False)


def test_prune_removes_folders_older_than_30_days_and_stays_inside_the_base(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    old = store.new_file(Conversation.telegram("100", 1234), "a.txt").parent
    recent = store.new_file(Conversation.telegram("200", 1234), "b.txt").parent
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = tmp_path / "attachments" / "telegram-link"
    link.symlink_to(outside)
    stray_file = tmp_path / "attachments" / "stray.txt"
    stray_file.write_text("x")
    _age(old, 31)
    _age(recent, 2)
    _age(link, 40)
    _age(outside, 40)
    _age(tmp_path / "attachments" / "stray.txt", 40)

    removed = store.prune(_NOW)

    assert removed == 1
    assert not old.exists()
    assert recent.exists()
    assert (outside / "keep.txt").read_text() == "keep"
    assert stray_file.exists()


def test_prune_with_no_base_removes_nothing(tmp_path: Path) -> None:
    assert _store(tmp_path).prune(_NOW) == 0


def test_prune_keeps_old_folders_of_requests_still_tied_to_a_session(tmp_path: Path) -> None:
    store = _store(tmp_path)
    live_request = Conversation.telegram("100", 1234)
    live = store.new_file(live_request, "a.txt").parent
    ended = store.new_file(Conversation.telegram("200", 1234), "b.txt").parent
    _age(live, 60)
    _age(ended, 60)

    removed = store.prune(_NOW, keep=[live_request])

    assert removed == 1
    assert live.exists()
    assert not ended.exists()
