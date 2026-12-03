from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pan.core.models import Conversation, ReplyIndexEntry, ThreadSource
from pan.data.reply_index import FileReplyIndex, reply_index_path

_NOW = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
_CHAT = Conversation.telegram("100", 4242)
_PLACE = "tg:4242"


def _index(tmp_path: Path) -> FileReplyIndex:
    return FileReplyIndex(reply_index_path(tmp_path / "threads.json"))


def test_reply_index_sits_next_to_the_thread_map(tmp_path: Path) -> None:
    assert reply_index_path(tmp_path / "threads.json") == tmp_path / "reply_index.jsonl"


def test_reply_index_finds_each_recorded_message_and_its_root(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(_CHAT, "100", sent_by_pan=False, now=_NOW)
    index.record(_CHAT, "101", sent_by_pan=True, now=_NOW)

    assert index.lookup(ThreadSource.TELEGRAM, _PLACE, "101") == ReplyIndexEntry(
        source=ThreadSource.TELEGRAM,
        place=_PLACE,
        message_id="101",
        root_id="100",
        sent_by_pan=True,
        recorded_at=_NOW,
    )
    person_message = index.lookup(ThreadSource.TELEGRAM, _PLACE, "100")
    assert person_message is not None
    assert not person_message.sent_by_pan


@pytest.mark.parametrize(
    "source, place, message_id",
    [
        (ThreadSource.TELEGRAM, _PLACE, "999"),
        (ThreadSource.TELEGRAM, "tg:7", "101"),
        (ThreadSource.SLACK, _PLACE, "101"),
    ],
    ids=["unknown-message", "other-chat", "other-source"],
)
def test_reply_index_matches_the_source_place_and_message(
    tmp_path: Path, source: ThreadSource, place: str, message_id: str
) -> None:
    index = _index(tmp_path)
    index.record(_CHAT, "101", sent_by_pan=True, now=_NOW)

    assert index.lookup(source, place, message_id) is None


def test_reply_index_drops_entries_past_retention(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(_CHAT, "old", sent_by_pan=True, now=_NOW - timedelta(days=31))
    index.record(_CHAT, "recent", sent_by_pan=True, now=_NOW - timedelta(days=29))
    index.record(_CHAT, "new", sent_by_pan=True, now=_NOW)

    assert index.lookup(ThreadSource.TELEGRAM, _PLACE, "old") is None
    assert index.lookup(ThreadSource.TELEGRAM, _PLACE, "recent") is not None
    assert index.lookup(ThreadSource.TELEGRAM, _PLACE, "new") is not None


def test_reply_index_keeps_only_the_newest_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pan.data.reply_index.REPLY_INDEX_MAX_ENTRIES", 2)
    index = _index(tmp_path)
    for message_id in ("1", "2", "3"):
        index.record(_CHAT, message_id, sent_by_pan=True, now=_NOW)

    assert [
        index.lookup(ThreadSource.TELEGRAM, _PLACE, message_id) is not None
        for message_id in ("1", "2", "3")
    ] == [False, True, True]


@pytest.mark.parametrize(
    "contents",
    [b"{not json\n", b"\xff\xfe", b'{"message_id": 5}\n'],
    ids=["not-json", "not-text", "malformed-line"],
)
def test_reply_index_reads_a_damaged_file_as_empty(tmp_path: Path, contents: bytes) -> None:
    index = _index(tmp_path)
    (tmp_path / "reply_index.jsonl").write_bytes(contents)

    assert index.lookup(ThreadSource.TELEGRAM, _PLACE, "101") is None
    index.record(_CHAT, "101", sent_by_pan=True, now=_NOW)
    assert index.lookup(ThreadSource.TELEGRAM, _PLACE, "101") is not None


def test_reply_index_records_under_a_lock_and_keeps_every_writer(tmp_path: Path) -> None:
    # Two processes (the gateway and a reporter) write at once; neither loses the other's entry.
    writers = [
        threading.Thread(
            target=lambda message_id=message_id: _index(tmp_path).record(
                _CHAT, message_id, sent_by_pan=True, now=_NOW
            )
        )
        for message_id in (str(number) for number in range(20))
    ]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()

    assert (tmp_path / "reply_index.jsonl.lock").exists()
    index = _index(tmp_path)
    assert all(
        index.lookup(ThreadSource.TELEGRAM, _PLACE, str(number)) is not None for number in range(20)
    )


def test_the_latest_request_is_the_newest_root_in_the_chat(tmp_path: Path) -> None:
    index = _index(tmp_path)
    older = Conversation.telegram("100", 4242)
    newer = Conversation.telegram("200", 4242)
    other_chat = Conversation.telegram("300", 9999)
    index.record(older, "100", sent_by_pan=False, now=_NOW)
    index.record(newer, "200", sent_by_pan=False, now=_NOW)
    # More messages in the older request, and a request in another chat, change nothing.
    index.record(older, "201", sent_by_pan=True, now=_NOW)
    index.record(older, "202", sent_by_pan=False, now=_NOW)
    index.record(other_chat, "300", sent_by_pan=False, now=_NOW)

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) == "200"
    assert index.latest_root(ThreadSource.TELEGRAM, "tg:9999") == "300"


def test_the_latest_request_survives_a_reload(tmp_path: Path) -> None:
    _index(tmp_path).record(Conversation.telegram("200", 4242), "200", sent_by_pan=False, now=_NOW)

    assert _index(tmp_path).latest_root(ThreadSource.TELEGRAM, _PLACE) == "200"


@pytest.mark.parametrize("contents", [None, "not json", '["a list"]', '{"telegram|tg:4242": 7}'])
def test_an_empty_chat_or_unreadable_pointer_has_no_latest_request(
    tmp_path: Path, contents: str | None
) -> None:
    index = _index(tmp_path)
    if contents is not None:
        (tmp_path / "reply_index_latest.json").write_text(contents)

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) is None


def test_a_latest_request_past_retention_is_forgotten(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(Conversation.telegram("100", 4242), "100", sent_by_pan=False, now=_NOW)
    later = _NOW + timedelta(days=31)
    index.record(Conversation.telegram("300", 9999), "300", sent_by_pan=False, now=later)

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) is None


def test_pan_posting_in_an_expired_request_leaves_the_latest_request(tmp_path: Path) -> None:
    index = _index(tmp_path)
    request_a = Conversation.telegram("100", 4242)
    request_b = Conversation.telegram("200", 4242)
    index.record(request_a, "100", sent_by_pan=False, now=_NOW)
    index.record(request_b, "200", sent_by_pan=False, now=_NOW + timedelta(days=20))

    # A later write drops request A's expired messages; then pan posts in A again (its status
    # message could not be edited, so a new one is sent).
    index.record(
        Conversation.telegram("300", 9999), "300", sent_by_pan=False, now=_NOW + timedelta(days=33)
    )
    index.record(request_a, "500", sent_by_pan=True, now=_NOW + timedelta(days=35))

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) == "200"


def test_a_root_pan_records_first_never_becomes_the_latest_request(tmp_path: Path) -> None:
    index = _index(tmp_path)

    index.record(Conversation.telegram("100", 4242), "500", sent_by_pan=True, now=_NOW)

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) is None


@pytest.mark.parametrize(
    "forgotten_root, expected_latest", [("200", None), ("100", "200")], ids=["latest", "older"]
)
def test_forget_latest_clears_the_pointer_only_for_that_request(
    tmp_path: Path, forgotten_root: str, expected_latest: str | None
) -> None:
    index = _index(tmp_path)
    index.record(Conversation.telegram("100", 4242), "100", sent_by_pan=False, now=_NOW)
    index.record(Conversation.telegram("200", 4242), "200", sent_by_pan=False, now=_NOW)

    index.forget_latest(Conversation.telegram(forgotten_root, 4242))

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) == expected_latest
    assert _index(tmp_path).latest_root(ThreadSource.TELEGRAM, _PLACE) == expected_latest


def test_the_latest_pointer_is_written_before_the_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _index(tmp_path)
    index_file = tmp_path / "reply_index.jsonl"
    real_replace = Path.replace

    def failing_index_replace(self: Path, target: Path) -> Path:
        if Path(target) == index_file:
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_index_replace)

    with pytest.raises(OSError):
        index.record(Conversation.telegram("200", 4242), "200", sent_by_pan=False, now=_NOW)

    assert "200" in (tmp_path / "reply_index_latest.json").read_text()
    # The index never got the request, so it is not anyone's latest: the next message starts one.
    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) is None


_TOPIC = Conversation.telegram_topic(57, 4242)


def test_a_topic_request_opens_with_the_persons_first_message_in_it(tmp_path: Path) -> None:
    index = _index(tmp_path)
    assert not index.topic_request_open(_TOPIC)

    index.record(_TOPIC, "101", sent_by_pan=False, now=_NOW)

    assert index.topic_request_open(_TOPIC)
    assert _index(tmp_path).topic_request_open(_TOPIC)
    assert not index.topic_request_open(Conversation.telegram_topic(58, 4242))


def test_pan_sending_in_a_topic_does_not_open_its_request(tmp_path: Path) -> None:
    index = _index(tmp_path)

    index.record(_TOPIC, "500", sent_by_pan=True, now=_NOW)

    assert not index.topic_request_open(_TOPIC)


def test_a_topic_request_never_becomes_the_chats_latest_request(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(Conversation.telegram("100", 4242), "100", sent_by_pan=False, now=_NOW)

    index.record(_TOPIC, "101", sent_by_pan=False, now=_NOW)

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) == "100"


def test_a_topic_request_ended_by_done_opens_again_with_the_next_message(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(_TOPIC, "101", sent_by_pan=False, now=_NOW)

    index.forget_latest(_TOPIC)

    assert not index.topic_request_open(_TOPIC)
    index.record(_TOPIC, "130", sent_by_pan=False, now=_NOW)
    assert index.topic_request_open(_TOPIC)


def test_forgetting_a_topic_request_leaves_the_chats_latest_request(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(Conversation.telegram("100", 4242), "100", sent_by_pan=False, now=_NOW)
    index.record(_TOPIC, "101", sent_by_pan=False, now=_NOW)

    index.forget_latest(_TOPIC)

    assert index.latest_root(ThreadSource.TELEGRAM, _PLACE) == "100"


def test_a_topic_request_past_retention_is_no_longer_open(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(_TOPIC, "101", sent_by_pan=False, now=_NOW)
    index.record(
        Conversation.telegram("300", 9999), "300", sent_by_pan=False, now=_NOW + timedelta(days=31)
    )

    assert not index.topic_request_open(_TOPIC)


def test_a_root_message_request_is_never_an_open_topic(tmp_path: Path) -> None:
    index = _index(tmp_path)
    index.record(_CHAT, "100", sent_by_pan=False, now=_NOW)

    assert not index.topic_request_open(_CHAT)


def test_a_topics_name_is_kept_for_its_conversation(tmp_path: Path) -> None:
    index = _index(tmp_path)

    index.record_topic_name(_TOPIC, "Fix the export")

    assert _index(tmp_path).topic_name(_TOPIC) == "Fix the export"
    assert index.topic_name(Conversation.telegram_topic(58, 4242)) is None
    assert index.topic_name(Conversation.telegram_topic(57, 9999)) is None


def test_only_the_newest_topic_names_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pan.data.reply_index.TOPIC_NAMES_MAX_ENTRIES", 2)
    index = _index(tmp_path)
    for thread_id in (1, 2, 3):
        index.record_topic_name(Conversation.telegram_topic(thread_id, 4242), f"topic {thread_id}")

    assert [
        index.topic_name(Conversation.telegram_topic(thread_id, 4242)) for thread_id in (1, 2, 3)
    ] == [None, "topic 2", "topic 3"]


@pytest.mark.parametrize("contents", ["not json", '["a list"]', '{"telegram|tg:4242|topic-57": 7}'])
def test_unreadable_topic_names_read_as_none(tmp_path: Path, contents: str) -> None:
    index = _index(tmp_path)
    (tmp_path / "reply_index_topics.json").write_text(contents)

    assert index.topic_name(_TOPIC) is None
