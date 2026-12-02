from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from slack_fakes import RecordingSlack
from typer.testing import CliRunner

import pan.frontend.cli as cli
import pan.frontend.wiring as wiring
from pan.backend.confirmations import FilePendingConfirmations, confirmations_path
from pan.backend.drain import drain_inbox
from pan.backend.gates import newest_drained_item, require_named_target
from pan.core.errors import (
    InboxError,
    InvalidShareError,
    ShareNotConfiguredError,
    ShareNotQueuedError,
    SlackPostError,
    UnauthorizedSenderError,
)
from pan.core.models import Conversation, InboxItem, PanConfig, ShareConfig
from pan.data.drained import FileDrainedLog, drained_log_path
from pan.data.inbox import FileInboxStore
from pan.data.threadmap import FileThreadMap
from pan.frontend.share import (
    SharedLink,
    parse_share_stdin,
    share_link,
    share_reply_line,
    share_target,
    shared_link,
)
from pan.utils.config import SHARE_NOTE_MAX_LENGTH, SHARE_STDIN_MAX_BYTES, SHARE_URL_MAX_LENGTH

runner = CliRunner()

_URL = "https://x.com/someone/status/1234567890"
_CHANNEL = "C0123ABCD"
_AUTHOR = "U0123ABCD"
_NOW = datetime(2026, 12, 2, 9, 30, 0, tzinfo=UTC)


class _FixedClock:
    def now(self) -> datetime:
        return _NOW


class _CountingIdGen:
    def __init__(self) -> None:
        self._count = 0

    def new_id(self) -> str:
        self._count += 1
        return f"id{self._count}"


class _RecordingInbox:
    def __init__(self) -> None:
        self.items: list[InboxItem] = []

    def append(self, item: InboxItem) -> None:
        self.items.append(item)

    def drain(self) -> list[InboxItem]:  # pragma: no cover - share only appends
        raise NotImplementedError


def _config(tmp_path: Path, *, share: dict[str, str] | None, channels: list[str]) -> PanConfig:
    raw: dict[str, Any] = {
        "orchestrator": {"cwd": str(tmp_path / "pan"), "worktree_base": str(tmp_path / "wt")},
        "users": {_AUTHOR: {"channels": channels}},
        "paths": {
            "inbox": str(tmp_path / "inbox"),
            "threads": str(tmp_path / "threads.json"),
            "credentials": str(tmp_path / "creds.json"),
        },
    }
    if share is not None:
        raw["share"] = share
    return PanConfig.model_validate(raw)


_SHARE = {"channel": _CHANNEL, "author": _AUTHOR}


@pytest.mark.parametrize(
    "raw_stdin, expected",
    [
        (f"{_URL}\n".encode(), SharedLink(url=_URL, note="")),
        (_URL.encode(), SharedLink(url=_URL, note="")),
        (
            f"{_URL}\n  summarise this  \n\nthen open an issue\n\n".encode(),
            SharedLink(url=_URL, note="summarise this\n\nthen open an issue"),
        ),
        (f"\n \n\t\n  {_URL}  \r\nread it\r\n".encode(), SharedLink(url=_URL, note="read it")),
    ],
    ids=["url-only", "url-without-newline", "url-and-multi-line-note", "blank-leading-lines"],
)
def test_parse_share_stdin_reads_the_link_then_the_note(
    raw_stdin: bytes, expected: SharedLink
) -> None:
    assert parse_share_stdin(raw_stdin) == expected


@pytest.mark.parametrize(
    "raw_stdin",
    [
        b"",
        b"\n  \n\t\n",
        b"x" * (SHARE_STDIN_MAX_BYTES + 1),
        f"https://x.com/{'a' * SHARE_URL_MAX_LENGTH}".encode(),
        f"{_URL}\n{'n' * (SHARE_NOTE_MAX_LENGTH + 1)}".encode(),
        b"http://x.com/someone/status/1",
        b"ftp://x.com/file",
        b"x.com/someone/status/1",
        b"https://",
        b"https:///no-host",
        f"look at {_URL}".encode(),
        f"{_URL} please".encode(),
        f"{_URL}\tplease".encode(),
        b"https://x.com/a<!channel>",
        b"https://x.com/a|label",
        b"https://x.com/a`code`",
        b"https://x.com/\x00",
        b"https://example.com/q?x=[a](https://evil.example)",
        b"\xff\xfe not utf-8",
    ],
    ids=[
        "empty",
        "only-blank-lines",
        "oversized-input",
        "oversized-url",
        "oversized-note",
        "http",
        "ftp",
        "no-scheme",
        "no-host",
        "empty-host",
        "text-before-url",
        "text-after-url",
        "tab-in-url",
        "angle-brackets",
        "pipe",
        "backtick",
        "control-character",
        "markdown-link-in-url",
        "not-utf8",
    ],
)
def test_parse_share_stdin_refuses_unusable_input(raw_stdin: bytes) -> None:
    with pytest.raises(InvalidShareError):
        parse_share_stdin(raw_stdin)


@pytest.mark.parametrize(
    "url, refused_character",
    [
        ("https://x.com/a<b", "'<'"),
        ("https://x.com/a b", "' '"),
        ("https://x.com/a[b]", "'['"),
        ("https://x.com/a`b", "'`'"),
    ],
    ids=["angle-bracket", "space", "square-bracket", "backtick"],
)
def test_a_refused_character_is_named(url: str, refused_character: str) -> None:
    with pytest.raises(InvalidShareError) as error_info:
        shared_link(url, None)

    assert str(error_info.value) == (
        f"the link has a character pan does not accept: {refused_character}"
    )


def test_input_at_the_limits_is_accepted() -> None:
    url = f"https://x.com/{'a' * (SHARE_URL_MAX_LENGTH - len('https://x.com/'))}"
    note = "n" * SHARE_NOTE_MAX_LENGTH

    assert shared_link(url, note) == SharedLink(url=url, note=note)


@pytest.mark.parametrize(
    "note, expected_note",
    [(None, ""), ("", ""), ("  do this \n and that  ", "do this\nand that")],
    ids=["no-note", "empty-note", "note-lines-stripped"],
)
def test_shared_link_from_arguments(note: str | None, expected_note: str) -> None:
    assert shared_link(_URL, note) == SharedLink(url=_URL, note=expected_note)


@pytest.mark.parametrize(
    "share, channels, error",
    [
        (None, ["*"], ShareNotConfiguredError),
        ({"channel": _CHANNEL, "author": "U9999WXYZ"}, ["*"], UnauthorizedSenderError),
        (_SHARE, ["C9999WXYZ"], UnauthorizedSenderError),
    ],
    ids=["no-share-section", "author-not-in-allowlist", "author-not-allowed-in-channel"],
)
def test_share_target_refuses_a_missing_or_disallowed_share(
    tmp_path: Path, share: dict[str, str] | None, channels: list[str], error: type[Exception]
) -> None:
    with pytest.raises(error):
        share_target(_config(tmp_path, share=share, channels=channels))


@pytest.mark.parametrize("channels", [["*"], [_CHANNEL]], ids=["wildcard", "named-channel"])
def test_share_target_is_the_configured_share(tmp_path: Path, channels: list[str]) -> None:
    config = _config(tmp_path, share=_SHARE, channels=channels)

    assert share_target(config) == ShareConfig(channel=_CHANNEL, author=_AUTHOR)


@pytest.mark.parametrize(
    "link, expected_post, expected_raw_text",
    [
        (
            SharedLink(url=_URL, note=""),
            f"Shared from phone: <{_URL}>",
            _URL,
        ),
        (
            SharedLink(url=_URL, note="summarise this\nthen open an issue"),
            f"Shared from phone: <{_URL}>\n> summarise this\n> then open an issue",
            f"summarise this\nthen open an issue\n{_URL}",
        ),
        (
            SharedLink(url=f"{_URL}?s=20&t=ab", note="ping <!channel> & go"),
            f"Shared from phone: <{_URL}?s=20&t=ab>\n> ping &lt;!channel&gt; &amp; go",
            f"ping <!channel> & go\n{_URL}?s=20&t=ab",
        ),
        (
            SharedLink(url=_URL, note="tell [all](!channel) and [x](@U0123ABCD)"),
            f"Shared from phone: <{_URL}>\n> tell [all](!channel) and [x](@U0123ABCD)",
            f"tell [all](!channel) and [x](@U0123ABCD)\n{_URL}",
        ),
        (
            SharedLink(url="https://en.wikipedia.org/wiki/Pan_(god)", note=""),
            "Shared from phone: <https://en.wikipedia.org/wiki/Pan_(god)>",
            "https://en.wikipedia.org/wiki/Pan_(god)",
        ),
    ],
    ids=[
        "url-only",
        "with-note",
        "note-cannot-mention",
        "markdown-mention-in-note-stays-text",
        "parentheses-in-url",
    ],
)
def test_share_link_posts_a_new_thread_and_queues_the_request(
    link: SharedLink, expected_post: str, expected_raw_text: str
) -> None:
    slack = RecordingSlack()
    inbox = _RecordingInbox()

    conversation = share_link(
        link=link,
        share=ShareConfig(channel=_CHANNEL, author=_AUTHOR),
        slack=slack,
        inbox_store=inbox,
        clock=_FixedClock(),
        id_gen=_CountingIdGen(),
    )

    assert slack.new_threads == [(_CHANNEL, expected_post)]
    assert slack.posts == []
    assert conversation == Conversation.slack("1700000000.000001", _CHANNEL)
    assert inbox.items == [
        InboxItem(
            id="share-id1",
            author=_AUTHOR,
            conversation=conversation,
            is_thread_reply=False,
            raw_text=expected_raw_text,
            received_at=_NOW,
            mentioned=True,
        )
    ]


def test_a_failed_post_queues_nothing() -> None:
    slack = RecordingSlack()
    slack.new_thread_error = SlackPostError("boom")
    inbox = _RecordingInbox()

    with pytest.raises(SlackPostError):
        share_link(
            link=SharedLink(url=_URL, note=""),
            share=ShareConfig(channel=_CHANNEL, author=_AUTHOR),
            slack=slack,
            inbox_store=inbox,
            clock=_FixedClock(),
            id_gen=_CountingIdGen(),
        )

    assert inbox.items == []


class _FailingInbox(_RecordingInbox):
    def append(self, item: InboxItem) -> None:
        raise InboxError(f"failed to append inbox item id={item.id}")


@pytest.mark.parametrize(
    "reply_fails, expected_replies",
    [
        (
            False,
            [
                (
                    _CHANNEL,
                    "1700000000.000001",
                    "I couldn't queue this request. Mention @pan in this thread to try again.",
                )
            ],
        ),
        (True, []),
    ],
    ids=["reply-posted", "reply-fails-too"],
)
def test_a_post_that_cannot_be_queued_says_so_in_its_thread(
    *, reply_fails: bool, expected_replies: list[tuple[str, str, str]]
) -> None:
    slack = _FailingReplySlack() if reply_fails else RecordingSlack()

    with pytest.raises(ShareNotQueuedError) as error_info:
        share_link(
            link=SharedLink(url=_URL, note=""),
            share=ShareConfig(channel=_CHANNEL, author=_AUTHOR),
            slack=slack,
            inbox_store=_FailingInbox(),
            clock=_FixedClock(),
            id_gen=_CountingIdGen(),
        )

    assert error_info.value.conversation == Conversation.slack("1700000000.000001", _CHANNEL)
    assert len(slack.new_threads) == 1
    assert slack.posts == expected_replies


class _FailingReplySlack(RecordingSlack):
    def post_message(self, channel: str, thread_ts: str, text: str) -> None:
        raise SlackPostError("reply failed")


@pytest.mark.parametrize(
    "permalinks, expected_line",
    [
        (
            {"1700000000.000001": "https://example.slack.com/archives/C0123ABCD/p1"},
            "https://example.slack.com/archives/C0123ABCD/p1",
        ),
        ({}, f"{_CHANNEL} 1700000000.000001"),
    ],
    ids=["permalink", "no-permalink"],
)
def test_share_reply_line_is_the_permalink_or_the_channel_and_ts(
    permalinks: dict[str, str], expected_line: str
) -> None:
    slack = RecordingSlack()
    slack.permalinks = permalinks

    line = share_reply_line(slack, Conversation.slack("1700000000.000001", _CHANNEL))

    assert line == expected_line


@pytest.fixture
def share_logger_capture(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    logger = logging.getLogger("pan.frontend.share")
    logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)


@pytest.mark.usefixtures("share_logger_capture")
def test_share_logs_neither_the_link_nor_the_note(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="pan.frontend.share"):
        share_link(
            link=SharedLink(url=_URL, note="secret plans"),
            share=ShareConfig(channel=_CHANNEL, author=_AUTHOR),
            slack=RecordingSlack(),
            inbox_store=_RecordingInbox(),
            clock=_FixedClock(),
            id_gen=_CountingIdGen(),
        )

    assert caplog.records
    assert all(
        "x.com" not in record.getMessage() and "secret" not in record.getMessage()
        for record in caplog.records
    )


@pytest.fixture
def auth_logger_capture(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    loggers = [
        logging.getLogger(name) for name in ("pan.frontend.share", "pan.frontend.gateway.auth")
    ]
    for logger in loggers:
        logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeHandler(caplog.handler)


@pytest.mark.usefixtures("auth_logger_capture")
def test_a_disallowed_author_is_logged_as_a_refused_share(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config(tmp_path, share=_SHARE, channels=["C9999WXYZ"])

    with caplog.at_level(logging.DEBUG), pytest.raises(UnauthorizedSenderError):
        share_target(config)

    messages = [record.getMessage() for record in caplog.records]
    assert any("share refused" in message for message in messages)
    assert not any("dropped" in message for message in messages)


def _use(
    monkeypatch: pytest.MonkeyPatch, config: PanConfig, slack: RecordingSlack | None = None
) -> RecordingSlack:
    recording = slack if slack is not None else RecordingSlack()
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    monkeypatch.setattr(wiring, "build_slack_adapter", lambda config, clock: recording)
    return recording


@pytest.mark.parametrize(
    "arguments, stdin, expected_raw_text",
    [
        (["share", "--stdin"], f"{_URL}\nsummarise it\n", f"summarise it\n{_URL}"),
        (["share", _URL, "--note", "summarise it"], None, f"summarise it\n{_URL}"),
        (["share", _URL], None, _URL),
    ],
    ids=["stdin", "arguments-with-note", "arguments-url-only"],
)
def test_pan_share_posts_queues_and_prints_the_thread_link(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    arguments: list[str],
    stdin: str | None,
    expected_raw_text: str,
) -> None:
    config = _config(tmp_path, share=_SHARE, channels=["*"])
    slack = _use(monkeypatch, config)
    slack.permalinks = {"1700000000.000001": "https://example.slack.com/archives/C0123ABCD/p1"}

    result = runner.invoke(cli.app, arguments, input=stdin)

    assert result.exit_code == 0, result.output
    assert result.output == "https://example.slack.com/archives/C0123ABCD/p1\n"
    assert [channel for channel, _text in slack.new_threads] == [_CHANNEL]
    (item,) = FileInboxStore(config.paths.inbox).drain()
    assert item.author == _AUTHOR
    assert item.conversation == Conversation.slack("1700000000.000001", _CHANNEL)
    assert item.is_thread_reply is False
    assert item.mentioned is True
    assert item.raw_text == expected_raw_text
    assert item.id.startswith("share-")


@pytest.mark.parametrize(
    "share, channels, arguments, stdin, expected_code",
    [
        (None, ["*"], ["share", _URL], None, 42),
        ({"channel": _CHANNEL, "author": "U9999WXYZ"}, ["*"], ["share", _URL], None, 10),
        (_SHARE, ["C9999WXYZ"], ["share", "--stdin"], f"{_URL}\n", 10),
        (_SHARE, ["*"], ["share", "--stdin"], "not a link\n", 41),
        (_SHARE, ["*"], ["share", "http://x.com/a"], None, 41),
        (_SHARE, ["*"], ["share"], None, 41),
        (_SHARE, ["*"], ["share", _URL, "--stdin"], f"{_URL}\n", 41),
        (_SHARE, ["*"], ["share", "--stdin", "--note", "hi"], f"{_URL}\n", 41),
    ],
    ids=[
        "no-share-config",
        "author-not-allowed",
        "author-not-in-channel",
        "stdin-not-a-link",
        "argument-not-https",
        "no-link",
        "url-and-stdin",
        "note-and-stdin",
    ],
)
def test_pan_share_refusals_post_and_queue_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    share: dict[str, str] | None,
    channels: list[str],
    arguments: list[str],
    stdin: str | None,
    expected_code: int,
) -> None:
    config = _config(tmp_path, share=share, channels=channels)
    slack = _use(monkeypatch, config)
    monkeypatch.setattr("sys.argv", ["pan", *arguments])
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", _BinaryStdin(stdin.encode()))

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == expected_code
    assert slack.new_threads == []
    assert slack.posts == []
    assert FileInboxStore(config.paths.inbox).drain() == []


def test_pan_share_that_cannot_queue_prints_the_thread_link_and_exits_43(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, share=_SHARE, channels=["*"])
    # A file where the inbox folder should be: the append cannot create it.
    config.paths.inbox.write_text("not a folder")
    slack = _use(monkeypatch, config)
    slack.permalinks = {"1700000000.000001": "https://example.slack.com/archives/C0123ABCD/p1"}
    monkeypatch.setattr("sys.argv", ["pan", "share", _URL])

    with pytest.raises(SystemExit) as exit_info:
        cli.main()

    assert exit_info.value.code == 43
    assert capsys.readouterr().out == "https://example.slack.com/archives/C0123ABCD/p1\n"
    assert [text for _channel, _thread, text in slack.posts] == [
        "I couldn't queue this request. Mention @pan in this thread to try again."
    ]


class _BinaryStdin:
    # What `pan share --stdin` reads: the bytes under sys.stdin.
    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)


def test_a_shared_link_passes_the_item_gates_as_the_persons_newest_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _config(tmp_path, share=_SHARE, channels=["*"])
    _use(monkeypatch, config)
    result = runner.invoke(cli.app, ["share", "--stdin"], input=f"{_URL}\nsend to docs-bot\n")
    assert result.exit_code == 0, result.output
    drained_log = FileDrainedLog(drained_log_path(config.paths.threads))

    (entry,) = drain_inbox(
        inbox_store=FileInboxStore(config.paths.inbox),
        thread_map=FileThreadMap(config.paths.threads, _FixedClock()),
        confirmations=FilePendingConfirmations(confirmations_path(config.paths.threads)),
        drained_log=drained_log,
        clock=_FixedClock(),
    )

    conversation = Conversation.slack(entry.item.thread_ts, _CHANNEL)
    item = newest_drained_item(drained_log, entry.item.id, conversation)
    assert item is not None
    assert entry.item.slack_user == _AUTHOR
    assert entry.text == f"send to docs-bot\n{_URL}"
    named = require_named_target(
        item,
        action="send",
        item_id=entry.item.id,
        target="docs-bot",
        requester=_AUTHOR,
        conversation=conversation,
        open_reporter=lambda: pytest.fail("a usable item reports nothing"),
    )
    assert named == item
