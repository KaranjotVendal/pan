from __future__ import annotations

from datetime import UTC, datetime

from pan.core.events import (
    ChoiceUnclear,
    PrivateDetails,
    QuestionAsked,
    SessionsListed,
    StatusChanged,
)
from pan.core.models import TelegramButton, TelegramKeyboard
from pan.frontend.slack_render import (
    PLAIN_MARKUP,
    LineEvent,
    elapsed_text,
    handoff_line,
    line_text,
    private_details_text,
    render_sessions_for_slack,
    status_text,
)
from pan.utils.config import TELEGRAM_MESSAGE_PART_MAX_LENGTH
from pan.utils.text import status_label

# What pan's messages in a Telegram chat say, from the events the backend reports. Plain text
# only (pan sends with no parse mode, so no escaping can break a send): the wording is
# slack_render's, rendered with PLAIN_MARKUP, so text from the person or a session is shown as
# typed and a command to type has no "@pan" (every message in the chat is to pan). Everything
# here is pure. A session's answer is the one exception: it goes as Telegram HTML (format.py).

# The one reply to a voice note, audio, video, video note or sticker.
UNSUPPORTED_MEDIA_REPLY = (
    "Voice notes and videos aren't supported yet; send text, a photo or a file."
)
# The replies to a photo or file pan does not take: too big, or the download failed.
OVERSIZE_REPLY = "That file is over 20 MB; send a link instead."
DOWNLOAD_FAILED_REPLY = "I couldn't download that file; please send it again."
# The reply to /new with nothing after it (no request is started).
NEW_COMMAND_WITHOUT_REQUEST_REPLY = "Write the request after /new."
# A thread (topic request) closed by `done` is renamed "Done: <its name>"; the fallback stands in
# for a name pan never saw (the thread was opened while the gateway was not running).
DONE_TOPIC_PREFIX = "Done: "
DONE_TOPIC_FALLBACK_NAME = "pan request"
# The line each downloaded file adds to the inbox item, after the caption.
ATTACHED_FILE_LINE = "Attached file: {path}"


# Tap-to-answer. The buttons under pan's question send `pan:<choice>`, the choice being what the
# person would type: `yes` or `no` for one candidate, a number or `none` for several (`no` and
# `none` already read as a decline). The gateway takes a tap as that typed reply.
CALLBACK_DATA_PREFIX = "pan:"
YES_CHOICE = "yes"
NO_CHOICE = "no"
NONE_CHOICE = "none"
_CHOICE_LABELS = {YES_CHOICE: "Yes", NO_CHOICE: "No", NONE_CHOICE: "None"}
# The toast for a tap on a question pan no longer asks (answered, expired or forgotten).
CLOSED_QUESTION_TOAST = "This question has closed."


def choice_label(choice: str) -> str:
    # What the button for `choice` shows: Yes, No, None or the number.
    return _CHOICE_LABELS.get(choice, choice)


def _choice_button(choice: str) -> TelegramButton:
    return TelegramButton(label=choice_label(choice), data=f"{CALLBACK_DATA_PREFIX}{choice}")


def question_keyboard(candidate_count: int) -> TelegramKeyboard:
    # Yes and No for one candidate; 1, 2, ... and None for several.
    if candidate_count == 1:
        choices = [YES_CHOICE, NO_CHOICE]
    else:
        choices = [str(number) for number in range(1, candidate_count + 1)] + [NONE_CHOICE]
    return TelegramKeyboard(buttons=[_choice_button(choice) for choice in choices])


def keyboard_for(event: LineEvent) -> TelegramKeyboard | None:
    # The buttons under pan's question, also when it asks again; no other message has any.
    if isinstance(event, QuestionAsked):
        return question_keyboard(len(event.candidate_labels))
    if isinstance(event, ChoiceUnclear):
        return question_keyboard(event.candidate_count)
    return None


def picked_question_text(question_text: str, choice: str) -> str:
    # pan's question once tapped: its text and the choice, so the chat shows what was picked.
    return f"{question_text}\n\nYou picked: {choice_label(choice)}"


def _clock_time(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%H:%M} UTC"


def status_message_text(status: StatusChanged) -> str:
    # pan's one status message: the state and task, what a waiting session waits for, where a
    # handed-on thread's work went, then the session, elapsed and updated time.
    lines = [status_text(status.state, status.label)]
    if status.detail:
        lines.append(status_label(status.detail))
    handed_line = handoff_line(
        status.session_name,
        status.project,
        awaiting_handoff=status.awaiting_handoff,
        escape=PLAIN_MARKUP.escape,
    )
    if handed_line is not None:
        lines.append(handed_line)
    context = [status.session_name]
    if status.task_started_at is not None:
        elapsed = elapsed_text(status.updated_at - status.task_started_at)
        if elapsed is not None:
            context.append(f"{elapsed} elapsed")
    context.append(f"updated {_clock_time(status.updated_at)}")
    if status.replies_in_thread:
        context.append("answers posted here")
    lines.append(" · ".join(context))
    return "\n".join(lines)


def screen_message_text(screen: str) -> str:
    return f"Screen text (no transcript yet):\n{screen}"


def line_message_text(event: LineEvent) -> str:
    return line_text(event, PLAIN_MARKUP)


def private_details_message_text(details: PrivateDetails) -> str:
    return private_details_text(details, PLAIN_MARKUP)


def sessions_message_text(listed: SessionsListed) -> str:
    # A private chat has no message links, so no session is linked to its thread.
    return render_sessions_for_slack(
        listed.sessions, {}, any_running=listed.any_running, markup=PLAIN_MARKUP
    )


def telegram_length(text: str) -> int:
    # Telegram counts a message's length in UTF-16 code units: a character outside the Basic
    # Multilingual Plane (most emoji) counts twice.
    return len(text.encode("utf-16-le")) // 2


def cut_line(line: str, max_length: int) -> list[str]:
    # A line longer than a part, cut into pieces that fit, never inside a character.
    pieces: list[str] = []
    piece: list[str] = []
    piece_length = 0
    for character in line:
        character_length = telegram_length(character)
        if piece and piece_length + character_length > max_length:
            pieces.append("".join(piece))
            piece, piece_length = [], 0
        piece.append(character)
        piece_length += character_length
    pieces.append("".join(piece))
    return pieces


def split_for_telegram(text: str, max_length: int = TELEGRAM_MESSAGE_PART_MAX_LENGTH) -> list[str]:
    # A long message as parts of at most max_length (Telegram's count), split at line breaks
    # where possible. Plain text has no code fences to keep balanced, so none is added.
    if telegram_length(text) <= max_length:
        return [text]
    parts: list[str] = []
    current_lines: list[str] = []
    current_length = 0
    for line in text.split("\n"):
        for piece in cut_line(line, max_length):
            piece_length = telegram_length(piece)
            if current_lines and current_length + 1 + piece_length > max_length:
                parts.append("\n".join(current_lines))
                current_lines, current_length = [], 0
            current_length += piece_length + (1 if current_lines else 0)
            current_lines.append(piece)
    if current_lines:
        parts.append("\n".join(current_lines))
    return parts


def message_parts(text: str) -> list[str]:
    # A long message as several, each labelled "(k/n)" when there is more than one, each under
    # Telegram's length limit.
    parts = split_for_telegram(text)
    if len(parts) == 1:
        return parts
    return [f"({index}/{len(parts)})\n{part}" for index, part in enumerate(parts, start=1)]
