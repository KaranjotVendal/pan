from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError

from pan.core.models import Conversation, ReplyIndexEntry, ThreadSource
from pan.utils.config import (
    REPLY_INDEX_MAX_ENTRIES,
    REPLY_INDEX_RETENTION,
    TOPIC_NAMES_MAX_ENTRIES,
)
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def reply_index_path(threads_path: Path) -> Path:
    # Kept next to the thread map.
    return threads_path.with_name("reply_index.jsonl")


def _place_key(source: ThreadSource, place: str) -> str:
    return f"{source.value}|{place}"


def _request_slot(conversation: Conversation) -> str:
    # Where the latest file keeps a request open: the chat for a request rooted at a message
    # (its newest one), the thread itself for a topic request (its own, apart from the chat's).
    place_key = _place_key(conversation.source, conversation.place or "")
    if conversation.telegram_topic_id() is None:
        return place_key
    return f"{place_key}|{conversation.id}"


class FileReplyIndex:
    # The ReplyIndex seam over a JSON-lines file, one ReplyIndexEntry per line. Telegram says
    # only which message a reply answers, so a reply's root is its parent's root, read here.
    # Reads never fail: an unreadable file or line counts as no entries. Written under an
    # exclusive lock, since the Telegram gateway and every reporting command write it. Next to
    # it, under the same lock, `<name>_latest.json` maps each chat to its newest request's root:
    # set when the gateway records the person's message as the first of a request (never by
    # pan's own sends), cleared by forget_latest (`pan done`). It is written before the index,
    # so a pointer whose request the index lacks (a write that failed in between) reads as none.
    # A topic request (a thread of the chat) never moves the chat's pointer: the same file keeps
    # it open in a slot of its own from the person's first message in it until `pan done`, so
    # the thread's next message after `done` starts a new request under the same id.
    # `<name>_topics.json` keeps each thread's name, for `done` to rename it.
    def __init__(self, path: Path) -> None:
        self._path = path
        self._latest_path = path.with_name(f"{path.stem}_latest.json")
        self._topics_path = path.with_name(f"{path.stem}_topics.json")

    def _read_latest(self) -> dict[str, str]:
        return _read_string_map(self._latest_path, "latest roots")

    def _holds_root(self, conversation: Conversation) -> bool:
        place = conversation.place or ""
        return any(
            entry.source is conversation.source
            and entry.place == place
            and entry.root_id == conversation.id
            for entry in self._read_all()
        )

    def topic_request_open(self, conversation: Conversation) -> bool:
        # For a topic request: the person has written in the thread since it was last closed
        # (`pan done`), and the index still holds a message of it. False for any other request.
        if conversation.telegram_topic_id() is None:
            return False
        if self._read_latest().get(_request_slot(conversation)) != conversation.id:
            return False
        return self._holds_root(conversation)

    def record_topic_name(self, conversation: Conversation, name: str) -> None:
        # The thread's name, from Telegram's "topic created" message; at most
        # TOPIC_NAMES_MAX_ENTRIES (the newest) are kept. Raises OSError when it cannot write.
        key = _request_slot(conversation)
        with self._locked():
            names = _read_string_map(self._topics_path, "topic names")
            names.pop(key, None)
            names[key] = name
            kept = dict(list(names.items())[-TOPIC_NAMES_MAX_ENTRIES:])
            _write_atomically(self._topics_path, json.dumps(kept))
        logger.info(f"reply index recorded a topic name conversation={conversation.key}")

    def topic_name(self, conversation: Conversation) -> str | None:
        return _read_string_map(self._topics_path, "topic names").get(_request_slot(conversation))

    def latest_root(self, source: ThreadSource, place: str) -> str | None:
        # The chat's newest request, while the index still holds a message of it (a request
        # past REPLY_INDEX_RETENTION is forgotten, like its messages).
        root_id = self._read_latest().get(_place_key(source, place))
        if root_id is None:
            return None
        for entry in self._read_all():
            if entry.source is source and entry.place == place and entry.root_id == root_id:
                return root_id
        return None

    def _read_all(self) -> list[ReplyIndexEntry]:
        try:
            lines = self._path.read_text().splitlines()
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(f"reply index unreadable, treating as empty: {type(e).__name__}")
            return []
        entries: list[ReplyIndexEntry] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                entries.append(ReplyIndexEntry.model_validate_json(line))
            except ValidationError:
                logger.warning("reply index skipping an unparseable line")
        return entries

    def lookup(self, source: ThreadSource, place: str, message_id: str) -> ReplyIndexEntry | None:
        # The newest entry for the message, or None.
        for entry in reversed(self._read_all()):
            if entry.source is source and entry.place == place and entry.message_id == message_id:
                return entry
        return None

    def record(
        self, conversation: Conversation, message_id: str, *, sent_by_pan: bool, now: datetime
    ) -> None:
        # Appends the entry and drops those past REPLY_INDEX_RETENTION, keeping at most
        # REPLY_INDEX_MAX_ENTRIES (the newest). Raises OSError when the file cannot be written.
        entry = ReplyIndexEntry(
            source=conversation.source,
            place=conversation.place or "",
            message_id=message_id,
            root_id=conversation.id,
            sent_by_pan=sent_by_pan,
            recorded_at=now,
        )
        slot = _request_slot(conversation)
        with self._locked():
            oldest_kept = now - REPLY_INDEX_RETENTION
            stored_entries = self._read_all()
            if conversation.telegram_topic_id() is not None:
                starts_request = not sent_by_pan and self._read_latest().get(slot) != entry.root_id
            else:
                starts_request = not sent_by_pan and not any(
                    stored.source is entry.source
                    and stored.place == entry.place
                    and stored.root_id == entry.root_id
                    for stored in stored_entries
                )
            if starts_request:
                self._set_latest(slot, entry.root_id)
            kept = [stored for stored in stored_entries if stored.recorded_at >= oldest_kept]
            kept = [*kept, entry][-REPLY_INDEX_MAX_ENTRIES:]
            temp_path = self._path.with_name(self._path.name + ".tmp")
            temp_path.write_text("".join(f"{stored.model_dump_json()}\n" for stored in kept))
            temp_path.replace(self._path)
        logger.info(
            f"reply index recorded conversation={conversation.key} sent_by_pan={sent_by_pan}"
        )

    def forget_latest(self, conversation: Conversation) -> None:
        # After `pan done`: the chat's next plain message starts a new request (for a topic
        # request, the thread's next message). A pointer to another request is left alone.
        # Raises OSError when the file cannot be written.
        key = _request_slot(conversation)
        with self._locked():
            if self._read_latest().get(key) == conversation.id:
                self._set_latest(key, None)
                logger.info(
                    f"reply index forgot the latest request conversation={conversation.key}"
                )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self._path.with_name(self._path.name + ".lock")
        with lock_path.open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _set_latest(self, key: str, root_id: str | None) -> None:
        # Called under the lock.
        latest = self._read_latest()
        if root_id is None:
            latest.pop(key, None)
        else:
            latest[key] = root_id
        _write_atomically(self._latest_path, json.dumps(latest))


def _read_string_map(path: Path, what: str) -> dict[str, str]:
    # A JSON object of strings; anything unreadable counts as empty, as do non-string values.
    try:
        stored = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning(f"reply index {what} unreadable, treating as none: {type(e).__name__}")
        return {}
    if not isinstance(stored, dict):
        return {}
    return {key: value for key, value in stored.items() if isinstance(value, str)}


def _write_atomically(path: Path, text: str) -> None:
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_text(text)
    temp_path.replace(path)
