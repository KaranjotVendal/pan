from __future__ import annotations

from typing import assert_never

from pan.core.errors import TelegramFormatError, TelegramPostError
from pan.core.events import (
    AnswerReady,
    Event,
    PrivateDetails,
    ScreenCaptured,
    SessionClosed,
    SessionNotice,
    SessionNoticeReason,
    SessionsListed,
    StatusChanged,
    ThreadNotice,
    ThreadNoticeReason,
)
from pan.core.models import Conversation, TelegramKeyboard
from pan.core.seams import Clock, ReplyIndex, TelegramAdapter
from pan.frontend.slack_format import redact_paths
from pan.frontend.slack_render import LineEvent
from pan.frontend.telegram.format import formatted_message_parts
from pan.frontend.telegram.render import (
    DONE_TOPIC_FALLBACK_NAME,
    DONE_TOPIC_PREFIX,
    keyboard_for,
    line_message_text,
    message_parts,
    private_details_message_text,
    screen_message_text,
    sessions_message_text,
    split_for_telegram,
    status_message_text,
)
from pan.utils.config import TELEGRAM_TOPIC_NAME_MAX_LENGTH
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)


def _closes_the_request(event: Event) -> bool:
    # The events `pan done` reports once it has ended the request (done_thread): the session
    # closed, the thread had no session, or a desk session was untied. WorkKept and the other
    # refusals leave the request open.
    if isinstance(event, SessionClosed):
        return True
    if isinstance(event, ThreadNotice):
        return event.reason is ThreadNoticeReason.NO_SESSION
    if isinstance(event, SessionNotice):
        return event.reason is SessionNoticeReason.DESK_SESSION_UNTIED
    return False


def done_topic_name(recorded_name: str | None) -> str:
    # "Done: <its name>", cut to Telegram's limit for a thread's name.
    name = f"{DONE_TOPIC_PREFIX}{recorded_name or DONE_TOPIC_FALLBACK_NAME}"
    return name[:TELEGRAM_TOPIC_NAME_MAX_LENGTH]


def _message_id(text: str, conversation: Conversation) -> int:
    try:
        return int(text)
    except ValueError:
        raise TelegramPostError(
            f"conversation {conversation.key} names no Telegram message"
        ) from None


class TelegramReporter:
    # The Reporter (core.seams) for a Telegram chat: each event rendered as plain text
    # (frontend.telegram.render), a session's answer as Telegram HTML (frontend.telegram.format),
    # and sent through the TelegramAdapter as a reply to the
    # request's root message (the conversation's id). pan's question (QuestionAsked, and
    # ChoiceUnclear asking again) carries tap-to-answer buttons. The status message is sent once and then
    # edited in place. Every message pan sends is recorded in the reply index, so a reply to it
    # finds its request. Local paths are cut from everything but the private details and the
    # sessions list, which go only to the requester (the chat is a private one with them). A
    # failed send raises TelegramPostError, as does a conversation with no Telegram chat.
    # A topic request (a thread of the chat, Conversation.telegram_topic) gets everything sent
    # into its thread instead of as replies, and `done` renames the thread "Done: <its name>"
    # (a failed rename is logged only).
    def __init__(self, adapter: TelegramAdapter, reply_index: ReplyIndex, clock: Clock) -> None:
        self._adapter = adapter
        self._reply_index = reply_index
        self._clock = clock

    def report(self, conversation: Conversation, event: Event) -> str | None:
        if isinstance(event, StatusChanged):
            return self._report_status(conversation, event)
        if isinstance(event, LineEvent):
            self._send(
                conversation,
                redact_paths(line_message_text(event)),
                keyboard=keyboard_for(event),
            )
        elif isinstance(event, AnswerReady):
            self._send_answer(conversation, redact_paths(event.text))
        elif isinstance(event, ScreenCaptured):
            self._send(conversation, redact_paths(screen_message_text(event.text)))
        elif isinstance(event, PrivateDetails):
            self._send(conversation, private_details_message_text(event))
        elif isinstance(event, SessionsListed):
            self._send(conversation, sessions_message_text(event))
        else:
            assert_never(event)
        if _closes_the_request(event):
            self._rename_done_topic(conversation)
        return None

    def _rename_done_topic(self, conversation: Conversation) -> None:
        thread_id = conversation.telegram_topic_id()
        if thread_id is None:
            return
        name = done_topic_name(self._reply_index.topic_name(conversation))
        try:
            self._adapter.rename_topic(conversation.telegram_chat_id(), thread_id, name)
        except TelegramPostError as e:
            logger.warning(f"thread not renamed conversation={conversation.key}: {e}")
            return
        logger.info(f"thread renamed done conversation={conversation.key}")

    def _report_status(self, conversation: Conversation, status: StatusChanged) -> str | None:
        # Edited in place when the event names a sent message; when it names none, or the edit
        # fails (deleted, too old), sent anew and its id returned. An edit that changes nothing
        # counts as done (the adapter says so). No message text is logged (INV-9).
        text = redact_paths(status_message_text(status))
        chat_id = conversation.telegram_chat_id()
        if status.status_message_id:
            try:
                self._adapter.edit_message(
                    chat_id, _message_id(status.status_message_id, conversation), text
                )
            except TelegramPostError as e:
                logger.warning(
                    f"status message could not be edited, sending a new one "
                    f"conversation={conversation.key}: {e}"
                )
            else:
                return None
        return str(self._send_one(conversation, text))

    def _send(
        self, conversation: Conversation, text: str, *, keyboard: TelegramKeyboard | None = None
    ) -> None:
        # A keyboard (pan's question) goes under the last part, the one the person reads last.
        parts = message_parts(text)
        for index, part in enumerate(parts):
            is_last = index == len(parts) - 1
            self._send_one(conversation, part, keyboard=keyboard if is_last else None)
        logger.info(
            f"telegram sent conversation={conversation.key} len={len(text)} "
            f"buttons={len(keyboard.buttons) if keyboard is not None else 0}"
        )

    def _send_answer(self, conversation: Conversation, text: str) -> None:
        # A session's answer, formatted. A part Telegram refuses as formatted is sent again as
        # plain text (its own Markdown, split if longer as plain) and the next part still goes
        # formatted, so an answer is never lost. An answer with nothing to show goes plain.
        parts = formatted_message_parts(text)
        if not parts:
            self._send(conversation, text)
            return
        plain_resends = 0
        for part in parts:
            try:
                self._send_one(conversation, part.html, html=True)
            except TelegramFormatError as e:
                plain_resends += 1
                logger.warning(
                    f"telegram refused a formatted part, resending it plain "
                    f"conversation={conversation.key}: {e}"
                )
                for piece in split_for_telegram(part.plain):
                    if piece.strip():
                        self._send_one(conversation, piece)
        logger.info(
            f"telegram sent answer conversation={conversation.key} len={len(text)} "
            f"parts={len(parts)} plain_resends={plain_resends}"
        )

    def _send_one(
        self,
        conversation: Conversation,
        text: str,
        *,
        keyboard: TelegramKeyboard | None = None,
        html: bool = False,
    ) -> int:
        chat_id = conversation.telegram_chat_id()
        thread_id = conversation.telegram_topic_id()
        if thread_id is not None:
            message_id = self._adapter.send_message(
                chat_id, text, thread_id=thread_id, keyboard=keyboard, html=html
            )
        else:
            root_message_id = _message_id(conversation.id, conversation)
            message_id = self._adapter.send_message(
                chat_id, text, reply_to=root_message_id, keyboard=keyboard, html=html
            )
        try:
            self._reply_index.record(
                conversation, str(message_id), sent_by_pan=True, now=self._clock.now()
            )
        except OSError as e:
            # The message is sent; a reply to it will start a new request instead.
            logger.warning(
                f"reply index not written conversation={conversation.key}: {type(e).__name__}"
            )
        return message_id
