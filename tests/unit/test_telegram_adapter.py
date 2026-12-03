from __future__ import annotations

import asyncio
import logging
import sys
import threading
import warnings
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import pytest
from pydantic import SecretStr
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    Chat,
    Document,
    ForumTopicCreated,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Message,
    PhotoSize,
    Update,
    User,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, InvalidToken, NetworkError, RetryAfter
from telegram.ext import CallbackQueryHandler, MessageHandler
from telegram.warnings import PTBDeprecationWarning

import pan.frontend.cli as cli
import pan.frontend.wiring as wiring
from pan.core.errors import TelegramFileTooBigError, TelegramFormatError, TelegramPostError
from pan.core.models import PanConfig, TelegramButton, TelegramCredentials, TelegramKeyboard
from pan.frontend.telegram.adapter import (
    BotApiTelegramAdapter,
    IncomingAttachment,
    IncomingTelegramCallback,
    IncomingTelegramMessage,
    TelegramMessageKind,
    incoming_callback,
    incoming_message,
    message_kind,
)

_FAKE_TOKEN = "000000:fake-telegram-token"


def _flood(seconds: int) -> RetryAfter:
    # Building a RetryAfter reads its deprecated int `retry_after` (python-telegram-bot 22).
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        return RetryAfter(seconds)


_OWNER = User(id=1234, first_name="Owner", is_bot=False)
_PAN_BOT = User(id=4321, first_name="pan", is_bot=True)
_DATE = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)


def _ptb_message(**fields: Any) -> Message:
    defaults: dict[str, Any] = {
        "message_id": 100,
        "date": _DATE,
        "chat": Chat(id=1234, type="private"),
        "from_user": _OWNER,
    }
    return Message(**{**defaults, **fields})


@pytest.mark.parametrize(
    "fields, expected_kind",
    [
        ({"text": "hello"}, TelegramMessageKind.TEXT),
        ({"photo": ()}, TelegramMessageKind.OTHER),
        ({"caption": "look", "photo": (_PAN_BOT,)}, TelegramMessageKind.PHOTO),
        ({"document": object()}, TelegramMessageKind.DOCUMENT),
        ({"audio": object()}, TelegramMessageKind.AUDIO),
        ({"voice": object()}, TelegramMessageKind.VOICE),
        ({"video": object()}, TelegramMessageKind.VIDEO),
        ({"video_note": object()}, TelegramMessageKind.VIDEO),
        ({"sticker": object()}, TelegramMessageKind.STICKER),
        ({"location": object()}, TelegramMessageKind.OTHER),
        (
            {"forum_topic_created": ForumTopicCreated(name="Fix it", icon_color=7322096)},
            TelegramMessageKind.TOPIC_CREATED,
        ),
        ({}, TelegramMessageKind.OTHER),
    ],
    ids=[
        "text",
        "empty-photo",
        "photo-with-caption",
        "document",
        "audio",
        "voice",
        "video",
        "video-note",
        "sticker",
        "location",
        "topic-created",
        "service-message",
    ],
)
def test_message_kind_decides_what_a_message_is(
    fields: dict[str, Any], expected_kind: TelegramMessageKind
) -> None:
    assert message_kind(_ptb_message(**fields)) is expected_kind


@pytest.mark.parametrize(
    "message, expected",
    [
        (
            _ptb_message(text="fix it"),
            IncomingTelegramMessage(
                update_id=7,
                message_id=100,
                chat_id=1234,
                chat_type="private",
                sender_id=1234,
                kind=TelegramMessageKind.TEXT,
                text="fix it",
            ),
        ),
        (
            _ptb_message(
                text="check",
                reply_to_message=_ptb_message(message_id=90, from_user=_PAN_BOT, text="Working"),
            ),
            IncomingTelegramMessage(
                update_id=7,
                message_id=100,
                chat_id=1234,
                chat_type="private",
                sender_id=1234,
                kind=TelegramMessageKind.TEXT,
                text="check",
                reply_to_message_id=90,
            ),
        ),
        (
            _ptb_message(from_user=_PAN_BOT, text="Working"),
            IncomingTelegramMessage(
                update_id=7,
                message_id=100,
                chat_id=1234,
                chat_type="private",
                sender_id=4321,
                sender_is_bot=True,
                sender_is_pan=True,
                kind=TelegramMessageKind.TEXT,
                text="Working",
            ),
        ),
        (
            _ptb_message(text="check", message_thread_id=57, is_topic_message=True),
            IncomingTelegramMessage(
                update_id=7,
                message_id=100,
                chat_id=1234,
                chat_type="private",
                sender_id=1234,
                kind=TelegramMessageKind.TEXT,
                text="check",
                thread_id=57,
            ),
        ),
        (
            _ptb_message(
                message_thread_id=57,
                is_topic_message=True,
                forum_topic_created=ForumTopicCreated(name="Fix it", icon_color=7322096),
            ),
            IncomingTelegramMessage(
                update_id=7,
                message_id=100,
                chat_id=1234,
                chat_type="private",
                sender_id=1234,
                kind=TelegramMessageKind.TOPIC_CREATED,
                thread_id=57,
                topic_name="Fix it",
            ),
        ),
    ],
    ids=["new-message", "reply", "pans-own", "in-a-topic", "topic-created"],
)
def test_incoming_message_carries_what_the_gateway_needs(
    message: Message, expected: IncomingTelegramMessage
) -> None:
    assert incoming_message(Update(update_id=7, message=message), own_bot_id=4321) == expected


def test_an_update_with_no_message_is_not_a_message() -> None:
    assert incoming_message(Update(update_id=7), own_bot_id=4321) is None


def _callback_query(**fields: Any) -> CallbackQuery:
    defaults: dict[str, Any] = {
        "id": "cb-1",
        "from_user": _OWNER,
        "chat_instance": "instance",
        "data": "pan:2",
        "message": _ptb_message(message_id=501, from_user=_PAN_BOT, text="Which session?"),
    }
    return CallbackQuery(**{**defaults, **fields})


_TAP = IncomingTelegramCallback(
    update_id=8,
    callback_id="cb-1",
    sender_id=1234,
    chat_id=1234,
    chat_type="private",
    message_id=501,
    message_text="Which session?",
    data="pan:2",
)


@pytest.mark.parametrize(
    "query, expected",
    [
        (_callback_query(), _TAP),
        (
            _callback_query(
                message=InaccessibleMessage(chat=Chat(id=1234, type="private"), message_id=501)
            ),
            _TAP.model_copy(update={"message_text": None}),
        ),
        (
            _callback_query(message=None, inline_message_id="inline-1"),
            _TAP.model_copy(
                update={
                    "chat_id": None,
                    "chat_type": None,
                    "message_id": None,
                    "message_text": None,
                }
            ),
        ),
        (_callback_query(data=None), _TAP.model_copy(update={"data": None})),
    ],
    ids=["tap", "message-too-old-to-read", "no-message", "no-data"],
)
def test_incoming_callback_carries_what_the_gateway_needs(
    query: CallbackQuery, expected: IncomingTelegramCallback
) -> None:
    assert incoming_callback(Update(update_id=8, callback_query=query)) == expected


def test_an_update_with_no_callback_is_not_a_tap() -> None:
    assert incoming_callback(Update(update_id=8, message=_ptb_message(text="hi"))) is None


class _SentMessage:
    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class _FakeFile:
    # A telegram.File: its download writes the bytes, or fails like a network error whose
    # text holds the file URL (and so the token).
    def __init__(self, error: Exception | None) -> None:
        self._error = error

    async def download_to_drive(self, custom_path: Path) -> Path:
        if self._error is not None:
            raise self._error
        custom_path.write_bytes(b"image bytes")
        return custom_path


class _FakeBot:
    # Stands in for telegram.Bot: an async context manager whose methods record their calls
    # and raise the errors queued in `errors` (one per call, then succeed).
    instances: list[_FakeBot]

    def __init__(
        self, token: str, calls: list[tuple[str, dict[str, Any]]], errors: list[Exception]
    ) -> None:
        self.token = token
        self._calls = calls
        self._errors = errors
        self.download_error: Exception | None = None
        self.topics: bool | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def _call(self, name: str, arguments: dict[str, Any]) -> None:
        self._calls.append((name, arguments))
        if self._errors:
            raise self._errors.pop(0)

    async def send_message(self, **arguments: Any) -> _SentMessage:
        self._call("send_message", arguments)
        return _SentMessage(555)

    async def edit_message_text(self, **arguments: Any) -> None:
        self._call("edit_message_text", arguments)

    async def edit_message_reply_markup(self, **arguments: Any) -> None:
        self._call("edit_message_reply_markup", arguments)

    async def answer_callback_query(self, **arguments: Any) -> None:
        self._call("answer_callback_query", arguments)

    async def set_message_reaction(self, **arguments: Any) -> None:
        self._call("set_message_reaction", arguments)

    async def set_my_commands(self, **arguments: Any) -> bool:
        self._call("set_my_commands", arguments)
        return True

    async def set_chat_menu_button(self, **arguments: Any) -> bool:
        self._call("set_chat_menu_button", arguments)
        return True

    async def get_me(self) -> User:
        self._call("get_me", {})
        return User(id=4321, first_name="pan", is_bot=True, has_topics_enabled=self.topics)

    async def edit_forum_topic(self, **arguments: Any) -> bool:
        self._call("edit_forum_topic", arguments)
        return True

    async def get_file(self, file_id: str) -> _FakeFile:
        self._call("get_file", {"file_id": file_id})
        return _FakeFile(self.download_error)

    async def get_updates(self, **arguments: Any) -> tuple[Update, ...]:
        self._call("get_updates", arguments)
        return (
            Update(update_id=1, message=_ptb_message(text="hi")),
            Update(update_id=2, message=_ptb_message(text="again")),
            Update(
                update_id=3,
                message=_ptb_message(from_user=User(id=99, first_name="x", is_bot=False), text="x"),
            ),
            Update(update_id=4),
        )


def _adapter(
    errors: list[Exception] | None = None,
) -> tuple[BotApiTelegramAdapter, list[tuple[str, dict[str, Any]]], list[float]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    sleeps: list[float] = []
    queued = errors if errors is not None else []
    adapter = BotApiTelegramAdapter(
        TelegramCredentials(bot_token=SecretStr(_FAKE_TOKEN)),
        bot_factory=lambda token: _FakeBot(token, calls, queued),
        sleep=sleeps.append,
    )
    return adapter, calls, sleeps


def test_send_message_replies_to_the_root_even_if_it_is_gone_and_returns_the_id() -> None:
    adapter, calls, _sleeps = _adapter()

    message_id = adapter.send_message(1234, "Not sent.", reply_to=100)

    assert message_id == 555
    ((name, arguments),) = calls
    assert name == "send_message"
    assert (arguments["chat_id"], arguments["text"]) == (1234, "Not sent.")
    assert arguments["reply_parameters"].message_id == 100
    assert arguments["reply_parameters"].allow_sending_without_reply is True
    assert arguments["parse_mode"] is None


def test_send_message_as_html_sends_it_with_the_html_parse_mode() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.send_message(1234, "<b>Sent.</b>", reply_to=100, html=True)

    ((_name, arguments),) = calls
    assert (arguments["text"], arguments["parse_mode"]) == ("<b>Sent.</b>", ParseMode.HTML)


@pytest.mark.parametrize(
    "refusal",
    [
        'Can\'t parse entities: unsupported start tag "x" at byte offset 3',
        'Can\'t find end tag corresponding to start tag "b"',
        "Message is too long",
        "Text must be non-empty",
        "Some new wording Telegram may use",
    ],
    ids=["parse-entities", "end-tag", "too-long", "empty", "any-other"],
)
def test_a_refused_html_send_raises_a_format_error_naming_only_its_type(refusal: str) -> None:
    adapter, _calls, _sleeps = _adapter([BadRequest(refusal)])

    with pytest.raises(TelegramFormatError) as raised:
        adapter.send_message(1234, "<b>x", html=True)

    assert str(raised.value) == "send failed: formatting refused (BadRequest)"


def test_a_refused_plain_send_is_a_plain_post_error() -> None:
    adapter, _calls, _sleeps = _adapter([BadRequest("Can't parse entities: unsupported start tag")])

    with pytest.raises(TelegramPostError) as raised:
        adapter.send_message(1234, "x", html=False)

    assert not isinstance(raised.value, TelegramFormatError)
    assert str(raised.value) == "send failed: BadRequest"


def test_send_message_with_a_keyboard_puts_its_buttons_under_the_message() -> None:
    adapter, calls, _sleeps = _adapter()
    keyboard = TelegramKeyboard(
        buttons=[
            TelegramButton(label="1", data="pan:1"),
            TelegramButton(label="None", data="pan:none"),
        ]
    )

    adapter.send_message(1234, "Which session?", reply_to=100, keyboard=keyboard)

    ((_name, arguments),) = calls
    assert arguments["reply_markup"] == InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("1", callback_data="pan:1"),
                InlineKeyboardButton("None", callback_data="pan:none"),
            ]
        ]
    )


def test_send_message_in_a_thread_sends_it_into_that_thread() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.send_message(1234, "Working", thread_id=57)

    ((_name, arguments),) = calls
    assert arguments["message_thread_id"] == 57
    assert arguments["reply_parameters"] is None


def test_send_message_outside_a_thread_names_no_thread() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.send_message(1234, "Working", reply_to=100)

    ((_name, arguments),) = calls
    assert arguments["message_thread_id"] is None


@pytest.mark.parametrize(
    "has_topics_enabled, expected", [(True, True), (False, False), (None, False)]
)
def test_topics_enabled_reads_the_bots_threaded_mode(
    has_topics_enabled: bool | None, expected: bool
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    bot = _FakeBot(_FAKE_TOKEN, calls, [])
    bot.topics = has_topics_enabled
    adapter = BotApiTelegramAdapter(
        TelegramCredentials(bot_token=SecretStr(_FAKE_TOKEN)), bot_factory=lambda _token: bot
    )

    assert adapter.topics_enabled() is expected
    assert calls == [("get_me", {})]


def test_a_failed_topic_mode_read_names_only_its_error_type() -> None:
    adapter, _calls, _sleeps = _adapter([NetworkError(f"failed with {_FAKE_TOKEN}")])

    with pytest.raises(TelegramPostError) as raised:
        adapter.topics_enabled()

    assert str(raised.value) == "topic mode failed: NetworkError"


def test_rename_topic_edits_the_threads_name() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.rename_topic(1234, 57, "Done: Fix it")

    assert calls == [
        ("edit_forum_topic", {"chat_id": 1234, "message_thread_id": 57, "name": "Done: Fix it"})
    ]


def test_a_rename_that_changes_nothing_counts_as_done() -> None:
    adapter, calls, _sleeps = _adapter([BadRequest("Topic_not_modified")])

    adapter.rename_topic(1234, 57, "Done: Fix it")

    assert [name for name, _arguments in calls] == ["edit_forum_topic"]


def test_a_failed_rename_names_only_its_error_type() -> None:
    adapter, _calls, _sleeps = _adapter([BadRequest("Topic_id_invalid")])

    with pytest.raises(TelegramPostError) as raised:
        adapter.rename_topic(1234, 57, "Done: Fix it")

    assert str(raised.value) == "rename failed: BadRequest"


def test_send_message_without_a_keyboard_sends_no_buttons() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.send_message(1234, "Not sent.")

    ((_name, arguments),) = calls
    assert arguments.get("reply_markup") is None


def test_remove_keyboard_takes_the_buttons_away_and_none_left_counts_as_done() -> None:
    adapter, calls, _sleeps = _adapter([BadRequest("Message is not modified: same markup")])

    adapter.remove_keyboard(1234, 501)

    assert calls == [
        ("edit_message_reply_markup", {"chat_id": 1234, "message_id": 501, "reply_markup": None})
    ]


@pytest.mark.parametrize(
    "toast, expected_arguments",
    [
        (None, {"callback_query_id": "cb-1", "text": None}),
        (
            "This question has closed.",
            {"callback_query_id": "cb-1", "text": "This question has closed."},
        ),
    ],
    ids=["plain", "toast"],
)
def test_answer_callback_answers_the_tap(
    toast: str | None, expected_arguments: dict[str, Any]
) -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.answer_callback("cb-1", toast)

    assert calls == [("answer_callback_query", expected_arguments)]


@pytest.mark.parametrize(
    "action, call",
    [
        ("answer", lambda adapter: adapter.answer_callback("cb-1")),
        ("edit", lambda adapter: adapter.remove_keyboard(1234, 501)),
    ],
    ids=["answer", "remove-keyboard"],
)
def test_a_failed_tap_call_names_only_its_error_type(action: str, call: Any) -> None:
    adapter, _calls, _sleeps = _adapter([BadRequest("Query is too old")])

    with pytest.raises(TelegramPostError) as raised:
        call(adapter)

    assert str(raised.value) == f"{action} failed: BadRequest"


def test_add_reaction_puts_the_eyes_on_the_message() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.add_reaction(1234, 100)

    assert calls == [
        ("set_message_reaction", {"chat_id": 1234, "message_id": 100, "reaction": "\N{EYES}"})
    ]


def test_set_chat_commands_sets_the_commands_for_that_chat_only() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.set_chat_commands(1234, [("check", "Where it has got to"), ("done", "Close it")])

    ((name, arguments),) = calls
    assert name == "set_my_commands"
    assert arguments["commands"] == [
        BotCommand("check", "Where it has got to"),
        BotCommand("done", "Close it"),
    ]
    assert arguments["scope"] == BotCommandScopeChat(chat_id=1234)


def test_show_commands_menu_sets_the_chats_menu_button_to_the_commands() -> None:
    adapter, calls, _sleeps = _adapter()

    adapter.show_commands_menu(1234)

    assert calls == [
        ("set_chat_menu_button", {"chat_id": 1234, "menu_button": MenuButtonCommands()})
    ]


@pytest.mark.parametrize(
    "set_up, expected_action",
    [
        (lambda adapter: adapter.set_chat_commands(1234, [("check", "Check")]), "commands"),
        (lambda adapter: adapter.show_commands_menu(1234), "menu button"),
    ],
    ids=["commands", "menu-button"],
)
def test_a_failed_command_menu_call_names_only_its_error_type(
    set_up: Any, expected_action: str
) -> None:
    adapter, _calls, _sleeps = _adapter([NetworkError(f"failed with {_FAKE_TOKEN}")])

    with pytest.raises(TelegramPostError) as raised:
        set_up(adapter)

    assert str(raised.value) == f"{expected_action} failed: NetworkError"


def test_an_edit_that_changes_nothing_counts_as_done() -> None:
    adapter, calls, _sleeps = _adapter([BadRequest("Message is not modified: same content")])

    adapter.edit_message(1234, 500, "Working")

    assert [name for name, _arguments in calls] == ["edit_message_text"]


@pytest.mark.parametrize(
    "error",
    [
        BadRequest("Message to edit not found"),
        NetworkError("connection reset"),
        InvalidToken(f"The token `{_FAKE_TOKEN}` was rejected by the server."),
    ],
    ids=["bad-request", "network", "invalid-token"],
)
def test_a_failure_raises_telegram_post_error_without_its_text(error: Exception) -> None:
    adapter, _calls, _sleeps = _adapter([error])

    with pytest.raises(TelegramPostError) as raised:
        adapter.edit_message(1234, 500, "Working")

    assert str(raised.value) == f"edit failed: {type(error).__name__}"
    assert _FAKE_TOKEN not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


def test_a_short_flood_wait_is_waited_once_then_retried() -> None:
    adapter, calls, sleeps = _adapter([_flood(2)])

    assert adapter.send_message(1234, "Not sent.") == 555
    assert sleeps == [2.0]
    assert [name for name, _arguments in calls] == ["send_message", "send_message"]


@pytest.mark.parametrize(
    "errors",
    [[_flood(60)], [_flood(2), _flood(2)]],
    ids=["long-wait", "fails-again"],
)
def test_a_long_or_repeated_flood_wait_fails(errors: list[Exception]) -> None:
    adapter, _calls, sleeps = _adapter(errors)

    with pytest.raises(TelegramPostError):
        adapter.send_message(1234, "Not sent.")

    assert len(sleeps) <= 1


def test_recent_sender_ids_lists_each_sender_once_without_confirming_updates() -> None:
    adapter, calls, _sleeps = _adapter()

    assert adapter.recent_sender_ids() == [99, 1234]
    ((name, arguments),) = calls
    assert name == "get_updates"
    assert "offset" not in arguments


def test_building_the_adapter_quiets_the_loggers_that_print_the_token() -> None:
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    logging.getLogger("telegram").setLevel(logging.DEBUG)

    _adapter()

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("telegram").level == logging.WARNING


def test_a_shared_bot_serves_every_call_on_its_own_loop_without_a_new_bot() -> None:
    # The gateway shares its polling bot: calls from the handler's thread run on the polling
    # loop with that one initialized bot, never opening another.
    calls: list[tuple[str, dict[str, Any]]] = []
    shared_bot = _FakeBot(_FAKE_TOKEN, calls, [])
    opened: list[str] = []
    adapter = BotApiTelegramAdapter(
        TelegramCredentials(bot_token=SecretStr(_FAKE_TOKEN)),
        bot_factory=lambda token: opened.append(token) or _FakeBot(token, calls, []),
    )
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    try:
        adapter.share_bot(shared_bot, loop)
        message_id = adapter.send_message(1234, "Not sent.", reply_to=100)
        adapter.add_reaction(1234, 100)
        adapter.edit_message(1234, 500, "Working")
        adapter.stop_sharing_bot()
        adapter.add_reaction(1234, 101)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join()
        loop.close()

    assert message_id == 555
    assert [name for name, _arguments in calls] == [
        "send_message",
        "set_message_reaction",
        "edit_message_text",
        "set_message_reaction",
    ]
    assert opened == [_FAKE_TOKEN]


def test_incoming_message_carries_the_largest_photo_and_its_caption() -> None:
    small = PhotoSize(file_id="small", file_unique_id="s", width=90, height=90, file_size=1_000)
    large = PhotoSize(file_id="large", file_unique_id="l", width=1280, height=960, file_size=90_000)
    update = Update(update_id=7, message=_ptb_message(photo=(small, large), caption="see this"))

    incoming = incoming_message(update, own_bot_id=4321)

    assert incoming is not None
    assert incoming.kind is TelegramMessageKind.PHOTO
    assert incoming.caption == "see this"
    assert incoming.attachment == IncomingAttachment(
        file_id="large", file_size=90_000, file_name="photo-100.jpg"
    )


@pytest.mark.parametrize(
    "file_name, expected_name",
    [("crash log.txt", "crash log.txt"), (None, "file-100")],
    ids=["named", "unnamed"],
)
def test_incoming_message_carries_a_document_and_its_name(
    file_name: str | None, expected_name: str
) -> None:
    document = Document(file_id="doc", file_unique_id="d", file_name=file_name, file_size=5_000)
    update = Update(update_id=7, message=_ptb_message(document=document))

    incoming = incoming_message(update, own_bot_id=4321)

    assert incoming is not None
    assert incoming.attachment == IncomingAttachment(
        file_id="doc", file_size=5_000, file_name=expected_name
    )


def test_download_file_fetches_the_file_into_the_destination(tmp_path: Path) -> None:
    adapter, calls, _sleeps = _adapter()
    destination = tmp_path / "photo-100.jpg"

    adapter.download_file("file-abc", destination)

    assert destination.read_bytes() == b"image bytes"
    assert calls == [("get_file", {"file_id": "file-abc"})]


@pytest.mark.parametrize(
    "error",
    [
        NetworkError(f"https://api.telegram.org/file/bot{_FAKE_TOKEN}/photos/x.jpg timed out"),
        OSError(f"cannot write https://api.telegram.org/file/bot{_FAKE_TOKEN}/x"),
        RuntimeError(f"event loop closed while fetching bot{_FAKE_TOKEN}"),
        asyncio.CancelledError(f"cancelled bot{_FAKE_TOKEN}"),
        TimeoutError(f"timed out bot{_FAKE_TOKEN}"),
        ValueError(f"bad response bot{_FAKE_TOKEN}"),
    ],
    ids=["network", "disk", "runtime", "cancelled", "timeout", "other"],
)
def test_a_failed_download_names_only_its_error_type(tmp_path: Path, error: Exception) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def failing_bot(token: str) -> _FakeBot:
        bot = _FakeBot(token, calls, [])
        bot.download_error = error
        return bot

    adapter = BotApiTelegramAdapter(
        TelegramCredentials(bot_token=SecretStr(_FAKE_TOKEN)), bot_factory=failing_bot
    )

    with pytest.raises(TelegramPostError) as raised:
        adapter.download_file("file-abc", tmp_path / "x.jpg")

    assert str(raised.value) == f"download failed: {type(error).__name__}"
    assert _FAKE_TOKEN not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


def test_a_file_too_big_for_getfile_is_its_own_error(tmp_path: Path) -> None:
    adapter, _calls, _sleeps = _adapter([BadRequest("File is too big")])

    with pytest.raises(TelegramFileTooBigError) as raised:
        adapter.download_file("file-abc", tmp_path / "x.jpg")

    assert str(raised.value) == "download failed: file is too big"


class _RecordingApplication:
    # Stands in for telegram.ext.Application: records its handlers and how polling started.
    def __init__(self) -> None:
        self.handlers: list[object] = []
        self.polling_arguments: dict[str, object] = {}

    def add_handler(self, handler: object) -> None:
        self.handlers.append(handler)

    def add_error_handler(self, _callback: object) -> None:
        return None

    def run_polling(self, **arguments: object) -> None:
        self.polling_arguments = arguments


def test_polling_takes_messages_and_button_taps() -> None:
    application = _RecordingApplication()
    adapter = BotApiTelegramAdapter(
        TelegramCredentials(bot_token=SecretStr(_FAKE_TOKEN)),
        application_factory=lambda token, **_hooks: application,
    )

    adapter.run_polling(lambda _message: None, lambda _callback: None)

    assert [type(handler) for handler in application.handlers] == [
        MessageHandler,
        CallbackQueryHandler,
    ]
    assert application.polling_arguments["allowed_updates"] == [
        Update.MESSAGE,
        Update.CALLBACK_QUERY,
    ]
    assert application.polling_arguments["drop_pending_updates"] is False


# Shaped like a bot token (digits, a colon, 35 characters) but not a real one.
_TOKEN_LIKE = "123456789:AAFakeFakeFakeFakeFakeFakeFakeFake1"


class _FailingApplication:
    # Stands in for telegram.ext.Application: polling fails as an invalid token does.
    def __init__(self, error: Exception) -> None:
        self._error = error

    def add_handler(self, _handler: object) -> None:
        return None

    def add_error_handler(self, _callback: object) -> None:
        return None

    def run_polling(self, **_arguments: object) -> None:
        raise self._error


@pytest.mark.parametrize(
    "error",
    [
        InvalidToken(f"The token `{_TOKEN_LIKE}` was rejected by the server."),
        NetworkError(f"https://api.telegram.org/bot{_TOKEN_LIKE}/getUpdates failed"),
    ],
    ids=["invalid-token", "network"],
)
def test_a_polling_failure_never_carries_the_token(
    error: Exception, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    adapter = BotApiTelegramAdapter(
        TelegramCredentials(bot_token=SecretStr(_TOKEN_LIKE)),
        application_factory=lambda token, **_hooks: _FailingApplication(error),
    )

    with pytest.raises(TelegramPostError) as raised:
        adapter.run_polling(lambda _message: None, lambda _callback: None)

    assert str(raised.value) == f"polling failed: {type(error).__name__}"
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
    captured = capsys.readouterr()
    assert _TOKEN_LIKE not in caplog.text + captured.out + captured.err


def test_the_vendor_loggers_never_print_a_token(capsys: pytest.CaptureFixture[str]) -> None:
    BotApiTelegramAdapter(TelegramCredentials(bot_token=SecretStr(_TOKEN_LIKE)))
    failure = NetworkError(f"https://api.telegram.org/bot{_TOKEN_LIKE}/getUpdates failed")
    logging.getLogger("telegram.ext.Updater").error(
        f"error while getting updates from bot{_TOKEN_LIKE}",
        exc_info=(type(failure), failure, None),
    )
    logging.getLogger("httpx").warning(
        f"HTTP Request: POST https://api.telegram.org/bot{_TOKEN_LIKE}"
    )

    printed = capsys.readouterr().err
    assert "error while getting updates" in printed
    assert "HTTP Request" in printed
    assert _TOKEN_LIKE not in printed
    assert "123456789:" not in printed


class _RejectedTokenApplication:
    def add_handler(self, _handler: object) -> None:
        return None

    def add_error_handler(self, _callback: object) -> None:
        return None

    def run_polling(self, **_arguments: object) -> None:
        raise InvalidToken(f"The token `{_TOKEN_LIKE}` was rejected by the server.")


def test_a_rejected_token_exits_44_without_printing_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = PanConfig.model_validate(
        {
            "orchestrator": {"cwd": str(tmp_path / "pan"), "worktree_base": str(tmp_path / "wt")},
            "paths": {
                "inbox": str(tmp_path / "inbox"),
                "threads": str(tmp_path / "threads.json"),
                "credentials": str(tmp_path / "creds.json"),
            },
            "telegram": {"owner_user_id": 1234},
        }
    )
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    monkeypatch.setattr(
        wiring,
        "build_telegram_adapter",
        lambda config: BotApiTelegramAdapter(
            TelegramCredentials(bot_token=SecretStr(_TOKEN_LIKE)),
            application_factory=lambda token, **_hooks: _RejectedTokenApplication(),
        ),
    )

    monkeypatch.setattr(sys, "argv", ["pan", "telegram-gateway"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 44

    captured = capsys.readouterr()
    assert "polling failed: InvalidToken" in captured.err
    assert _TOKEN_LIKE not in captured.out + captured.err
