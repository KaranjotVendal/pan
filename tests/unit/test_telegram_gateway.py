from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from telegram_fakes import (
    ATTACHMENTS_BASE,
    FIXED_NOW,
    OWNER_CHAT_ID,
    OWNER_PLACE,
    OWNER_USER_ID,
    FakeTelegramAdapter,
    FixedClock,
    MemoryAttachmentStore,
    MemoryPendingConfirmations,
    MemoryReplyIndex,
)

from pan.core.errors import TelegramFileTooBigError, TelegramPostError
from pan.core.models import (
    ConfirmationCandidate,
    Conversation,
    InboxItem,
    PendingConfirmation,
    ThreadRecord,
    WorkerStatus,
)
from pan.frontend.telegram.adapter import (
    IncomingAttachment,
    IncomingTelegramCallback,
    IncomingTelegramMessage,
    TelegramMessageKind,
)
from pan.frontend.telegram.gateway import TelegramGateway, live_tied_conversations
from pan.frontend.telegram.render import (
    CLOSED_QUESTION_TOAST,
    DOWNLOAD_FAILED_REPLY,
    NEW_COMMAND_WITHOUT_REQUEST_REPLY,
    OVERSIZE_REPLY,
    UNSUPPORTED_MEDIA_REPLY,
)
from pan.utils.config import TELEGRAM_ATTACHMENT_MAX_BYTES, TELEGRAM_COMMANDS


class _RecordingInbox:
    def __init__(self) -> None:
        self.items: list[InboxItem] = []

    def append(self, item: InboxItem) -> None:
        self.items.append(item)

    def drain(self) -> list[InboxItem]:  # pragma: no cover - the gateway never drains
        raise NotImplementedError


_STATUS_MESSAGE = 500
_LIVE_REQUEST = Conversation.telegram("90", OWNER_CHAT_ID)


def _message(**changes: object) -> IncomingTelegramMessage:
    message = IncomingTelegramMessage(
        update_id=9001,
        message_id=100,
        chat_id=OWNER_CHAT_ID,
        chat_type="private",
        sender_id=OWNER_USER_ID,
        kind=TelegramMessageKind.TEXT,
        text="fix the flaky export test in atlas",
    )
    return message.model_copy(update=changes)


def _gateway(
    reply_index: MemoryReplyIndex | None = None,
    adapter: FakeTelegramAdapter | None = None,
    attachments: MemoryAttachmentStore | None = None,
    confirmations: MemoryPendingConfirmations | None = None,
) -> tuple[TelegramGateway, FakeTelegramAdapter, _RecordingInbox, MemoryReplyIndex]:
    adapter = adapter if adapter is not None else FakeTelegramAdapter()
    inbox = _RecordingInbox()
    reply_index = reply_index if reply_index is not None else MemoryReplyIndex()
    gateway = TelegramGateway(
        adapter,
        inbox,
        reply_index,
        FixedClock(),
        attachments=attachments if attachments is not None else MemoryAttachmentStore(),
        confirmations=confirmations if confirmations is not None else MemoryPendingConfirmations(),
        live_conversations=lambda: [_LIVE_REQUEST],
        owner_user_id=OWNER_USER_ID,
    )
    return gateway, adapter, inbox, reply_index


def _index_with_a_request() -> MemoryReplyIndex:
    # Request 100 from the person, then pan's status message 500 in reply to it, and the
    # person's follow-up 120 in the same request.
    reply_index = MemoryReplyIndex()
    request = Conversation.telegram("100", OWNER_CHAT_ID)
    reply_index.record(request, "100", sent_by_pan=False, now=FIXED_NOW)
    reply_index.record(request, str(_STATUS_MESSAGE), sent_by_pan=True, now=FIXED_NOW)
    reply_index.record(request, "120", sent_by_pan=False, now=FIXED_NOW)
    return reply_index


@pytest.mark.parametrize(
    "message, expected_root, expected_is_reply",
    [
        (_message(), "100", False),
        (_message(message_id=130, reply_to_message_id=_STATUS_MESSAGE, text="check"), "100", True),
        (_message(message_id=130, reply_to_message_id=120, text="also the csv"), "100", True),
        (_message(message_id=130, reply_to_message_id=77, text="and this"), "77", True),
    ],
    ids=["new-message", "reply-to-pans-status", "reply-to-own-message", "unknown-parent"],
)
def test_an_owners_text_message_reaches_the_inbox_in_its_request(
    message: IncomingTelegramMessage, expected_root: str, expected_is_reply: bool
) -> None:
    reply_index = _index_with_a_request() if message.reply_to_message_id else MemoryReplyIndex()
    gateway, adapter, inbox, reply_index = _gateway(reply_index)

    gateway.handle_message(message)

    assert inbox.items == [
        InboxItem(
            id="telegram-9001",
            author=str(OWNER_USER_ID),
            conversation=Conversation(source="telegram", id=expected_root, place=OWNER_PLACE),
            is_thread_reply=expected_is_reply,
            raw_text=message.text or "",
            received_at=FIXED_NOW,
            mentioned=True,
        )
    ]
    assert adapter.reactions == [(OWNER_CHAT_ID, message.message_id)]
    recorded = reply_index.lookup(
        inbox.items[0].conversation.source, OWNER_PLACE, str(message.message_id)
    )
    assert recorded is not None
    assert recorded.root_id == expected_root
    assert not recorded.sent_by_pan
    assert adapter.sent == []


@pytest.mark.parametrize(
    "message",
    [
        _message(sender_id=5678, chat_id=5678),
        _message(chat_id=-100200, chat_type="group"),
        _message(chat_id=-100200, chat_type="supergroup"),
        _message(sender_id=None),
        _message(sender_is_bot=True),
        _message(sender_is_pan=True),
        _message(message_id=_STATUS_MESSAGE),
    ],
    ids=[
        "stranger",
        "owner-in-a-group",
        "owner-in-a-supergroup",
        "no-sender",
        "a-bot",
        "pan-itself",
        "pans-own-message",
    ],
)
def test_strangers_groups_and_echoes_are_dropped_silently(
    message: IncomingTelegramMessage,
) -> None:
    gateway, adapter, inbox, _reply_index = _gateway(_index_with_a_request())

    gateway.handle_message(message)

    assert inbox.items == []
    assert adapter.reactions == []
    assert adapter.sent == []


@pytest.mark.parametrize(
    "kind",
    [
        TelegramMessageKind.VOICE,
        TelegramMessageKind.AUDIO,
        TelegramMessageKind.VIDEO,
        TelegramMessageKind.STICKER,
    ],
)
def test_voice_audio_video_and_stickers_get_one_plain_reply_and_reach_nothing(
    kind: TelegramMessageKind,
) -> None:
    gateway, adapter, inbox, reply_index = _gateway()

    gateway.handle_message(_message(kind=kind, text=None))

    assert [(sent.chat_id, sent.reply_to, sent.text) for sent in adapter.sent] == [
        (OWNER_CHAT_ID, 100, UNSUPPORTED_MEDIA_REPLY)
    ]
    assert UNSUPPORTED_MEDIA_REPLY == (
        "Voice notes and videos aren't supported yet; send text, a photo or a file."
    )
    assert inbox.items == []
    assert adapter.reactions == []
    assert reply_index.entries == []


def _attachment_message(**changes: object) -> IncomingTelegramMessage:
    return _message(
        kind=TelegramMessageKind.PHOTO,
        text=None,
        caption="the error on the login page",
        attachment=IncomingAttachment(
            file_id="file-abc", file_size=2_000_000, file_name="photo-100.jpg"
        ),
    ).model_copy(update=changes)


@pytest.mark.parametrize(
    "message, expected_name, expected_text",
    [
        (
            _attachment_message(),
            "photo-100.jpg",
            "the error on the login page\nAttached file: {path}",
        ),
        (
            _attachment_message(
                kind=TelegramMessageKind.DOCUMENT,
                caption=None,
                attachment=IncomingAttachment(
                    file_id="file-def", file_size=None, file_name="../crash log.txt"
                ),
            ),
            "../crash log.txt",
            "Attached file: {path}",
        ),
        (
            _attachment_message(caption="@pan new: look at this"),
            "photo-100.jpg",
            "new: look at this\nAttached file: {path}",
        ),
    ],
    ids=["photo-with-caption", "document-without-caption", "caption-starting-a-request"],
)
def test_a_photo_or_document_is_downloaded_and_its_path_reaches_the_inbox(
    message: IncomingTelegramMessage, expected_name: str, expected_text: str
) -> None:
    attachments = MemoryAttachmentStore()
    gateway, adapter, inbox, _reply_index = _gateway(attachments=attachments)

    gateway.handle_message(message)

    (path,) = attachments.files
    assert path == ATTACHMENTS_BASE / "telegram-100" / expected_name
    assert message.attachment is not None
    assert adapter.downloads == [(message.attachment.file_id, path)]
    (item,) = inbox.items
    assert item.raw_text == expected_text.format(path=path)
    assert item.conversation == Conversation.telegram("100", OWNER_CHAT_ID)
    assert adapter.reactions == [(OWNER_CHAT_ID, 100)]
    assert adapter.sent == []


def test_an_attachment_continues_the_latest_request_like_text() -> None:
    attachments = MemoryAttachmentStore()
    gateway, _adapter, inbox, _reply_index = _gateway(
        _index_with_a_request(), attachments=attachments
    )

    gateway.handle_message(_attachment_message(message_id=130))

    (item,) = inbox.items
    assert item.conversation == Conversation.telegram("100", OWNER_CHAT_ID)
    assert item.is_thread_reply


@pytest.mark.parametrize(
    "file_size, download_error, expected_reply, expected_discarded",
    [
        (TELEGRAM_ATTACHMENT_MAX_BYTES + 1, None, OVERSIZE_REPLY, False),
        (
            2_000_000,
            TelegramPostError("download failed: NetworkError"),
            DOWNLOAD_FAILED_REPLY,
            True,
        ),
        (
            None,
            TelegramFileTooBigError("download failed: file is too big"),
            OVERSIZE_REPLY,
            True,
        ),
    ],
    ids=["over-20-mb", "download-failed", "too-big-without-a-declared-size"],
)
def test_an_attachment_that_cannot_be_taken_gets_one_reply_and_no_item(
    file_size: int | None,
    download_error: TelegramPostError | None,
    expected_reply: str,
    expected_discarded: bool,
) -> None:
    adapter = FakeTelegramAdapter()
    adapter.download_error = download_error
    attachments = MemoryAttachmentStore()
    gateway, _adapter, inbox, reply_index = _gateway(adapter=adapter, attachments=attachments)

    gateway.handle_message(
        _attachment_message(
            attachment=IncomingAttachment(
                file_id="file-abc", file_size=file_size, file_name="photo-100.jpg"
            )
        )
    )

    assert adapter.texts() == [expected_reply]
    assert (OVERSIZE_REPLY, DOWNLOAD_FAILED_REPLY) == (
        "That file is over 20 MB; send a link instead.",
        "I couldn't download that file; please send it again.",
    )
    assert inbox.items == []
    assert reply_index.entries == []
    assert adapter.reactions == []
    if expected_discarded:
        assert attachments.files
        assert attachments.discarded == attachments.files
    else:
        assert attachments.files == []


def test_another_kind_of_message_is_dropped_silently() -> None:
    gateway, adapter, inbox, _reply_index = _gateway()

    gateway.handle_message(_message(kind=TelegramMessageKind.OTHER, text=None))

    assert (inbox.items, adapter.sent, adapter.reactions) == ([], [], [])


@pytest.mark.parametrize(
    "text, expected_start",
    [
        ("/start", "Usage: pan"),
        ("/help", "Usage: pan"),
        ("help", "Usage: pan"),
        ("/help relay", "Usage: pan relay"),
        ("help relay", "Usage: pan relay"),
    ],
)
def test_help_is_answered_by_the_gateway_itself(text: str, expected_start: str) -> None:
    gateway, adapter, inbox, _reply_index = _gateway()

    gateway.handle_message(_message(text=text))

    assert inbox.items == []
    assert adapter.reactions == []
    assert adapter.sent
    assert adapter.sent[0].text.startswith(expected_start)
    assert all(sent.reply_to == 100 for sent in adapter.sent)
    assert "```" not in "".join(adapter.texts())


def test_a_failed_reaction_still_delivers_the_message() -> None:
    adapter = FakeTelegramAdapter()
    adapter.reaction_error = TelegramPostError("reaction failed: NetworkError")
    gateway, _adapter, inbox, _reply_index = _gateway(adapter=adapter)

    gateway.handle_message(_message())

    assert [item.id for item in inbox.items] == ["telegram-9001"]


def test_a_reply_index_that_cannot_be_written_still_delivers_the_message() -> None:
    class _BrokenIndex(MemoryReplyIndex):
        def record(self, *args: object, **kwargs: object) -> None:
            raise OSError("disk full")

    gateway, _adapter, inbox, _reply_index = _gateway(_BrokenIndex())

    gateway.handle_message(_message())

    assert [item.id for item in inbox.items] == ["telegram-9001"]


@pytest.mark.parametrize(
    "text, expected_text",
    [
        ("@pan done --discard", "done --discard"),
        ("@PAN  done --discard", "done --discard"),
        ("@pan_test_bot done --discard", "done --discard"),
        ("@Pan_Test_Bot, done --discard", "done --discard"),
        ("@pan: check", "check"),
        ("@panda hello", "@panda hello"),
        ("ask @pan later", "ask @pan later"),
        ("done --discard", "done --discard"),
    ],
    ids=[
        "pan",
        "pan-any-case",
        "bot-username",
        "bot-username-any-case",
        "pan-colon",
        "longer-name-kept",
        "not-leading-kept",
        "no-mention",
    ],
)
def test_a_leading_mention_of_pan_is_stripped_before_the_inbox(
    text: str, expected_text: str
) -> None:
    gateway, _adapter, inbox, _reply_index = _gateway()

    gateway.handle_message(_message(text=text, bot_username="pan_test_bot"))

    assert [item.raw_text for item in inbox.items] == [expected_text]


def test_telegram_help_tells_the_person_what_to_type_without_a_mention() -> None:
    gateway, adapter, _inbox, _reply_index = _gateway()

    gateway.handle_message(_message(text="/help"))

    help_text = "".join(adapter.texts())
    assert "@pan" not in help_text
    assert "From Telegram" in help_text
    assert "reply in slack" not in help_text


def _index_with_two_requests() -> MemoryReplyIndex:
    # Request 100 (with the person's follow-up 120), then the newer request 200.
    reply_index = _index_with_a_request()
    newer = Conversation.telegram("200", OWNER_CHAT_ID)
    reply_index.record(newer, "200", sent_by_pan=False, now=FIXED_NOW)
    reply_index.record(newer, "501", sent_by_pan=True, now=FIXED_NOW)
    return reply_index


@pytest.mark.parametrize(
    "message, expected_root, expected_is_reply, expected_text",
    [
        (_message(message_id=130, text="check"), "200", True, "check"),
        (_message(message_id=130, text="yes"), "200", True, "yes"),
        (_message(message_id=130, text="@pan done"), "200", True, "done"),
        (_message(message_id=130, text="newer idea"), "200", True, "newer idea"),
        (
            _message(message_id=130, reply_to_message_id=120, text="also the csv"),
            "100",
            True,
            "also the csv",
        ),
        (_message(message_id=130, text="new: fix x"), "130", False, "new: fix x"),
        (_message(message_id=130, text="New:fix x"), "130", False, "New:fix x"),
        (_message(message_id=130, text="  NEW :  fix x"), "130", False, "NEW :  fix x"),
        (_message(message_id=130, text="@pan new: fix x"), "130", False, "new: fix x"),
        (
            _message(message_id=130, text="@Pan_Test_Bot new: fix x", bot_username="pan_test_bot"),
            "130",
            False,
            "new: fix x",
        ),
    ],
    ids=[
        "plain-check-continues-latest",
        "plain-yes-continues-latest",
        "plain-done-continues-latest",
        "starts-with-new-but-is-not-new-colon",
        "swipe-reply-to-older-stays-older",
        "new-colon",
        "new-colon-any-case",
        "new-colon-spaces",
        "pan-new-colon",
        "bot-new-colon",
    ],
)
def test_a_plain_message_continues_the_latest_request_unless_it_says_new(
    message: IncomingTelegramMessage,
    expected_root: str,
    expected_is_reply: bool,
    expected_text: str,
) -> None:
    gateway, _adapter, inbox, reply_index = _gateway(_index_with_two_requests())

    gateway.handle_message(message)

    (item,) = inbox.items
    assert item.conversation == Conversation.telegram(expected_root, OWNER_CHAT_ID)
    assert item.is_thread_reply is expected_is_reply
    assert item.raw_text == expected_text
    expected_latest = "130" if expected_root == "130" else "200"
    assert reply_index.latest_root(item.conversation.source, OWNER_PLACE) == expected_latest


def test_the_first_message_in_an_empty_chat_starts_a_request() -> None:
    gateway, _adapter, inbox, reply_index = _gateway()

    gateway.handle_message(_message(text="check"))

    (item,) = inbox.items
    assert item.conversation == Conversation.telegram("100", OWNER_CHAT_ID)
    assert not item.is_thread_reply
    assert reply_index.latest_root(item.conversation.source, OWNER_PLACE) == "100"


def test_pruning_keeps_the_attachments_of_requests_with_a_live_session() -> None:
    attachments = MemoryAttachmentStore()
    gateway, _adapter, _inbox, _reply_index = _gateway(attachments=attachments)

    gateway.prune_attachments()

    assert attachments.pruned_at == [FIXED_NOW]
    assert attachments.kept == [[_LIVE_REQUEST]]


def _record_in(conversation: Conversation, status: WorkerStatus, *, tied: bool) -> ThreadRecord:
    return ThreadRecord(
        conversation=conversation,
        terminal_name="pan-task",
        terminal_address="t1",
        worktree_path=Path("/tmp/wt"),
        status=status,
        tied=tied,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


def test_live_tied_conversations_are_the_tied_ones_still_running() -> None:
    running = Conversation.telegram("100", OWNER_CHAT_ID)
    idle = Conversation.telegram("200", OWNER_CHAT_ID)

    class _Records:
        def records(self) -> list[ThreadRecord]:
            return [
                _record_in(running, WorkerStatus.RUNNING, tied=True),
                _record_in(idle, WorkerStatus.IDLE, tied=True),
                _record_in(
                    Conversation.telegram("300", OWNER_CHAT_ID), WorkerStatus.DONE, tied=True
                ),
                _record_in(
                    Conversation.telegram("400", OWNER_CHAT_ID), WorkerStatus.FAILED, tied=True
                ),
                _record_in(
                    Conversation.telegram("500", OWNER_CHAT_ID), WorkerStatus.IDLE, tied=False
                ),
            ]

    assert live_tied_conversations(_Records()) == [running, idle]


def test_the_command_menu_is_set_for_the_owners_chat_only() -> None:
    gateway, adapter, _inbox, _reply_index = _gateway()

    gateway.set_up_command_menu()

    assert adapter.chat_commands == [(OWNER_CHAT_ID, list(TELEGRAM_COMMANDS))]
    assert adapter.commands_menu_chats == [OWNER_CHAT_ID]
    assert [name for name, _description in TELEGRAM_COMMANDS] == [
        "new",
        "check",
        "done",
        "sessions",
        "help",
    ]


@pytest.mark.parametrize(
    "failing_call", ["commands_error", "menu_button_error"], ids=["commands", "menu-button"]
)
def test_a_command_menu_that_cannot_be_set_is_logged_and_the_gateway_keeps_going(
    failing_call: str,
) -> None:
    adapter = FakeTelegramAdapter()
    setattr(adapter, failing_call, TelegramPostError("commands failed: NetworkError"))
    gateway, _adapter, inbox, _reply_index = _gateway(adapter=adapter)

    gateway.set_up_command_menu()
    gateway.handle_message(_message())

    assert [item.id for item in inbox.items] == ["telegram-9001"]


@pytest.mark.parametrize(
    "text, expected_text, expected_root",
    [
        ("/new fix x", "new: fix x", "130"),
        ("/NEW fix x", "new: fix x", "130"),
        ("/new@pan_test_bot fix x", "new: fix x", "130"),
        ("/new@Pan_Test_Bot   fix x", "new: fix x", "130"),
        ("/new\nfix x\nand the csv", "new: fix x\nand the csv", "130"),
        ("@pan /new fix x", "new: fix x", "130"),
        ("/check", "check", "200"),
        ("/check@pan_test_bot", "check", "200"),
        ("/Check", "check", "200"),
        ("/done", "done", "200"),
        ("/done --discard", "done --discard", "200"),
        ("/sessions", "sessions", "200"),
        ("/SESSIONS@PAN_TEST_BOT", "sessions", "200"),
        ("/deploy now", "/deploy now", "200"),
        ("/checkout main", "/checkout main", "200"),
        ("/check@another_bot", "/check@another_bot", "200"),
        ("please /check", "please /check", "200"),
    ],
    ids=[
        "new",
        "new-any-case",
        "new-bot-username",
        "new-bot-username-any-case",
        "new-multiline",
        "new-after-mention",
        "check",
        "check-bot-username",
        "check-any-case",
        "done",
        "done-rest-kept",
        "sessions",
        "sessions-any-case",
        "unknown-command-unchanged",
        "longer-name-unchanged",
        "another-bot-unchanged",
        "not-leading-unchanged",
    ],
)
def test_a_menu_command_reaches_the_inbox_as_the_words_it_stands_for(
    text: str, expected_text: str, expected_root: str
) -> None:
    gateway, _adapter, inbox, _reply_index = _gateway(_index_with_two_requests())

    gateway.handle_message(_message(message_id=130, text=text, bot_username="pan_test_bot"))

    (item,) = inbox.items
    assert item.raw_text == expected_text
    assert item.conversation == Conversation.telegram(expected_root, OWNER_CHAT_ID)


@pytest.mark.parametrize("text", ["/new", "/new@pan_test_bot", "  /NEW  "])
def test_new_without_a_request_gets_a_hint_and_reaches_nothing(text: str) -> None:
    gateway, adapter, inbox, reply_index = _gateway()

    gateway.handle_message(_message(text=text, bot_username="pan_test_bot"))

    assert inbox.items == []
    assert adapter.reactions == []
    assert [(sent.text, sent.reply_to) for sent in adapter.sent] == [
        (NEW_COMMAND_WITHOUT_REQUEST_REPLY, 100)
    ]
    assert reply_index.entries == []


@pytest.mark.parametrize(
    "caption, expected_text, expected_root",
    [
        ("/new look at this", "new: look at this\nAttached file: {path}", "130"),
        ("/new", "new:\nAttached file: {path}", "130"),
        ("/check@pan_test_bot", "check\nAttached file: {path}", "100"),
    ],
    ids=["new-with-request", "new-alone", "check"],
)
def test_a_caption_command_is_rewritten_like_text(
    caption: str, expected_text: str, expected_root: str
) -> None:
    attachments = MemoryAttachmentStore()
    gateway, _adapter, inbox, _reply_index = _gateway(
        _index_with_a_request(), attachments=attachments
    )

    gateway.handle_message(
        _attachment_message(message_id=130, caption=caption, bot_username="pan_test_bot")
    )

    (path,) = attachments.files
    (item,) = inbox.items
    assert item.raw_text == expected_text.format(path=path)
    assert item.conversation == Conversation.telegram(expected_root, OWNER_CHAT_ID)


# Tap-to-answer: pan's question 501 in request 100, with its buttons, and the open question.
_QUESTION_MESSAGE = 501
_QUESTION_TEXT = "Which session? Reply 1 or 2:\n1. pan-a\n2. pan-b"
_REQUEST = Conversation.telegram("100", OWNER_CHAT_ID)


def _index_with_a_question() -> MemoryReplyIndex:
    reply_index = _index_with_a_request()
    reply_index.record(_REQUEST, str(_QUESTION_MESSAGE), sent_by_pan=True, now=FIXED_NOW)
    return reply_index


def _open_question(asked_at: datetime = FIXED_NOW - timedelta(minutes=1)) -> PendingConfirmation:
    return PendingConfirmation(
        conversation=_REQUEST,
        selector="backend",
        task="add the tests",
        requester=str(OWNER_USER_ID),
        candidates=[
            ConfirmationCandidate(address="t3", cwd=Path("/tmp/a"), label="pan-a"),
            ConfirmationCandidate(address="t4", cwd=Path("/tmp/b"), label="pan-b"),
        ],
        created_at=asked_at,
    )


def _tap(**changes: object) -> IncomingTelegramCallback:
    callback = IncomingTelegramCallback(
        update_id=9100,
        callback_id="cb-1",
        sender_id=OWNER_USER_ID,
        chat_id=OWNER_CHAT_ID,
        chat_type="private",
        message_id=_QUESTION_MESSAGE,
        message_text=_QUESTION_TEXT,
        data="pan:2",
    )
    return callback.model_copy(update=changes)


def _question_gateway(
    adapter: FakeTelegramAdapter | None = None,
    confirmations: MemoryPendingConfirmations | None = None,
) -> tuple[TelegramGateway, FakeTelegramAdapter, _RecordingInbox, MemoryReplyIndex]:
    return _gateway(
        _index_with_a_question(),
        adapter=adapter,
        confirmations=confirmations
        if confirmations is not None
        else MemoryPendingConfirmations(_open_question()),
    )


@pytest.mark.parametrize(
    "data, expected_text, expected_label",
    [
        ("pan:yes", "yes", "Yes"),
        ("pan:no", "no", "No"),
        ("pan:none", "none", "None"),
        ("pan:2", "2", "2"),
    ],
    ids=["yes", "no", "none", "number"],
)
def test_a_tap_on_pans_question_reaches_the_inbox_as_the_typed_reply(
    data: str, expected_text: str, expected_label: str
) -> None:
    gateway, adapter, inbox, reply_index = _question_gateway()
    entries_before = list(reply_index.entries)
    latest_before = dict(reply_index.latest)

    gateway.handle_callback(_tap(data=data))

    assert inbox.items == [
        InboxItem(
            id="telegram-cb-9100",
            author=str(OWNER_USER_ID),
            conversation=_REQUEST,
            is_thread_reply=True,
            raw_text=expected_text,
            received_at=FIXED_NOW,
            mentioned=True,
        )
    ]
    assert adapter.answers == [("cb-1", None)]
    assert adapter.removed_keyboards == [(OWNER_CHAT_ID, _QUESTION_MESSAGE)]
    assert adapter.edits == [
        (OWNER_CHAT_ID, _QUESTION_MESSAGE, f"{_QUESTION_TEXT}\n\nYou picked: {expected_label}")
    ]
    # A tap is no message: nothing new in the reply index, and the latest request stays put,
    # as for a typed reply in a request that already exists.
    assert reply_index.entries == entries_before
    assert reply_index.latest == latest_before
    assert adapter.reactions == []
    assert adapter.sent == []


def test_a_tap_on_a_question_whose_text_telegram_no_longer_gives_only_loses_its_buttons() -> None:
    gateway, adapter, inbox, _reply_index = _question_gateway()

    gateway.handle_callback(_tap(message_text=None))

    assert [item.raw_text for item in inbox.items] == ["2"]
    assert adapter.removed_keyboards == [(OWNER_CHAT_ID, _QUESTION_MESSAGE)]
    assert adapter.edits == []


@pytest.mark.parametrize(
    "callback",
    [
        _tap(sender_id=5678),
        _tap(chat_id=-100200, chat_type="group"),
        _tap(chat_id=None, chat_type=None, message_id=None, message_text=None),
        _tap(data=None),
        _tap(data="pan:0"),
        _tap(data="pan:10"),
        _tap(data="pan:maybe"),
        _tap(data="other:1"),
        _tap(data="pan:2 "),
    ],
    ids=[
        "stranger",
        "group",
        "no-message",
        "no-data",
        "zero",
        "two-digits",
        "unknown-word",
        "other-prefix",
        "trailing-space",
    ],
)
def test_a_tap_from_anyone_else_or_with_unknown_data_is_dropped(
    callback: IncomingTelegramCallback,
) -> None:
    gateway, adapter, inbox, _reply_index = _question_gateway()

    gateway.handle_callback(callback)

    assert inbox.items == []
    assert adapter.answers == [("cb-1", None)]
    assert adapter.edits == []
    assert adapter.removed_keyboards == []


@pytest.mark.parametrize(
    "callback, confirmations",
    [
        (_tap(message_id=777), None),
        (_tap(message_id=120), None),
        (_tap(), MemoryPendingConfirmations()),
        (_tap(), MemoryPendingConfirmations(_open_question(FIXED_NOW - timedelta(days=2)))),
    ],
    ids=["unknown-message", "the-persons-own-message", "no-open-question", "expired-question"],
)
def test_a_tap_on_a_closed_question_gets_a_toast_and_no_item(
    callback: IncomingTelegramCallback, confirmations: MemoryPendingConfirmations | None
) -> None:
    gateway, adapter, inbox, _reply_index = _question_gateway(confirmations=confirmations)

    gateway.handle_callback(callback)

    assert inbox.items == []
    assert adapter.answers == [("cb-1", CLOSED_QUESTION_TOAST)]
    assert adapter.edits == []
    assert adapter.removed_keyboards == []


def test_a_second_tap_on_the_same_question_is_closed() -> None:
    gateway, adapter, inbox, _reply_index = _question_gateway()

    gateway.handle_callback(_tap())
    gateway.handle_callback(_tap(update_id=9101, callback_id="cb-2", data="pan:1"))

    assert [item.raw_text for item in inbox.items] == ["2"]
    assert adapter.answers == [("cb-1", None), ("cb-2", CLOSED_QUESTION_TOAST)]
    assert len(adapter.edits) == 1


def test_a_tap_whose_answer_and_edits_fail_still_reaches_the_inbox() -> None:
    adapter = FakeTelegramAdapter()
    adapter.answer_error = TelegramPostError("answer failed: BadRequest")
    adapter.remove_keyboard_error = TelegramPostError("edit failed: BadRequest")
    adapter.edit_error = TelegramPostError("edit failed: BadRequest")
    gateway, _adapter, inbox, _reply_index = _question_gateway(adapter=adapter)

    gateway.handle_callback(_tap())

    assert [item.id for item in inbox.items] == ["telegram-cb-9100"]


def test_a_tap_whose_item_cannot_be_written_can_be_tapped_again() -> None:
    class _FailingOnceInbox(_RecordingInbox):
        def __init__(self) -> None:
            super().__init__()
            self.failures = 1

        def append(self, item: InboxItem) -> None:
            if self.failures:
                self.failures -= 1
                raise OSError("disk full")
            super().append(item)

    adapter = FakeTelegramAdapter()
    inbox = _FailingOnceInbox()
    gateway = TelegramGateway(
        adapter,
        inbox,
        _index_with_a_question(),
        FixedClock(),
        attachments=MemoryAttachmentStore(),
        confirmations=MemoryPendingConfirmations(_open_question()),
        live_conversations=list,
        owner_user_id=OWNER_USER_ID,
    )

    with pytest.raises(OSError, match="disk full"):
        gateway.handle_callback(_tap())
    gateway.handle_callback(_tap(update_id=9101, callback_id="cb-2"))

    # The failed tap was still answered (no spinner left), and closed nothing.
    assert adapter.answers == [("cb-1", None), ("cb-2", None)]
    assert [item.id for item in inbox.items] == ["telegram-cb-9101"]
    assert len(adapter.edits) == 1


# Topics: the bot's Threaded Mode on, so each request is a thread of the private chat.

_THREAD = 57
_TOPIC = Conversation.telegram_topic(_THREAD, OWNER_CHAT_ID)


def _topic_gateway(
    reply_index: MemoryReplyIndex | None = None,
    attachments: MemoryAttachmentStore | None = None,
    confirmations: MemoryPendingConfirmations | None = None,
) -> tuple[TelegramGateway, FakeTelegramAdapter, _RecordingInbox, MemoryReplyIndex]:
    adapter = FakeTelegramAdapter()
    adapter.topics = True
    gateway, adapter, inbox, reply_index = _gateway(
        reply_index, adapter=adapter, attachments=attachments, confirmations=confirmations
    )
    gateway.read_topic_mode()
    return gateway, adapter, inbox, reply_index


@pytest.mark.parametrize(
    "topics, topics_error, expected_conversation",
    [
        (True, None, _TOPIC),
        (False, None, Conversation.telegram("100", OWNER_CHAT_ID)),
        (
            True,
            TelegramPostError("topic mode failed: NetworkError"),
            Conversation.telegram("100", OWNER_CHAT_ID),
        ),
    ],
    ids=["topics-on", "topics-off", "unreadable-means-off"],
)
def test_a_message_in_a_thread_is_its_topics_request_only_with_topics_on(
    topics: bool, topics_error: TelegramPostError | None, expected_conversation: Conversation
) -> None:
    adapter = FakeTelegramAdapter()
    adapter.topics = topics
    adapter.topics_error = topics_error
    gateway, adapter, inbox, _reply_index = _gateway(adapter=adapter)

    gateway.read_topic_mode()
    gateway.handle_message(_message(thread_id=_THREAD))

    (item,) = inbox.items
    assert item.conversation == expected_conversation
    assert not item.is_thread_reply


@pytest.mark.parametrize(
    "follow_up",
    [
        _message(update_id=9002, message_id=130, text="also the csv"),
        _message(update_id=9002, message_id=130, text="check", reply_to_message_id=_STATUS_MESSAGE),
        _message(update_id=9002, message_id=130, text="and this", reply_to_message_id=77),
        _message(update_id=9002, message_id=130, text="new: something else"),
        _message(update_id=9002, message_id=130, text="/check"),
    ],
    ids=["plain", "swipe-reply-to-pan", "reply-to-unknown", "new-is-passed-on", "menu-command"],
)
def test_every_later_message_in_a_thread_continues_its_request(
    follow_up: IncomingTelegramMessage,
) -> None:
    gateway, _adapter, inbox, reply_index = _topic_gateway()

    gateway.handle_message(_message(thread_id=_THREAD))
    gateway.handle_message(follow_up.model_copy(update={"thread_id": _THREAD}))

    first, later = inbox.items
    assert (first.conversation, first.is_thread_reply) == (_TOPIC, False)
    assert (later.conversation, later.is_thread_reply) == (_TOPIC, True)
    expected_text = "check" if follow_up.text == "/check" else follow_up.text
    assert later.raw_text == expected_text
    assert reply_index.roots()["130"] == _TOPIC.id
    # The chat's latest request pointer is not used with topics.
    assert reply_index.latest == {}


def test_a_message_with_no_thread_is_handled_as_before_with_topics_on() -> None:
    gateway, _adapter, inbox, _reply_index = _topic_gateway(_index_with_a_request())

    gateway.handle_message(_message(message_id=130, text="also the csv"))

    (item,) = inbox.items
    assert item.conversation == Conversation.telegram("100", OWNER_CHAT_ID)
    assert item.is_thread_reply


def test_a_thread_whose_request_is_done_starts_a_new_one_in_the_same_conversation() -> None:
    gateway, _adapter, inbox, reply_index = _topic_gateway()
    gateway.handle_message(_message(thread_id=_THREAD))

    reply_index.forget_latest(_TOPIC)
    gateway.handle_message(
        _message(update_id=9002, message_id=130, text="now the docs", thread_id=_THREAD)
    )

    later = inbox.items[-1]
    assert (later.conversation, later.is_thread_reply) == (_TOPIC, False)


def test_an_attachment_in_a_thread_belongs_to_its_topics_request() -> None:
    attachments = MemoryAttachmentStore()
    gateway, _adapter, inbox, _reply_index = _topic_gateway(attachments=attachments)

    gateway.handle_message(_attachment_message(thread_id=_THREAD))

    (item,) = inbox.items
    assert (item.conversation, item.is_thread_reply) == (_TOPIC, False)
    (path,) = attachments.files
    assert path == ATTACHMENTS_BASE / f"telegram-{_TOPIC.id}" / "photo-100.jpg"


_TOPIC_CREATED = _message(
    kind=TelegramMessageKind.TOPIC_CREATED,
    text=None,
    thread_id=_THREAD,
    topic_name="Fix the export",
)


def test_a_new_thread_records_its_name_and_reaches_nothing() -> None:
    gateway, adapter, inbox, reply_index = _topic_gateway()

    gateway.handle_message(_TOPIC_CREATED)

    assert reply_index.topic_name(_TOPIC) == "Fix the export"
    assert inbox.items == []
    assert adapter.reactions == []
    assert adapter.sent == []
    # The thread's first message is still the first of its request.
    gateway.handle_message(_message(update_id=9002, message_id=101, thread_id=_THREAD))
    (item,) = inbox.items
    assert (item.conversation, item.is_thread_reply) == (_TOPIC, False)


@pytest.mark.parametrize(
    "message",
    [
        _TOPIC_CREATED.model_copy(update={"sender_id": 99}),
        _TOPIC_CREATED.model_copy(update={"chat_type": "group"}),
    ],
    ids=["stranger", "group"],
)
def test_a_new_thread_from_anyone_else_records_nothing(message: IncomingTelegramMessage) -> None:
    gateway, _adapter, inbox, reply_index = _topic_gateway()

    gateway.handle_message(message)

    assert reply_index.topic_names == {}
    assert inbox.items == []


def test_a_new_thread_with_topics_off_records_nothing() -> None:
    gateway, _adapter, inbox, reply_index = _gateway()

    gateway.handle_message(_TOPIC_CREATED)

    assert reply_index.topic_names == {}
    assert inbox.items == []


@pytest.mark.parametrize(
    "message",
    [
        _message(text="help", thread_id=_THREAD),
        _message(text="/new", thread_id=_THREAD),
        _message(kind=TelegramMessageKind.VOICE, text=None, thread_id=_THREAD),
        _attachment_message(
            thread_id=_THREAD,
            attachment=IncomingAttachment(
                file_id="file-abc",
                file_size=TELEGRAM_ATTACHMENT_MAX_BYTES + 1,
                file_name="photo-100.jpg",
            ),
        ),
    ],
    ids=["help", "empty-new", "unsupported-media", "oversize"],
)
def test_the_gateways_own_replies_in_a_thread_go_into_that_thread(
    message: IncomingTelegramMessage,
) -> None:
    gateway, adapter, inbox, _reply_index = _topic_gateway()

    gateway.handle_message(message)

    assert adapter.sent
    assert {(sent.thread_id, sent.reply_to) for sent in adapter.sent} == {(_THREAD, 100)}
    assert inbox.items == []


def test_the_gateways_own_replies_name_no_thread_with_topics_off() -> None:
    gateway, adapter, _inbox, _reply_index = _gateway()

    gateway.handle_message(_message(text="help", thread_id=_THREAD))

    assert {sent.thread_id for sent in adapter.sent} == {None}


def test_a_tap_on_a_question_in_a_thread_reaches_its_topics_request() -> None:
    reply_index = MemoryReplyIndex()
    reply_index.record(_TOPIC, "100", sent_by_pan=False, now=FIXED_NOW)
    reply_index.record(_TOPIC, str(_QUESTION_MESSAGE), sent_by_pan=True, now=FIXED_NOW)
    question = _open_question().model_copy(update={"conversation": _TOPIC})
    gateway, _adapter, inbox, _reply_index = _topic_gateway(
        reply_index, confirmations=MemoryPendingConfirmations(question)
    )

    gateway.handle_callback(_tap())

    (item,) = inbox.items
    assert (item.conversation, item.raw_text, item.is_thread_reply) == (_TOPIC, "2", True)
