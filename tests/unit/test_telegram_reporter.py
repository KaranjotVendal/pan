from __future__ import annotations

import html
import re
from datetime import timedelta
from pathlib import Path

import pytest
from telegram_fakes import (
    FIXED_NOW,
    OWNER_CHAT_ID,
    FakeTelegramAdapter,
    FixedClock,
    MemoryReplyIndex,
)

from pan.core.errors import TelegramPostError
from pan.core.events import (
    AnswerReady,
    ChoiceUnclear,
    CleanupFailed,
    Event,
    NoSessionMatches,
    NotDelivered,
    NotDeliveredReason,
    PrivateDetails,
    QuestionAsked,
    ScreenCaptured,
    SessionClosed,
    SessionNotice,
    SessionNoticeReason,
    SessionsListed,
    StatusChanged,
    ThreadNotice,
    ThreadNoticeReason,
    WorkKept,
)
from pan.core.models import (
    AgentStatus,
    Conversation,
    SessionRole,
    SessionSummary,
    StatusState,
    TelegramButton,
    TelegramKeyboard,
    ThreadSource,
)
from pan.frontend.telegram.reporter import TelegramReporter
from pan.utils.config import TELEGRAM_MESSAGE_MAX_LENGTH

# Each event's exact Telegram text: plain text (no parse mode), sent as a reply to the
# request's root message.

_ROOT = 100
_CONVERSATION = Conversation.telegram(str(_ROOT), OWNER_CHAT_ID)


def _reporter(
    adapter: FakeTelegramAdapter | None = None, reply_index: MemoryReplyIndex | None = None
) -> tuple[TelegramReporter, FakeTelegramAdapter, MemoryReplyIndex]:
    adapter = adapter if adapter is not None else FakeTelegramAdapter()
    reply_index = reply_index if reply_index is not None else MemoryReplyIndex()
    return TelegramReporter(adapter, reply_index, FixedClock()), adapter, reply_index


def _status(**changes: object) -> StatusChanged:
    status = StatusChanged(
        state=StatusState.WORKING,
        session_name="pan-atlas-export",
        label="flaky export test",
        task_started_at=FIXED_NOW - timedelta(minutes=4),
        updated_at=FIXED_NOW,
    )
    return status.model_copy(update=changes)


@pytest.mark.parametrize(
    "event, expected_text",
    [
        (
            _status(),
            "Working: flaky export test\npan-atlas-export · 4m elapsed · updated 10:04 UTC",
        ),
        (
            _status(
                state=StatusState.WAITING,
                detail="Allow edits to <src/app.py>?",
                replies_in_thread=True,
            ),
            "Waiting for you: flaky export test\nAllow edits to <src/app.py>?\n"
            "pan-atlas-export · 4m elapsed · updated 10:04 UTC · answers posted here",
        ),
        (
            _status(label=None, task_started_at=None, project="atlas", awaiting_handoff=True),
            "Working\nHanded to atlas\npan-atlas-export · updated 10:04 UTC",
        ),
        (
            _status(state=StatusState.FINISHED, project="atlas"),
            "Finished: flaky export test\nHanded to pan-atlas-export in atlas\n"
            "pan-atlas-export · 4m elapsed · updated 10:04 UTC",
        ),
        (
            _status(session_name="pan_a*b", label="fix `parse` & *bold*", project="R&D <x>"),
            "Working: fix `parse` & *bold*\nHanded to pan_a*b in R&D <x>\n"
            "pan_a*b · 4m elapsed · updated 10:04 UTC",
        ),
    ],
    ids=["working", "waiting-with-answers-here", "awaiting-handoff", "handed-on", "as-typed"],
)
def test_a_new_status_is_sent_as_a_reply_to_the_root_and_returns_its_id(
    event: StatusChanged, expected_text: str
) -> None:
    reporter, adapter, reply_index = _reporter()

    returned = reporter.report(_CONVERSATION, event)

    assert [(sent.chat_id, sent.reply_to, sent.text) for sent in adapter.sent] == [
        (OWNER_CHAT_ID, _ROOT, expected_text)
    ]
    assert returned == "500"
    assert reply_index.roots() == {"500": str(_ROOT)}
    assert reply_index.entries[0].sent_by_pan


def test_a_status_naming_its_message_is_edited_in_place() -> None:
    reporter, adapter, reply_index = _reporter()

    returned = reporter.report(_CONVERSATION, _status(status_message_id="321"))

    assert returned is None
    assert adapter.edits == [
        (
            OWNER_CHAT_ID,
            321,
            "Working: flaky export test\npan-atlas-export · 4m elapsed · updated 10:04 UTC",
        )
    ]
    assert adapter.sent == []
    assert reply_index.entries == []


def test_a_status_whose_edit_fails_is_sent_anew() -> None:
    adapter = FakeTelegramAdapter()
    adapter.edit_error = TelegramPostError("edit failed: BadRequest")
    reporter, adapter, reply_index = _reporter(adapter)

    returned = reporter.report(_CONVERSATION, _status(status_message_id="321"))

    assert returned == "500"
    assert [sent.reply_to for sent in adapter.sent] == [_ROOT]
    assert reply_index.roots() == {"500": str(_ROOT)}


@pytest.mark.parametrize(
    "event, expected_text",
    [
        (
            QuestionAsked(candidate_labels=["pan-a", "pan-b"]),
            "Which session? Reply 1 or 2:\n1. pan-a\n2. pan-b",
        ),
        (ThreadNotice(reason=ThreadNoticeReason.NOT_SENT), "Not sent."),
        (
            SessionNotice(reason=SessionNoticeReason.DESK_SESSION_ENDED, session_name="pan-login"),
            "pan-login has ended, and pan does not reopen sessions it did not start; start one "
            "with new: <task>, or send to another with to <name>: <task>",
        ),
        (
            SessionNotice(reason=SessionNoticeReason.NOT_CLOSED_WORKING, session_name="pan-login"),
            'pan-login is still working; send "done" when it finishes, '
            'or "done --discard" to stop it now.',
        ),
        (
            NotDelivered(reason=NotDeliveredReason.BUSY, session_name="pan-login"),
            "pan-login is busy; try again, or check",
        ),
        (
            WorkKept(session_name="pan-login", uncommitted_files=2, unpushed_commits=0),
            "pan-login has 2 uncommitted files; kept it. Push or commit them, or send "
            '"done --discard".',
        ),
        (
            CleanupFailed(session_name="pan-login", worktree_path=".../pan-login"),
            "Closed pan-login, but could not remove its worktree or branch; "
            'send "done" to try again, or remove .../pan-login by hand.',
        ),
        (
            ThreadNotice(reason=ThreadNoticeReason.NO_STREAM_PICKED),
            'No stream picked yet. Name one with "to <stream>".',
        ),
        (
            ThreadNotice(reason=ThreadNoticeReason.THREAD_NOT_TIED),
            "this thread isn't tied to a session; sessions lists them",
        ),
        (
            NoSessionMatches(selector="*api* `v2`"),
            'no session matches "*api* `v2`"; to start new work send "new: <your text>"',
        ),
        (
            SessionNotice(
                reason=SessionNoticeReason.PROJECT_ORCHESTRATOR_ENDED, session_name="a_b*c"
            ),
            'The a_b*c orchestrator has ended. Name a session with "to <name>" or start '
            'fresh with "new: <your text>".',
        ),
        (
            ScreenCaptured(text="$ make test\n2 passed"),
            "Screen text (no transcript yet):\n$ make test\n2 passed",
        ),
    ],
    ids=[
        "question",
        "notice",
        "desk-ended",
        "not-closed",
        "busy",
        "kept",
        "cleanup-failed",
        "no-stream-picked",
        "untied",
        "selector-as-typed",
        "orchestrator-ended",
        "screen",
    ],
)
def test_each_line_is_one_plain_reply_to_the_root(event: Event, expected_text: str) -> None:
    reporter, adapter, reply_index = _reporter()

    returned = reporter.report(_CONVERSATION, event)

    assert returned is None
    assert [(sent.chat_id, sent.reply_to, sent.text, sent.html) for sent in adapter.sent] == [
        (OWNER_CHAT_ID, _ROOT, expected_text, False)
    ]
    assert reply_index.roots() == {"500": str(_ROOT)}


def test_an_answer_is_one_formatted_reply_to_the_root_with_its_paths_cut() -> None:
    reporter, adapter, reply_index = _reporter()

    returned = reporter.report(
        _CONVERSATION,
        AnswerReady(text="Fixed it in **/Users/someone/dev/app/src/export.py** & `make <x>`."),
    )

    assert returned is None
    assert [(sent.chat_id, sent.reply_to, sent.text, sent.html) for sent in adapter.sent] == [
        (
            OWNER_CHAT_ID,
            _ROOT,
            "Fixed it in <b>.../export.py</b> &amp; <code>make &lt;x&gt;</code>.",
            True,
        )
    ]
    assert reply_index.roots() == {"500": str(_ROOT)}


def test_a_refused_formatted_part_is_resent_plain_and_the_next_part_still_formatted() -> None:
    adapter = FakeTelegramAdapter()
    adapter.refuse_html = lambda text: text.startswith("(1/2)")
    reporter, _adapter, reply_index = _reporter(adapter)
    first = "**first** " + "a" * 3000
    second = "**second** " + "b" * 3000

    reporter.report(_CONVERSATION, AnswerReady(text=f"{first}\n\n{second}"))

    assert [(sent.text, sent.html) for sent in adapter.sent] == [
        (f"(1/2)\n{first}", False),
        (f"(2/2)\n<b>second</b> {'b' * 3000}", True),
    ]
    assert sorted(reply_index.roots()) == ["500", "501"]


def test_a_refused_formatted_part_longer_as_plain_is_split_under_the_limit() -> None:
    adapter = FakeTelegramAdapter()
    adapter.refuse_html = lambda _text: True
    reporter, _adapter, _reply_index = _reporter(adapter)
    links = "\n".join(f"[{number}](https://example.com/{'p' * 60})" for number in range(100))

    reporter.report(_CONVERSATION, AnswerReady(text=links))

    texts = adapter.texts()
    assert len(texts) > 1
    assert not any(sent.html for sent in adapter.sent)
    assert all(_utf16_length(text) <= TELEGRAM_MESSAGE_MAX_LENGTH for text in texts)
    assert "".join(texts).replace("\n", "") == links.replace("\n", "")


def test_a_failed_plain_resend_raises() -> None:
    adapter = FakeTelegramAdapter()
    adapter.refuse_html = lambda _text: True
    adapter.plain_send_error = TelegramPostError("send failed: NetworkError")
    reporter, _adapter, _reply_index = _reporter(adapter)

    with pytest.raises(TelegramPostError):
        reporter.report(_CONVERSATION, AnswerReady(text="**done**"))


@pytest.mark.parametrize(
    "event",
    [
        _status(),
        ThreadNotice(reason=ThreadNoticeReason.NOT_SENT),
        QuestionAsked(candidate_labels=["pan-a"]),
        ScreenCaptured(text="**not bold**"),
        PrivateDetails(requester=str(OWNER_CHAT_ID), session_name="pan-a"),
        SessionsListed(requester=str(OWNER_CHAT_ID), sessions=[], any_running=True),
    ],
    ids=["status", "notice", "question", "screen", "private-details", "sessions-list"],
)
def test_everything_but_an_answer_stays_plain(event: Event) -> None:
    reporter, adapter, _reply_index = _reporter()

    reporter.report(_CONVERSATION, event)

    assert adapter.sent
    assert not any(sent.html for sent in adapter.sent)


def _keyboard(*pairs: tuple[str, str]) -> TelegramKeyboard:
    return TelegramKeyboard(
        buttons=[TelegramButton(label=label, data=data) for label, data in pairs]
    )


_YES_NO = _keyboard(("Yes", "pan:yes"), ("No", "pan:no"))


@pytest.mark.parametrize(
    "event, expected_keyboard",
    [
        (QuestionAsked(candidate_labels=["pan-a"]), _YES_NO),
        (
            QuestionAsked(candidate_labels=["pan-a", "pan-b"]),
            _keyboard(("1", "pan:1"), ("2", "pan:2"), ("None", "pan:none")),
        ),
        (
            QuestionAsked(candidate_labels=["pan-a", "pan-b", "pan-c"]),
            _keyboard(("1", "pan:1"), ("2", "pan:2"), ("3", "pan:3"), ("None", "pan:none")),
        ),
        (ChoiceUnclear(candidate_count=1), _YES_NO),
        (
            ChoiceUnclear(candidate_count=2),
            _keyboard(("1", "pan:1"), ("2", "pan:2"), ("None", "pan:none")),
        ),
        (ThreadNotice(reason=ThreadNoticeReason.NOT_SENT), None),
        (AnswerReady(text="done"), None),
    ],
    ids=[
        "one-candidate",
        "two-candidates",
        "three-candidates",
        "asked-again-one",
        "asked-again-several",
        "notice",
        "answer",
    ],
)
def test_pans_question_carries_tap_to_answer_buttons(
    event: Event, expected_keyboard: TelegramKeyboard | None
) -> None:
    reporter, adapter, reply_index = _reporter()

    reporter.report(_CONVERSATION, event)

    ((sent,),) = [adapter.sent]
    assert sent.keyboard == expected_keyboard
    # The question is recorded like any message pan sends, so a tap on it finds its request.
    assert reply_index.roots() == {"500": str(_ROOT)}


def test_a_long_answer_is_split_under_the_telegram_limit_and_labelled() -> None:
    reporter, adapter, reply_index = _reporter()
    answer = "\n".join(f"line {number} " + "x" * 90 for number in range(100))

    reporter.report(_CONVERSATION, AnswerReady(text=answer))

    texts = adapter.texts()
    assert len(texts) == 3
    assert all(len(text) <= TELEGRAM_MESSAGE_MAX_LENGTH for text in texts)
    assert [text.split("\n", 1)[0] for text in texts] == ["(1/3)", "(2/3)", "(3/3)"]
    assert "\n".join(text.split("\n", 1)[1] for text in texts) == answer
    assert sorted(reply_index.roots()) == ["500", "501", "502"]


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize(
    "answer",
    [
        "\n".join("\N{GRINNING FACE}" * 60 for _line in range(100)),
        "\N{GRINNING FACE}" * 5000,
    ],
    ids=["astral-lines", "one-astral-line"],
)
def test_a_long_answer_is_split_by_telegrams_utf16_count(answer: str) -> None:
    reporter, adapter, _reply_index = _reporter()

    reporter.report(_CONVERSATION, AnswerReady(text=answer))

    texts = adapter.texts()
    assert len(texts) > 1
    assert all(_utf16_length(text) <= TELEGRAM_MESSAGE_MAX_LENGTH for text in texts)
    bodies = [text.split("\n", 1)[1] for text in texts]
    assert "".join(bodies).replace("\n", "") == answer.replace("\n", "")


def test_a_long_code_block_is_closed_and_reopened_in_each_part() -> None:
    reporter, adapter, _reply_index = _reporter()
    steps = "\n".join("echo \N{ROCKET} step " + str(number) for number in range(400))
    answer = f"```sh\n{steps}\n```"

    reporter.report(_CONVERSATION, AnswerReady(text=answer))

    texts = adapter.texts()
    assert len(texts) > 1
    for text in texts:
        body = text.split("\n", 1)[1]
        assert body.startswith('<pre><code class="language-sh">')
        assert body.endswith("</code></pre>")
        # Telegram counts the text left once the tags are parsed.
        visible = html.unescape(re.sub(r"<[^>]*>", "", text))
        assert _utf16_length(visible) <= TELEGRAM_MESSAGE_MAX_LENGTH


def test_private_details_are_a_plain_reply_and_keep_their_paths() -> None:
    reporter, adapter, _reply_index = _reporter()

    reporter.report(
        _CONVERSATION,
        PrivateDetails(
            requester=str(OWNER_CHAT_ID),
            session_name="pan-login",
            terminal_address="t7",
            inbox_thread_name="pan-login: fix /Users/someone/dev/app",
            inbox_thread_url="http://localhost:19441/#thread=abc",
            inbox_thread_known=True,
        ),
    )

    assert adapter.texts() == [
        "Details for pan-login (only visible to you)\n"
        "Inbox thread: pan-login: fix /Users/someone/dev/app (http://localhost:19441/#thread=abc)\n"
        "Terminal: t7"
    ]


def _summary(name: str, thread_ts: str | None, branch: str | None = None) -> SessionSummary:
    return SessionSummary(
        address=f"t-{name}",
        name=name,
        cwd=Path(f"/tmp/{name}"),
        agent="claude-code",
        agent_status=AgentStatus.WORKING,
        thread_ts=thread_ts,
        thread_channel="C0TEST" if thread_ts else None,
        role=SessionRole.STANDALONE,
        branch=branch,
    )


@pytest.mark.parametrize(
    "listed, expected_text",
    [
        (
            SessionsListed(
                requester=str(OWNER_CHAT_ID),
                sessions=[
                    _summary("pan-login", "1700000000.000200", branch="fix/login"),
                    _summary("pan-api", None),
                ],
                any_running=True,
            ),
            "Your sessions\n• pan-login · Working · fix/login\n• pan-api · Working",
        ),
        (
            SessionsListed(
                requester=str(OWNER_CHAT_ID),
                sessions=[_summary("pan_a*b", None, branch="fix/`x`_y")],
                any_running=True,
            ),
            "Your sessions\n• pan_a*b · Working · fix/`x`_y",
        ),
        (
            SessionsListed(requester=str(OWNER_CHAT_ID), sessions=[], any_running=False),
            "No sessions running.",
        ),
    ],
    ids=["sessions-without-links", "names-as-typed", "none-running"],
)
def test_the_sessions_list_is_a_plain_reply_without_links(
    listed: SessionsListed, expected_text: str
) -> None:
    reporter, adapter, _reply_index = _reporter()

    reporter.report(_CONVERSATION, listed)

    assert adapter.texts() == [expected_text]


@pytest.mark.parametrize(
    "conversation",
    [
        Conversation(source=ThreadSource.TELEGRAM, id=str(_ROOT)),
        Conversation(source=ThreadSource.TELEGRAM, id="not-a-message-id", place="tg:1234"),
    ],
    ids=["no-chat", "no-root-message"],
)
def test_a_conversation_pan_cannot_reply_in_raises(conversation: Conversation) -> None:
    reporter, adapter, _reply_index = _reporter()

    with pytest.raises(TelegramPostError):
        reporter.report(conversation, ThreadNotice(reason=ThreadNoticeReason.NOT_SENT))

    assert adapter.sent == []


@pytest.mark.parametrize(
    "event",
    [
        _status(),
        AnswerReady(text="done"),
        SessionsListed(requester=str(OWNER_CHAT_ID), sessions=[], any_running=True),
    ],
    ids=["status", "answer", "sessions-list"],
)
def test_a_failed_send_raises_and_records_nothing(event: Event) -> None:
    adapter = FakeTelegramAdapter()
    adapter.send_error = TelegramPostError("send failed: NetworkError")
    reporter, _adapter, reply_index = _reporter(adapter)

    with pytest.raises(TelegramPostError):
        reporter.report(_CONVERSATION, event)

    assert reply_index.entries == []


def test_a_reply_index_that_cannot_be_written_does_not_fail_the_send() -> None:
    class _BrokenIndex(MemoryReplyIndex):
        def record(self, *args: object, **kwargs: object) -> None:
            raise OSError("disk full")

    reporter, adapter, _reply_index = _reporter(reply_index=_BrokenIndex())

    reporter.report(_CONVERSATION, ThreadNotice(reason=ThreadNoticeReason.NOT_SENT))

    assert adapter.texts() == ["Not sent."]


# Topics: a request that is a thread of the chat (Threaded Mode on).

_THREAD = 57
_TOPIC = Conversation.telegram_topic(_THREAD, OWNER_CHAT_ID)


@pytest.mark.parametrize(
    "event, expected_keyboard",
    [
        (AnswerReady(text="done"), None),
        (QuestionAsked(candidate_labels=["pan-a"]), _YES_NO),
        (ThreadNotice(reason=ThreadNoticeReason.NOT_SENT), None),
        (_status(), None),
    ],
    ids=["answer", "question-with-buttons", "notice", "new-status"],
)
def test_everything_for_a_topic_request_is_sent_into_its_thread(
    event: Event, expected_keyboard: TelegramKeyboard | None
) -> None:
    reporter, adapter, reply_index = _reporter()

    reporter.report(_TOPIC, event)

    ((sent,),) = [adapter.sent]
    assert (sent.chat_id, sent.thread_id, sent.reply_to) == (OWNER_CHAT_ID, _THREAD, None)
    assert sent.keyboard == expected_keyboard
    # Recorded under the topic's request, so a reply or tap on it finds that request.
    assert reply_index.roots() == {"500": _TOPIC.id}


def test_a_topic_requests_status_is_edited_in_place() -> None:
    reporter, adapter, _reply_index = _reporter()

    returned = reporter.report(_TOPIC, _status(status_message_id="321"))

    assert returned is None
    assert [(chat_id, message_id) for chat_id, message_id, _text in adapter.edits] == [
        (OWNER_CHAT_ID, 321)
    ]
    assert adapter.sent == []


def test_a_root_message_request_is_sent_into_no_thread() -> None:
    reporter, adapter, _reply_index = _reporter()

    reporter.report(_CONVERSATION, AnswerReady(text="done"))

    assert [(sent.reply_to, sent.thread_id) for sent in adapter.sent] == [(_ROOT, None)]


_DONE_EVENTS = [
    SessionClosed(
        session_name="pan-atlas-export", worktree_removed=True, branch_deleted=True, repo_known=True
    ),
    ThreadNotice(reason=ThreadNoticeReason.NO_SESSION),
    SessionNotice(reason=SessionNoticeReason.DESK_SESSION_UNTIED, session_name="desk"),
]
_DONE_IDS = ["session-closed", "no-session", "desk-session-untied"]


@pytest.mark.parametrize("event", _DONE_EVENTS, ids=_DONE_IDS)
def test_done_renames_a_topic_requests_thread_after_its_name(event: Event) -> None:
    reply_index = MemoryReplyIndex()
    reply_index.record_topic_name(_TOPIC, "Fix the export")
    reporter, adapter, _reply_index = _reporter(reply_index=reply_index)

    reporter.report(_TOPIC, event)

    assert len(adapter.sent) == 1
    assert adapter.renamed_topics == [(OWNER_CHAT_ID, _THREAD, "Done: Fix the export")]


@pytest.mark.parametrize(
    "recorded_name, expected_name",
    [
        (None, "Done: pan request"),
        ("x" * 200, ("Done: " + "x" * 200)[:128]),
    ],
    ids=["name-unknown", "long-name-cut-to-128"],
)
def test_a_done_topics_new_name_has_a_fallback_and_a_limit(
    recorded_name: str | None, expected_name: str
) -> None:
    reply_index = MemoryReplyIndex()
    if recorded_name is not None:
        reply_index.record_topic_name(_TOPIC, recorded_name)
    reporter, adapter, _reply_index = _reporter(reply_index=reply_index)

    reporter.report(_TOPIC, _DONE_EVENTS[0])

    ((_chat_id, _thread_id, name),) = adapter.renamed_topics
    assert name == expected_name
    assert len(name) <= 128


def test_a_failed_rename_is_only_logged() -> None:
    adapter = FakeTelegramAdapter()
    adapter.rename_error = TelegramPostError("rename failed: BadRequest")
    reporter, adapter, _reply_index = _reporter(adapter)

    assert reporter.report(_TOPIC, _DONE_EVENTS[0]) is None
    assert len(adapter.sent) == 1


@pytest.mark.parametrize(
    "conversation, event",
    [
        (_CONVERSATION, _DONE_EVENTS[0]),
        (_TOPIC, WorkKept(session_name="pan-a", uncommitted_files=2, unpushed_commits=0)),
        (_TOPIC, AnswerReady(text="done")),
    ],
    ids=["root-message-request-closed", "work-kept", "answer"],
)
def test_nothing_else_renames_a_thread(conversation: Conversation, event: Event) -> None:
    reporter, adapter, _reply_index = _reporter()

    reporter.report(conversation, event)

    assert adapter.renamed_topics == []
