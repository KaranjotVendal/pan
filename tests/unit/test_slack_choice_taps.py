from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from slack_fakes import RecordingSlack
from telegram_fakes import MemoryPendingConfirmations

from pan.core.errors import SlackPostError
from pan.core.models import (
    ConfirmationCandidate,
    Conversation,
    InboxItem,
    PendingConfirmation,
    UserPolicy,
)
from pan.frontend.gateway.choice_taps import ChoiceTap, SlackChoiceTaps
from pan.frontend.slack_render import question_block_id, question_blocks

_NOW = datetime(2026, 7, 16, 10, 0, 0, tzinfo=UTC)
_CHANNEL = "C0TEST"
_THREAD = "1700000000.000100"
_QUESTION_TS = "1700000050.000200"
_REQUESTER = "U0REQUESTER"
_OTHER_ALLOWED = "U0OTHER"
_LABELS = ["pan-a", "pan-b"]
_CONVERSATION = Conversation.slack(_THREAD, _CHANNEL)
_QUESTION_TEXT = "Which session? Reply 1 or 2:\n1. pan-a\n2. pan-b"
_USERS = {
    _REQUESTER: UserPolicy(channels=["*"]),
    _OTHER_ALLOWED: UserPolicy(channels=["*"]),
    "U0ELSEWHERE": UserPolicy(channels=["C0ELSEWHERE"]),
}


class FakeClock:
    def now(self) -> datetime:
        return _NOW


class RecordingInbox:
    def __init__(self) -> None:
        self.items: list[InboxItem] = []

    def append(self, item: InboxItem) -> None:
        self.items.append(item)

    def drain(self) -> list[InboxItem]:  # pragma: no cover
        return []


def _question(labels: list[str] = _LABELS, **updates: object) -> PendingConfirmation:
    pending = PendingConfirmation(
        conversation=_CONVERSATION,
        selector="backend",
        task="add the tests",
        requester=_REQUESTER,
        candidates=[
            ConfirmationCandidate(address=f"t{idx}", cwd=Path("/tmp/wt"), label=label)
            for idx, label in enumerate(labels)
        ],
        created_at=_NOW - timedelta(minutes=1),
    )
    return pending.model_copy(update=updates)


def _tap(**updates: object) -> ChoiceTap:
    tap = ChoiceTap(
        user=_REQUESTER,
        channel=_CHANNEL,
        message_ts=_QUESTION_TS,
        thread_ts=_THREAD,
        from_bot=True,
        action_ts="1700000060.000300",
        value="pan:2",
        block_id=question_block_id(_LABELS),
        question_blocks=question_blocks(_LABELS),
        question_text=_QUESTION_TEXT,
    )
    return tap.model_copy(update=updates)


def _taps(
    confirmations: MemoryPendingConfirmations | None = None,
) -> tuple[SlackChoiceTaps, RecordingSlack, RecordingInbox]:
    slack = RecordingSlack()
    inbox = RecordingInbox()
    taps = SlackChoiceTaps(
        slack,
        inbox,
        confirmations if confirmations is not None else MemoryPendingConfirmations(_question()),
        FakeClock(),
        _USERS,
    )
    return taps, slack, inbox


@pytest.mark.parametrize(
    "value, expected_text, expected_picked",
    [
        ("pan:yes", "yes", "Yes"),
        ("pan:no", "no", "No"),
        ("pan:none", "none", "None"),
        ("pan:2", "2", "2"),
    ],
    ids=["yes", "no", "none", "number"],
)
def test_an_accepted_tap_appends_the_typed_reply_and_closes_the_question(
    value: str, expected_text: str, expected_picked: str
) -> None:
    taps, slack, inbox = _taps()

    taps.handle(_tap(value=value))

    assert inbox.items == [
        InboxItem(
            id=f"slack-cb-{_QUESTION_TS}-1700000060.000300",
            author=_REQUESTER,
            conversation=_CONVERSATION,
            is_thread_reply=True,
            raw_text=expected_text,
            received_at=_NOW,
            mentioned=True,
        )
    ]
    picked = f"<@{_REQUESTER}> picked {expected_picked}"
    (update,) = slack.status_updates
    channel, ts, blocks, text = update
    assert (channel, ts, text) == (_CHANNEL, _QUESTION_TS, f"{_QUESTION_TEXT}\n{picked}")
    assert blocks == [
        question_blocks(_LABELS)[0],
        {"type": "context", "elements": [{"type": "mrkdwn", "text": picked}]},
    ]
    assert slack.ephemerals == []


_CLOSED = "This question has closed."
_NOT_THE_REQUESTER = "Only the person who asked can answer this."


@pytest.mark.parametrize(
    "tap, confirmations, expected_ephemeral",
    [
        (_tap(), MemoryPendingConfirmations(), _CLOSED),
        (
            _tap(),
            MemoryPendingConfirmations(_question(created_at=_NOW - timedelta(days=2))),
            _CLOSED,
        ),
        (
            _tap(),
            MemoryPendingConfirmations(_question(answered_at=_NOW, answer_text="1")),
            _CLOSED,
        ),
        (
            _tap(),
            MemoryPendingConfirmations(_question(labels=["pan-c", "pan-d"])),
            _CLOSED,
        ),
        (_tap(block_id=None), None, _CLOSED),
        (_tap(user=_OTHER_ALLOWED), None, _NOT_THE_REQUESTER),
        (
            _tap(),
            MemoryPendingConfirmations(_question(requester=None)),
            _NOT_THE_REQUESTER,
        ),
    ],
    ids=[
        "no-question",
        "expired",
        "answered",
        "newer-question",
        "no-block-id",
        "not-the-requester",
        "question-without-requester",
    ],
)
def test_a_refused_tap_gets_an_ephemeral_and_no_item(
    tap: ChoiceTap,
    confirmations: MemoryPendingConfirmations | None,
    expected_ephemeral: str,
) -> None:
    taps, slack, inbox = _taps(confirmations)

    taps.handle(tap)

    assert inbox.items == []
    assert slack.ephemerals == [(_CHANNEL, _THREAD, tap.user, expected_ephemeral)]
    assert slack.status_updates == []


@pytest.mark.parametrize(
    "tap",
    [
        _tap(user="U0STRANGER"),
        _tap(user="U0ELSEWHERE"),
        _tap(from_bot=False),
        _tap(thread_ts=None),
        _tap(value="pan:maybe"),
        _tap(value="pan:10"),
        _tap(value=None),
    ],
    ids=[
        "not-allowed",
        "allowed-in-another-channel",
        "not-pans-message",
        "not-in-a-thread",
        "unknown-choice",
        "two-digits",
        "no-value",
    ],
)
def test_a_tap_that_is_not_an_allowed_answer_to_pans_question_is_dropped(
    tap: ChoiceTap,
) -> None:
    taps, slack, inbox = _taps()

    taps.handle(tap)

    assert (inbox.items, slack.ephemerals, slack.status_updates) == ([], [], [])


def test_a_second_tap_on_one_question_is_refused() -> None:
    taps, slack, inbox = _taps()

    taps.handle(_tap(value="pan:1"))
    taps.handle(_tap(value="pan:2", action_ts="1700000070.000400"))

    assert [item.raw_text for item in inbox.items] == ["1"]
    assert slack.ephemerals == [(_CHANNEL, _THREAD, _REQUESTER, _CLOSED)]
    assert len(slack.status_updates) == 1


def test_a_tap_after_the_typed_answer_was_drained_is_refused() -> None:
    confirmations = MemoryPendingConfirmations(_question())
    taps, slack, inbox = _taps(confirmations)
    confirmations.mark_answered(_CONVERSATION, _NOW, "2")

    taps.handle(_tap())

    assert inbox.items == []
    assert slack.ephemerals == [(_CHANNEL, _THREAD, _REQUESTER, _CLOSED)]


def test_a_question_asked_again_takes_a_tap_once_more() -> None:
    confirmations = MemoryPendingConfirmations(_question(answered_at=_NOW, answer_text="maybe"))
    taps, _slack, inbox = _taps(confirmations)
    confirmations.clear_answer(_CONVERSATION, _NOW - timedelta(seconds=5))

    taps.handle(_tap())

    assert [item.raw_text for item in inbox.items] == ["2"]


def test_a_failed_edit_still_keeps_the_tap() -> None:
    taps, slack, inbox = _taps()
    slack.update_error = SlackPostError("message gone")

    taps.handle(_tap())

    assert [item.raw_text for item in inbox.items] == ["2"]


def test_a_failed_ephemeral_is_only_logged() -> None:
    taps, slack, inbox = _taps(MemoryPendingConfirmations())
    slack.ephemeral_error = SlackPostError("no ephemeral")

    taps.handle(_tap())

    assert inbox.items == []
