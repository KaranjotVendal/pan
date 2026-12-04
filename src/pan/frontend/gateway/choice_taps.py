from __future__ import annotations

import threading
from collections import OrderedDict
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from pan.backend.confirmations import live_pending
from pan.core.errors import SlackPostError, UnauthorizedSenderError
from pan.core.models import Conversation, InboxItem, PendingConfirmation, UserPolicy
from pan.core.seams import Clock, InboxStore, PendingConfirmations, SlackAdapter
from pan.frontend.gateway.auth import auth_check
from pan.frontend.slack_render import (
    CLOSED_QUESTION_TEXT,
    NOT_THE_REQUESTER_TEXT,
    picked_line,
    picked_question_blocks,
    question_block_id,
    tapped_choice,
)
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

# Inbox item ids for a button tap, apart from Slack's event ids (`Ev...`).
CHOICE_TAP_INBOX_ID_PREFIX = "slack-cb-"
# How many tapped questions the gateway remembers (in memory) to refuse a second tap on one.
_PICKED_QUESTIONS_MAX = 500


class ChoiceTap(BaseModel, frozen=True):
    # A tap on a button, as the gateway reads it from Slack's block_actions payload. `from_bot`
    # is whether the tapped message is a bot's (pan's) post; `thread_ts` is None for a message
    # not in a thread. `question_blocks` and `question_text` are the tapped message as posted.
    user: str
    channel: str
    message_ts: str
    thread_ts: str | None
    from_bot: bool
    action_ts: str
    value: str | None
    block_id: str | None
    question_blocks: list[dict[str, Any]]
    question_text: str


class _TapOutcome(StrEnum):
    ACCEPTED = "accepted"
    CLOSED = "closed"
    NOT_THE_REQUESTER = "not_the_requester"
    DROPPED = "dropped"


def _answers_the_question(pending: PendingConfirmation, block_id: str | None) -> bool:
    # The tapped buttons are the open question's: same candidates, so the tap means what the
    # person saw.
    return block_id == question_block_id([candidate.label for candidate in pending.candidates])


class SlackChoiceTaps:
    # What the Slack gateway does with a tap on a button under pan's question (as dumb as the
    # rest of the gateway). A tap is taken only from a sender the allowlist lets in for that
    # channel, on pan's own question in a thread, with data from a button pan made, while that
    # thread's question is still open (not expired, not answered since pan last asked, and the
    # tapped buttons are that question's), from the person pan asked, and when the question
    # has not been tapped already. It becomes the inbox item the typed answer would make, so
    # `pan confirm` and every gate see a tap exactly as a typed reply. An accepted tap takes the
    # buttons away and adds "<@requester> picked <choice>" to the question. A tap on a closed
    # question, or by someone else, gets an ephemeral answer and no item; anything else is
    # dropped with one value-free log line.
    def __init__(
        self,
        slack: SlackAdapter,
        inbox: InboxStore,
        confirmations: PendingConfirmations,
        clock: Clock,
        users: dict[str, UserPolicy],
    ) -> None:
        self._slack = slack
        self._inbox = inbox
        self._confirmations = confirmations
        self._clock = clock
        self._users = users
        # The questions already tapped, by (channel, message ts), newest last. Under a lock, as
        # Bolt handles each tap on a worker thread.
        self._picked_questions: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._picked_lock = threading.Lock()

    def handle(self, tap: ChoiceTap) -> None:
        choice = tapped_choice(tap.value)
        outcome = self._take_tap(tap, choice)
        if outcome is _TapOutcome.ACCEPTED and choice is not None:
            self._close_question(tap, choice)
        elif outcome is _TapOutcome.CLOSED:
            self._answer_privately(tap, CLOSED_QUESTION_TEXT)
        elif outcome is _TapOutcome.NOT_THE_REQUESTER:
            self._answer_privately(tap, NOT_THE_REQUESTER_TEXT)

    def _take_tap(self, tap: ChoiceTap, choice: str | None) -> _TapOutcome:
        try:
            auth_check(tap.user, tap.channel, self._users)
        except UnauthorizedSenderError:
            logger.warning(
                f"gateway dropped an unauthorized tap channel={tap.channel} message={tap.message_ts}"
            )
            return _TapOutcome.DROPPED
        if not tap.from_bot or tap.thread_ts is None or choice is None:
            logger.warning(
                f"gateway dropped a tap not on pan's question channel={tap.channel} "
                f"message={tap.message_ts}"
            )
            return _TapOutcome.DROPPED
        conversation = Conversation.slack(tap.thread_ts, tap.channel)
        pending = live_pending(self._confirmations.get(conversation), self._clock.now())
        if (
            pending is None
            or pending.answered_at is not None
            or not _answers_the_question(pending, tap.block_id)
        ):
            logger.info(
                f"gateway refused a tap on a closed question channel={tap.channel} "
                f"message={tap.message_ts}"
            )
            return _TapOutcome.CLOSED
        if tap.user != pending.requester:
            logger.info(
                f"gateway refused a tap by someone other than the requester "
                f"channel={tap.channel} message={tap.message_ts}"
            )
            return _TapOutcome.NOT_THE_REQUESTER
        question_key = (tap.channel, tap.message_ts)
        with self._picked_lock:
            if question_key in self._picked_questions:
                logger.info(
                    f"gateway refused a second tap channel={tap.channel} message={tap.message_ts}"
                )
                return _TapOutcome.CLOSED
            self._inbox.append(
                InboxItem(
                    id=f"{CHOICE_TAP_INBOX_ID_PREFIX}{tap.message_ts}-{tap.action_ts}",
                    author=tap.user,
                    conversation=conversation,
                    is_thread_reply=True,
                    raw_text=choice,
                    received_at=self._clock.now(),
                    mentioned=True,
                )
            )
            self._picked_questions[question_key] = None
            while len(self._picked_questions) > _PICKED_QUESTIONS_MAX:
                self._picked_questions.popitem(last=False)
        logger.info(
            f"gateway appended a tap conversation={conversation.key} "
            f"message={tap.message_ts} choice={choice}"
        )
        return _TapOutcome.ACCEPTED

    def _close_question(self, tap: ChoiceTap, choice: str) -> None:
        # The buttons taken away and the pick shown. A failure is logged only: the answer is
        # already in the inbox.
        try:
            self._slack.update_message(
                tap.channel,
                tap.message_ts,
                picked_question_blocks(tap.question_blocks, tap.user, choice),
                f"{tap.question_text}\n{picked_line(tap.user, choice)}",
            )
        except SlackPostError as e:
            logger.warning(
                f"gateway could not mark a question picked message={tap.message_ts}: {e}"
            )

    def _answer_privately(self, tap: ChoiceTap, text: str) -> None:
        thread_ts = tap.thread_ts if tap.thread_ts is not None else tap.message_ts
        try:
            self._slack.post_ephemeral(tap.channel, thread_ts, tap.user, text)
        except SlackPostError as e:
            logger.warning(f"gateway could not answer a refused tap message={tap.message_ts}: {e}")
