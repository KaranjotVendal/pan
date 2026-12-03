from __future__ import annotations

import asyncio
import logging
import re
import sys
import time
import warnings
from collections.abc import Callable, Coroutine, Sequence
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel
from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Message,
    ReplyParameters,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBDeprecationWarning

from pan.core.errors import TelegramFileTooBigError, TelegramFormatError, TelegramPostError
from pan.core.models import TelegramCredentials, TelegramKeyboard
from pan.utils.config import TELEGRAM_RETRY_AFTER_MAX_SECONDS
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# The only module that uses python-telegram-bot's Bot API client (ruff TID251 bans `telegram`
# everywhere else but frontend/telegram, see decisions/0005-telegram.md). Vendor types stop
# here: the gateway gets an IncomingTelegramMessage or IncomingTelegramCallback, and the
# reporter talks to the TelegramAdapter seam (core.seams).

# pan's acknowledgement on a message it accepted, as Slack's :eyes:.
_EYES = "\N{EYES}"
# getFile's answer for a file over the Bot API's download limit (its size was not declared).
_FILE_TOO_BIG = "file is too big"
# Telegram's answer to an edit that would change nothing (the status message already says it,
# or the buttons are already gone), and to a thread renamed to the name it has.
_NOT_MODIFIED = "message is not modified"
_TOPIC_NOT_MODIFIED = "topic_not_modified"
# Bot API request URLs carry the bot token, and httpx logs each request at INFO; these
# libraries' loggers are kept at WARNING so no URL is ever logged.
_TOKEN_LEAKING_LOGGERS = ("httpx", "telegram")


# A bot token's shape (the bot's numeric id, a colon, a secret), wherever a library prints one.
_TOKEN_SHAPE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")
_REDACTED_TOKEN = "<redacted token>"


class _TokenRedactingFormatter(logging.Formatter):
    # A library's record, traceback included, with every token cut out: the known one and any
    # string shaped like one.
    def __init__(self) -> None:
        super().__init__("%(levelname)s | %(message)s | %(asctime)s | %(name)s")
        self.secrets: set[str] = set()

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self.secrets:
            text = text.replace(secret, _REDACTED_TOKEN)
        return _TOKEN_SHAPE.sub(_REDACTED_TOKEN, text)


class _StderrHandler(logging.StreamHandler):
    # Writes to the stderr of the moment (launchd's telegram.err.log), looked up at each record.
    def emit(self, record: logging.LogRecord) -> None:
        self.setStream(sys.stderr)
        super().emit(record)


_REDACTING_FORMATTER = _TokenRedactingFormatter()


def quiet_vendor_loggers(token: str | None = None) -> None:
    # The libraries' loggers at WARNING, each printing to stderr through the redacting
    # formatter only (not propagated to any other handler), so no token reaches a log.
    if token:
        _REDACTING_FORMATTER.secrets.add(token)
    for name in _TOKEN_LEAKING_LOGGERS:
        vendor_logger = logging.getLogger(name)
        vendor_logger.setLevel(logging.WARNING)
        vendor_logger.propagate = False
        if not any(isinstance(handler, _StderrHandler) for handler in vendor_logger.handlers):
            handler = _StderrHandler()
            handler.setFormatter(_REDACTING_FORMATTER)
            vendor_logger.addHandler(handler)


class TelegramMessageKind(StrEnum):
    # What a message holds, decided by message_kind alone. TEXT, PHOTO and DOCUMENT reach pan;
    # VOICE, AUDIO, VIDEO and STICKER get one reply saying they are not supported yet;
    # TOPIC_CREATED (a new thread of the chat, Threaded Mode) only names its thread; OTHER (a
    # location, a poll, any other service message) is dropped.
    TEXT = "text"
    PHOTO = "photo"
    DOCUMENT = "document"
    VOICE = "voice"
    AUDIO = "audio"
    VIDEO = "video"
    STICKER = "sticker"
    TOPIC_CREATED = "topic_created"
    OTHER = "other"


class IncomingAttachment(BaseModel, frozen=True):
    # A photo (its largest size) or document the message carries: the Bot API's file id, its
    # size when Telegram says it, and the name to save it under (the document's own name, or
    # photo-<message id>.jpg; the AttachmentStore makes it safe).
    file_id: str
    file_size: int | None = None
    file_name: str


class IncomingTelegramMessage(BaseModel, frozen=True):
    # One message the gateway was sent, with no vendor type left in it. `sender_id` is None for
    # a message with no sender (a channel post); `sender_is_pan` marks pan's own bot, and
    # `bot_username` is that bot's username (a person may type "@<it>" before a request).
    # `thread_id` is the thread of the chat the message is in (Threaded Mode), and
    # `topic_name` the new thread's name on a TOPIC_CREATED message.
    update_id: int
    message_id: int
    chat_id: int
    chat_type: str
    sender_id: int | None
    sender_is_bot: bool = False
    sender_is_pan: bool = False
    kind: TelegramMessageKind
    text: str | None = None
    reply_to_message_id: int | None = None
    bot_username: str | None = None
    caption: str | None = None
    attachment: IncomingAttachment | None = None
    thread_id: int | None = None
    topic_name: str | None = None


def message_kind(message: Message) -> TelegramMessageKind:
    # The one place that decides what a message is.
    if message.text is not None:
        return TelegramMessageKind.TEXT
    if message.photo:
        return TelegramMessageKind.PHOTO
    if message.document:
        return TelegramMessageKind.DOCUMENT
    if message.voice:
        return TelegramMessageKind.VOICE
    if message.audio:
        return TelegramMessageKind.AUDIO
    if message.video or message.video_note:
        return TelegramMessageKind.VIDEO
    if message.sticker:
        return TelegramMessageKind.STICKER
    if message.forum_topic_created is not None:
        return TelegramMessageKind.TOPIC_CREATED
    return TelegramMessageKind.OTHER


def incoming_attachment(message: Message) -> IncomingAttachment | None:
    # The photo's largest size, or the document; None for any other message.
    if message.photo:
        largest = max(
            message.photo, key=lambda size: (size.file_size or 0, size.width * size.height)
        )
        return IncomingAttachment(
            file_id=largest.file_id,
            file_size=largest.file_size,
            file_name=f"photo-{message.message_id}.jpg",
        )
    if message.document:
        document = message.document
        return IncomingAttachment(
            file_id=document.file_id,
            file_size=document.file_size,
            file_name=document.file_name or f"file-{message.message_id}",
        )
    return None


def incoming_message(
    update: Update, *, own_bot_id: int, own_bot_username: str | None = None
) -> IncomingTelegramMessage | None:
    # None for an update that is not a new message.
    message = update.message
    if message is None:
        return None
    sender = message.from_user
    replied_to = message.reply_to_message
    topic_created = message.forum_topic_created
    return IncomingTelegramMessage(
        update_id=update.update_id,
        message_id=message.message_id,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        sender_id=sender.id if sender is not None else None,
        sender_is_bot=sender.is_bot if sender is not None else False,
        sender_is_pan=sender is not None and sender.id == own_bot_id,
        kind=message_kind(message),
        text=message.text,
        reply_to_message_id=replied_to.message_id if replied_to is not None else None,
        bot_username=own_bot_username,
        caption=message.caption,
        attachment=incoming_attachment(message),
        thread_id=message.message_thread_id,
        topic_name=topic_created.name if topic_created is not None else None,
    )


class IncomingTelegramCallback(BaseModel, frozen=True):
    # One tap on a button under a message pan sent, with no vendor type left in it. The chat,
    # message and its text come from the tapped message: all None when Telegram gives none (a
    # button on an inline message), and only the text None when the message is too old for
    # Telegram to give it. `data` is the button's callback data, None when it has none.
    update_id: int
    callback_id: str
    sender_id: int
    chat_id: int | None = None
    chat_type: str | None = None
    message_id: int | None = None
    message_text: str | None = None
    data: str | None = None


def incoming_callback(update: Update) -> IncomingTelegramCallback | None:
    # None for an update that is not a button tap.
    query = update.callback_query
    if query is None:
        return None
    tapped = query.message
    return IncomingTelegramCallback(
        update_id=update.update_id,
        callback_id=query.id,
        sender_id=query.from_user.id,
        chat_id=tapped.chat.id if tapped is not None else None,
        chat_type=tapped.chat.type if tapped is not None else None,
        message_id=tapped.message_id if tapped is not None else None,
        message_text=tapped.text if isinstance(tapped, Message) else None,
        data=query.data,
    )


def _inline_markup(keyboard: TelegramKeyboard | None) -> InlineKeyboardMarkup | None:
    # pan's keyboard as the Bot API's, one row; the only place InlineKeyboardMarkup is built.
    if keyboard is None:
        return None
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(button.label, callback_data=button.data)
                for button in keyboard.buttons
            ]
        ]
    )


def _wait_seconds(flood_error: RetryAfter) -> float:
    # python-telegram-bot 22 warns that `retry_after` becomes a timedelta; read either shape.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", PTBDeprecationWarning)
        retry_after = flood_error.retry_after
    return retry_after.total_seconds() if isinstance(retry_after, timedelta) else float(retry_after)


class ApplicationFactory(Protocol):
    # Builds the polling application for a token, with the hooks run when it starts and stops.
    def __call__(
        self,
        token: str,
        *,
        post_init: Callable[[Application], Coroutine[Any, Any, None]],
        post_stop: Callable[[Application], Coroutine[Any, Any, None]],
    ) -> Application: ...


def _polling_application(
    token: str,
    *,
    post_init: Callable[[Application], Coroutine[Any, Any, None]],
    post_stop: Callable[[Application], Coroutine[Any, Any, None]],
) -> Application:  # pragma: no cover - builds the live application
    return Application.builder().token(token).post_init(post_init).post_stop(post_stop).build()


class BotApiTelegramAdapter:
    # The TelegramAdapter seam over the Bot API, plus the gateway's long polling and the one
    # read `pan telegram whoami` makes. A one-off CLI call opens the bot for that call alone
    # (the CLI is synchronous and short-lived); while the gateway polls, every call runs on the
    # polling loop with its one initialized bot (share_bot). A failure raises TelegramPostError naming only the error's
    # type: a Bot API error's text can hold the token. Telegram's flood control is waited out
    # once when the wait is short (TELEGRAM_RETRY_AFTER_MAX_SECONDS).
    def __init__(
        self,
        credentials: TelegramCredentials,
        *,
        bot_factory: Callable[[str], Bot] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        application_factory: ApplicationFactory | None = None,
    ) -> None:
        quiet_vendor_loggers(credentials.bot_token.get_secret_value())
        self._application_factory: ApplicationFactory = (
            application_factory if application_factory is not None else _polling_application
        )
        self._token = credentials.bot_token
        self._bot_factory: Callable[[str], Bot] = bot_factory if bot_factory is not None else Bot
        self._sleep = sleep
        self._shared_bot: tuple[Bot, asyncio.AbstractEventLoop] | None = None

    def share_bot(self, bot: Bot, loop: asyncio.AbstractEventLoop) -> None:
        # From now on every call uses `bot`, already initialized, on `loop` (the gateway's
        # polling loop); calls are made from other threads (the gateway's handler thread).
        self._shared_bot = (bot, loop)

    def stop_sharing_bot(self) -> None:
        self._shared_bot = None

    def _run[Result](self, operation: Callable[[Bot], Coroutine[Any, Any, Result]]) -> Result:
        if self._shared_bot is not None:
            bot, loop = self._shared_bot
            return asyncio.run_coroutine_threadsafe(operation(bot), loop).result()

        async def with_bot() -> Result:
            # The single Bot construction point for posting; the only place outside
            # credentials.py and the Slack gateway that reads a token's secret value.
            async with self._bot_factory(self._token.get_secret_value()) as bot:
                return await operation(bot)

        return asyncio.run(with_bot())

    def _call[Result](
        self, action: str, operation: Callable[[Bot], Coroutine[Any, Any, Result]]
    ) -> Result:
        try:
            return self._run(operation)
        except RetryAfter as e:
            wait_seconds = _wait_seconds(e)
            if wait_seconds > TELEGRAM_RETRY_AFTER_MAX_SECONDS:
                raise TelegramPostError(
                    f"{action} failed: flood control asks to wait {wait_seconds:.0f}s"
                ) from None
            logger.warning(f"telegram flood control, waiting {wait_seconds:.0f}s once")
            self._sleep(wait_seconds)
        except TelegramError as e:
            raise TelegramPostError(f"{action} failed: {type(e).__name__}") from None
        try:
            return self._run(operation)
        except TelegramError as e:
            raise TelegramPostError(f"{action} failed: {type(e).__name__}") from None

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
        reply_parameters = (
            ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
            if reply_to is not None
            else None
        )
        reply_markup = _inline_markup(keyboard)

        async def send(bot: Bot) -> int:
            try:
                sent = await bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML if html else None,
                    reply_parameters=reply_parameters,
                    reply_markup=reply_markup,
                    message_thread_id=thread_id,
                )
            except BadRequest as e:
                # Any refusal of an HTML send (markup it cannot parse, a length or emptiness
                # counted after parsing, or wording Telegram may change) is a
                # TelegramFormatError, so the reporter resends the part as plain text and the
                # answer is never lost; a plain send that is refused fails as before.
                if html:
                    raise TelegramFormatError(
                        f"send failed: formatting refused ({type(e).__name__})"
                    ) from None
                raise
            return sent.message_id

        return self._call("send", send)

    def topics_enabled(self) -> bool:
        async def read_me(bot: Bot) -> bool:
            me = await bot.get_me()
            return bool(me.has_topics_enabled)

        return self._call("topic mode", read_me)

    def rename_topic(self, chat_id: int, thread_id: int, name: str) -> None:
        async def rename(bot: Bot) -> None:
            try:
                await bot.edit_forum_topic(chat_id=chat_id, message_thread_id=thread_id, name=name)
            except BadRequest as e:
                if _TOPIC_NOT_MODIFIED not in str(e).lower():
                    raise

        self._call("rename", rename)

    def edit_message(self, chat_id: int, message_id: int, text: str) -> None:
        async def edit(bot: Bot) -> None:
            try:
                await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
            except BadRequest as e:
                if _NOT_MODIFIED not in str(e).lower():
                    raise

        self._call("edit", edit)

    def remove_keyboard(self, chat_id: int, message_id: int) -> None:
        async def remove(bot: Bot) -> None:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=message_id, reply_markup=None
                )
            except BadRequest as e:
                if _NOT_MODIFIED not in str(e).lower():
                    raise

        self._call("edit", remove)

    def answer_callback(self, callback_id: str, toast: str | None = None) -> None:
        async def answer(bot: Bot) -> None:
            await bot.answer_callback_query(callback_query_id=callback_id, text=toast)

        self._call("answer", answer)

    def add_reaction(self, chat_id: int, message_id: int) -> None:
        async def react(bot: Bot) -> None:
            await bot.set_message_reaction(chat_id=chat_id, message_id=message_id, reaction=_EYES)

        self._call("reaction", react)

    def set_chat_commands(self, chat_id: int, commands: Sequence[tuple[str, str]]) -> None:
        bot_commands = [BotCommand(name, description) for name, description in commands]

        async def set_commands(bot: Bot) -> None:
            await bot.set_my_commands(
                commands=bot_commands, scope=BotCommandScopeChat(chat_id=chat_id)
            )

        self._call("commands", set_commands)

    def show_commands_menu(self, chat_id: int) -> None:
        async def set_menu_button(bot: Bot) -> None:
            await bot.set_chat_menu_button(chat_id=chat_id, menu_button=MenuButtonCommands())

        self._call("menu button", set_menu_button)

    def download_file(self, file_id: str, destination: Path) -> None:
        # getFile, then the download into `destination` (already 0600, reserved by the
        # AttachmentStore). The file's URL holds the token; it is never logged (httpx and
        # telegram stay at WARNING), and a failure names only its error's type.
        async def download(bot: Bot) -> None:
            try:
                telegram_file = await bot.get_file(file_id)
            except BadRequest as e:
                if _FILE_TOO_BIG in str(e).lower():
                    raise TelegramFileTooBigError("download failed: file is too big") from None
                raise
            await telegram_file.download_to_drive(custom_path=destination)

        try:
            self._call("download", download)
        except TelegramPostError:
            raise
        except (Exception, asyncio.CancelledError) as e:  # noqa: BLE001 - any failure is a failed download
            # Whatever else stops a download (the disk, a closed loop, a cancelled task) is a
            # failed download too, named by its type only: its text can hold the file's URL.
            raise TelegramPostError(f"download failed: {type(e).__name__}") from None

    def recent_sender_ids(self) -> list[int]:
        # The ids of the people whose messages wait for the bot, read once with no offset, so
        # nothing is confirmed: the gateway still gets every one of them.
        async def read(bot: Bot) -> tuple[Update, ...]:
            return await bot.get_updates(timeout=0, allowed_updates=[Update.MESSAGE])

        updates = self._call("read", read)
        senders = {
            update.message.from_user.id
            for update in updates
            if update.message is not None and update.message.from_user is not None
        }
        return sorted(senders)

    def run_polling(
        self,
        on_message: Callable[[IncomingTelegramMessage], None],
        on_callback: Callable[[IncomingTelegramCallback], None],
    ) -> None:
        # Long polling (getUpdates) for new messages and button taps only. Pending updates are
        # kept, so a message sent while the Mac slept arrives on wake (Telegram holds them 24
        # hours). `on_message` and `on_callback` are synchronous (they write files and call the
        # Bot API through this adapter), so each runs in a worker thread, off the polling loop.
        # A failing handler is
        # logged by its error's type only and never stops polling. Polling that cannot start
        # or stops on an error (a rejected token, say) raises TelegramPostError naming only the
        # error's type: the error's own text can hold the token, and launchd keeps stderr.

        async def share(application: Application) -> None:  # pragma: no cover - live polling
            self.share_bot(application.bot, asyncio.get_running_loop())

        async def unshare(_application: Application) -> None:  # pragma: no cover - live polling
            self.stop_sharing_bot()

        async def handle(
            update: Update, context: ContextTypes.DEFAULT_TYPE
        ) -> None:  # pragma: no cover - live polling
            incoming = incoming_message(
                update, own_bot_id=context.bot.id, own_bot_username=context.bot.username
            )
            if incoming is not None:
                await asyncio.to_thread(on_message, incoming)

        async def handle_tap(
            update: Update, _context: ContextTypes.DEFAULT_TYPE
        ) -> None:  # pragma: no cover - live polling
            tap = incoming_callback(update)
            if tap is not None:
                await asyncio.to_thread(on_callback, tap)

        async def on_error(
            _update: object, context: ContextTypes.DEFAULT_TYPE
        ) -> None:  # pragma: no cover - live polling
            logger.warning(f"telegram gateway handler failed: {type(context.error).__name__}")

        try:
            application = self._application_factory(
                self._token.get_secret_value(), post_init=share, post_stop=unshare
            )
            application.add_handler(MessageHandler(filters.ALL, handle))
            application.add_handler(CallbackQueryHandler(handle_tap))
            application.add_error_handler(on_error)
            logger.info("telegram gateway starting long polling")
            application.run_polling(
                allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY],
                drop_pending_updates=False,
            )
        except TelegramError as e:
            logger.warning(f"telegram gateway polling failed: {type(e).__name__}")
            raise TelegramPostError(f"polling failed: {type(e).__name__}") from None
