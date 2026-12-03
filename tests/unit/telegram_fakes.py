from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path

from pan.core.errors import TelegramFormatError, TelegramPostError
from pan.core.models import (
    Conversation,
    PendingConfirmation,
    ReplyIndexEntry,
    TelegramKeyboard,
    ThreadSource,
)

FIXED_NOW = datetime(2026, 12, 2, 10, 4, 0, tzinfo=UTC)
# A private chat's id is its user's id.
OWNER_USER_ID = 1234
OWNER_CHAT_ID = OWNER_USER_ID
OWNER_PLACE = f"tg:{OWNER_CHAT_ID}"


class FixedClock:
    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


class SentMessage:
    def __init__(
        self,
        chat_id: int,
        text: str,
        reply_to: int | None,
        message_id: int,
        keyboard: TelegramKeyboard | None = None,
        thread_id: int | None = None,
        *,
        html: bool = False,
    ) -> None:
        self.chat_id = chat_id
        self.text = text
        self.reply_to = reply_to
        self.message_id = message_id
        self.keyboard = keyboard
        self.thread_id = thread_id
        self.html = html


class FakeTelegramAdapter:
    # The TelegramAdapter seam in memory. Sent messages get ids 500, 501, ...; `sent`, `edits`,
    # `reactions`, `removed_keyboards`, `answers` and `renamed_topics` record every call in
    # order. `topics` is what topics_enabled answers. Set an `*_error` to make that call fail;
    # `refuse_html` refuses a formatted (html) send whose text it is true for, as Telegram
    # refuses markup it cannot parse, and `plain_send_error` fails plain sends only.
    def __init__(self) -> None:
        self.sent: list[SentMessage] = []
        self.refuse_html: Callable[[str], bool] | None = None
        self.plain_send_error: TelegramPostError | None = None
        self.edits: list[tuple[int, int, str]] = []
        self.reactions: list[tuple[int, int]] = []
        self.send_error: TelegramPostError | None = None
        self.edit_error: TelegramPostError | None = None
        self.reaction_error: TelegramPostError | None = None
        self.downloads: list[tuple[str, Path]] = []
        self.download_error: TelegramPostError | None = None
        self.chat_commands: list[tuple[int, list[tuple[str, str]]]] = []
        self.commands_menu_chats: list[int] = []
        self.commands_error: TelegramPostError | None = None
        self.menu_button_error: TelegramPostError | None = None
        self.removed_keyboards: list[tuple[int, int]] = []
        self.remove_keyboard_error: TelegramPostError | None = None
        self.answers: list[tuple[str, str | None]] = []
        self.answer_error: TelegramPostError | None = None
        self.topics = False
        self.topics_error: TelegramPostError | None = None
        self.renamed_topics: list[tuple[int, int, str]] = []
        self.rename_error: TelegramPostError | None = None
        self._next_id = 500

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to: int | None = None,
        keyboard: TelegramKeyboard | None = None,
        thread_id: int | None = None,
        html: bool = False,
    ) -> int:
        if self.send_error is not None:
            raise self.send_error
        if html and self.refuse_html is not None and self.refuse_html(text):
            raise TelegramFormatError("send failed: formatting refused (BadRequest)")
        if not html and self.plain_send_error is not None:
            raise self.plain_send_error
        message_id = self._next_id
        self._next_id += 1
        self.sent.append(
            SentMessage(chat_id, text, reply_to, message_id, keyboard, thread_id, html=html)
        )
        return message_id

    def topics_enabled(self) -> bool:
        if self.topics_error is not None:
            raise self.topics_error
        return self.topics

    def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None:
        if self.rename_error is not None:
            raise self.rename_error
        self.renamed_topics.append((chat_id, thread_id, name))

    def remove_keyboard(self, chat_id: int, message_id: int) -> None:
        if self.remove_keyboard_error is not None:
            raise self.remove_keyboard_error
        self.removed_keyboards.append((chat_id, message_id))

    def answer_callback(self, callback_id: str, toast: str | None = None) -> None:
        if self.answer_error is not None:
            raise self.answer_error
        self.answers.append((callback_id, toast))

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append((chat_id, message_id, text))

    def add_reaction(self, chat_id: int, message_id: int) -> None:
        if self.reaction_error is not None:
            raise self.reaction_error
        self.reactions.append((chat_id, message_id))

    def download_file(self, file_id: str, destination: Path) -> None:
        if self.download_error is not None:
            raise self.download_error
        self.downloads.append((file_id, destination))

    def set_chat_commands(self, chat_id: int, commands: Sequence[tuple[str, str]]) -> None:
        if self.commands_error is not None:
            raise self.commands_error
        self.chat_commands.append((chat_id, list(commands)))

    def show_commands_menu(self, chat_id: int) -> None:
        if self.menu_button_error is not None:
            raise self.menu_button_error
        self.commands_menu_chats.append(chat_id)

    def texts(self) -> list[str]:
        return [message.text for message in self.sent]


class MemoryReplyIndex:
    # The ReplyIndex seam in memory, without retention.
    def __init__(self) -> None:
        self.entries: list[ReplyIndexEntry] = []
        # Each chat's newest request, set by the person's first message of a root.
        self.latest: dict[tuple[ThreadSource, str], str] = {}
        # The topic requests open now (by key): opened by the person's message, ended by done.
        self.open_topics: set[str] = set()
        self.topic_names: dict[str, str] = {}
        self.forgotten: list[Conversation] = []

    def lookup(self, source: ThreadSource, place: str, message_id: str) -> ReplyIndexEntry | None:
        for entry in reversed(self.entries):
            if entry.source is source and entry.place == place and entry.message_id == message_id:
                return entry
        return None

    def record(
        self, conversation: Conversation, message_id: str, *, sent_by_pan: bool, now: datetime
    ) -> None:
        place = conversation.place or ""
        known = any(
            entry.source is conversation.source
            and entry.place == place
            and entry.root_id == conversation.id
            for entry in self.entries
        )
        if conversation.telegram_topic_id() is not None:
            if not sent_by_pan:
                self.open_topics.add(conversation.key)
        elif not sent_by_pan and not known:
            self.latest[(conversation.source, place)] = conversation.id
        self.entries.append(
            ReplyIndexEntry(
                source=conversation.source,
                place=conversation.place or "",
                message_id=message_id,
                root_id=conversation.id,
                sent_by_pan=sent_by_pan,
                recorded_at=now,
            )
        )

    def latest_root(self, source: ThreadSource, place: str) -> str | None:
        return self.latest.get((source, place))

    def topic_request_open(self, conversation: Conversation) -> bool:
        return conversation.key in self.open_topics

    def record_topic_name(self, conversation: Conversation, name: str) -> None:
        self.topic_names[conversation.key] = name

    def topic_name(self, conversation: Conversation) -> str | None:
        return self.topic_names.get(conversation.key)

    def forget_latest(self, conversation: Conversation) -> None:
        self.forgotten.append(conversation)
        self.open_topics.discard(conversation.key)
        key = (conversation.source, conversation.place or "")
        if self.latest.get(key) == conversation.id:
            del self.latest[key]

    def roots(self) -> dict[str, str]:
        # Each recorded message id and its root.
        return {entry.message_id: entry.root_id for entry in self.entries}


class MemoryPendingConfirmations:
    # The PendingConfirmations seam in memory, one question per conversation key.
    def __init__(self, *questions: PendingConfirmation) -> None:
        self.questions = {question.conversation.key: question for question in questions}

    def get(self, conversation: Conversation) -> PendingConfirmation | None:
        return self.questions.get(conversation.key)

    def all_pending(self) -> list[PendingConfirmation]:
        return list(self.questions.values())

    def put(self, pending: PendingConfirmation) -> None:
        self.questions[pending.conversation.key] = pending

    def mark_answered(
        self, conversation: Conversation, answered_at: datetime, answer_text: str
    ) -> None:
        stored = self.questions.get(conversation.key)
        if stored is not None:
            self.questions[conversation.key] = stored.model_copy(
                update={"answered_at": answered_at, "answer_text": answer_text}
            )

    def clear_answer(self, conversation: Conversation, asked_at: datetime) -> None:
        stored = self.questions.get(conversation.key)
        if stored is not None:
            self.questions[conversation.key] = stored.model_copy(
                update={"answered_at": None, "answer_text": None, "asked_at": asked_at}
            )

    def clear(self, conversation: Conversation) -> None:
        self.questions.pop(conversation.key, None)


class MemoryAttachmentStore:
    # The AttachmentStore seam without a disk: paths under ATTACHMENTS_BASE, recorded.
    def __init__(self) -> None:
        self.files: list[Path] = []
        self.discarded: list[Path] = []
        self.removed: list[Conversation] = []
        self.pruned_at: list[datetime] = []
        self.kept: list[list[Conversation]] = []

    def new_file(self, conversation: Conversation, file_name: str) -> Path:
        path = ATTACHMENTS_BASE / f"{conversation.source.value}-{conversation.id}" / file_name
        self.files.append(path)
        return path

    def discard(self, path: Path) -> None:
        self.discarded.append(path)

    def remove(self, conversation: Conversation) -> bool:
        self.removed.append(conversation)
        return True

    def prune(self, now: datetime, keep: Collection[Conversation] = ()) -> int:
        self.pruned_at.append(now)
        self.kept.append(list(keep))
        return 0


ATTACHMENTS_BASE = Path("/pan-test/attachments")
