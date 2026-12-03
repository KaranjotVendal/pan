from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from inbox_fakes import FakeInboxDirectory
from project_map_fakes import FakeProjectMapSource
from pydantic import SecretStr
from reporter_fakes import RecordingReporter
from slack_fakes import RecordingSlack
from telegram_fakes import (
    OWNER_CHAT_ID,
    OWNER_PLACE,
    OWNER_USER_ID,
    FakeTelegramAdapter,
    MemoryAttachmentStore,
    MemoryReplyIndex,
)
from terminal_host_fakes import FakeTerminalHost, make_terminal
from typer.testing import CliRunner

import pan.frontend.cli as cli
import pan.frontend.wiring as wiring
from pan.backend.confirmations import FilePendingConfirmations, confirmations_path
from pan.core.errors import (
    ConfigMissingError,
    CredentialsError,
    DiscardNotRequestedError,
    NoExactMatchError,
    TelegramPostError,
    UnansweredQuestionError,
)
from pan.core.events import AnswerReady, ThreadNotice, ThreadNoticeReason
from pan.core.models import (
    ConfirmationCandidate,
    Conversation,
    InboxItem,
    PanConfig,
    PendingConfirmation,
    SlackCredentials,
    TelegramConfig,
    ThreadRecord,
    ThreadSource,
)
from pan.data.attachments import FileAttachmentStore, attachments_path
from pan.data.drained import FileDrainedLog, drained_log_path
from pan.data.inbox import FileInboxStore
from pan.data.reply_index import FileReplyIndex, reply_index_path
from pan.data.threadmap import FileThreadMap
from pan.frontend.slack_render import UNUSABLE_ITEM_REPLY
from pan.frontend.telegram.adapter import (
    IncomingTelegramCallback,
    IncomingTelegramMessage,
    TelegramMessageKind,
)
from pan.frontend.telegram.gateway import TelegramGateway
from pan.utils.clock import SystemClock
from pan.utils.credentials import (
    load_credentials,
    load_telegram_credentials,
    save_credentials,
)

runner = CliRunner()

_ROOT = "100"
_TELEGRAM = Conversation.telegram(_ROOT, OWNER_CHAT_ID)
_FAKE_TELEGRAM_TOKEN = "000000:fake-cli-telegram-token"


def _config(tmp_path: Path, *, telegram: bool = True) -> PanConfig:
    return PanConfig.model_validate(
        {
            "orchestrator": {"cwd": str(tmp_path / "pan"), "worktree_base": str(tmp_path / "wt")},
            "paths": {
                "inbox": str(tmp_path / "inbox"),
                "threads": str(tmp_path / "threads.json"),
                "credentials": str(tmp_path / "creds.json"),
            },
            **({"telegram": {"owner_user_id": OWNER_USER_ID}} if telegram else {}),
        }
    )


def _use_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, telegram: bool = True
) -> PanConfig:
    config = _config(tmp_path, telegram=telegram)
    monkeypatch.setattr(wiring, "load_config", lambda: config)
    monkeypatch.setattr(wiring, "HerdrmapProjectMapSource", FakeProjectMapSource)
    return config


def _use_telegram(monkeypatch: pytest.MonkeyPatch) -> FakeTelegramAdapter:
    adapter = FakeTelegramAdapter()
    monkeypatch.setattr(wiring, "build_telegram_adapter", lambda config: adapter)
    return adapter


def _use_slack(monkeypatch: pytest.MonkeyPatch) -> RecordingSlack:
    slack = RecordingSlack()
    monkeypatch.setattr(wiring, "build_slack_adapter", lambda config, clock: slack)
    return slack


def _host() -> FakeTerminalHost:
    terminal_host = FakeTerminalHost()
    terminal_host.add(make_terminal("t12", name="pan-backend"))
    return terminal_host


def _refuse_to_build(*_args: object) -> Any:
    raise AssertionError("this adapter must not be built")


def test_routing_reporter_picks_the_reporter_for_the_conversations_source() -> None:
    slack_reporter, telegram_reporter = RecordingReporter(), RecordingReporter()
    reporter = wiring.RoutingReporter(lambda: slack_reporter, lambda: telegram_reporter)
    slack_thread = Conversation.slack("1700000000.000100", "C000TEST")
    x_post = Conversation(source=ThreadSource.X, id="1800000000")

    for conversation in (_TELEGRAM, slack_thread, x_post):
        reporter.report(conversation, AnswerReady(text="hi"))

    assert [conversation for conversation, _event in telegram_reporter.reports] == [_TELEGRAM]
    assert [conversation for conversation, _event in slack_reporter.reports] == [
        slack_thread,
        x_post,
    ]


@pytest.mark.parametrize(
    "conversation, unbuilt_builder",
    [
        (_TELEGRAM, "build_slack_adapter"),
        (Conversation.slack("1700000000.000100", "C000TEST"), "build_telegram_adapter"),
    ],
    ids=["telegram-never-loads-slack", "slack-never-loads-telegram"],
)
def test_a_report_builds_only_its_own_sources_adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    conversation: Conversation,
    unbuilt_builder: str,
) -> None:
    _use_config(monkeypatch, tmp_path)
    _use_telegram(monkeypatch)
    _use_slack(monkeypatch)
    monkeypatch.setattr(wiring, unbuilt_builder, _refuse_to_build)

    wiring.load_wiring().reporter.report(
        conversation, ThreadNotice(reason=ThreadNoticeReason.NOT_SENT)
    )


@pytest.mark.parametrize("command", ["post", "slack-post"])
def test_post_sends_to_the_conversations_own_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str
) -> None:
    _use_config(monkeypatch, tmp_path)
    telegram = _use_telegram(monkeypatch)
    slack = _use_slack(monkeypatch)

    telegram_result = runner.invoke(
        cli.app, [command, "--thread", _ROOT, "--channel", OWNER_PLACE, "--text", "Which repo?"]
    )
    slack_result = runner.invoke(
        cli.app,
        [
            command,
            "--thread",
            "1700000000.000100",
            "--channel",
            "C000TEST",
            "--text",
            "Which repo?",
        ],
    )

    assert (telegram_result.exit_code, slack_result.exit_code) == (0, 0)
    assert [(sent.chat_id, sent.reply_to, sent.text) for sent in telegram.sent] == [
        (OWNER_CHAT_ID, 100, "Which repo?")
    ]
    assert slack.posts == [("C000TEST", "1700000000.000100", "Which repo?")]


def _drain_telegram_item(config: PanConfig, text: str, item_id: str = "telegram-1") -> None:
    FileDrainedLog(drained_log_path(config.paths.threads)).record(
        [
            InboxItem(
                id=item_id,
                author=str(OWNER_USER_ID),
                conversation=_TELEGRAM,
                is_thread_reply=False,
                raw_text=text,
                received_at=datetime.now(UTC),
            )
        ],
        datetime.now(UTC),
    )


def _tie_telegram_record(config: PanConfig) -> None:
    now = datetime.now(UTC)
    FileThreadMap(config.paths.threads, SystemClock()).tie(
        ThreadRecord(
            conversation=_TELEGRAM,
            terminal_name="pan-task",
            terminal_address="t12",
            worktree_path=config.orchestrator.worktree_base / "task",
            requester=str(OWNER_USER_ID),
            created_at=now,
            updated_at=now,
        )
    )


_OTHER_CHAT = "tg:5678"
_SLACK_CHANNEL = "C000TEST"


def _gate_command(command: str, channel: str) -> list[str]:
    in_conversation = ["--thread", _ROOT, "--channel", channel]
    return {
        "relay": ["relay", "pan-backend", "hi", *in_conversation, "--item", "telegram-1"],
        "send": [
            "send",
            *in_conversation,
            "--to",
            "pan-backend",
            "--task",
            "hi",
            "--requester",
            str(OWNER_USER_ID),
            "--item",
            "telegram-1",
        ],
        "propose": [
            "propose",
            *in_conversation,
            "--to",
            "backend",
            "--task",
            "hi",
            "--requester",
            str(OWNER_USER_ID),
            "--item",
            "telegram-1",
        ],
        "done": ["done", *in_conversation, "--discard", "--item", "telegram-1"],
    }[command]


_GATE_TEXTS = {
    "relay": "relay pan-backend hi",
    "send": "to pan-backend: hi",
    "propose": "to backend: hi",
    "done": "done --discard",
}
_GATE_ERRORS = {
    "relay": NoExactMatchError,
    "send": NoExactMatchError,
    "propose": NoExactMatchError,
    "done": DiscardNotRequestedError,
}


@pytest.mark.parametrize("command", ["relay", "send", "propose", "done"])
@pytest.mark.parametrize(
    "channel", [_OTHER_CHAT, _SLACK_CHANNEL], ids=["other-chat", "slack-channel"]
)
def test_every_gate_refuses_a_telegram_item_named_from_another_conversation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, channel: str
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drain_telegram_item(config, _GATE_TEXTS[command])
    _tie_telegram_record(config)
    terminal_host = _host()
    monkeypatch.setattr(wiring, "build_terminal_host", lambda kind: terminal_host)
    telegram = _use_telegram(monkeypatch)
    slack = _use_slack(monkeypatch)

    result = runner.invoke(cli.app, _gate_command(command, channel))

    assert isinstance(result.exception, _GATE_ERRORS[command])
    assert terminal_host.sent == []
    assert terminal_host.removed == []
    # The refusal is said where the command named, never in the person's own chat.
    refusals = telegram.texts() if channel.startswith("tg:") else slack.texts()
    assert refusals == [UNUSABLE_ITEM_REPLY]
    assert all(sent.chat_id != OWNER_CHAT_ID for sent in telegram.sent)


def test_a_gate_passes_a_telegram_item_named_from_its_own_chat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _drain_telegram_item(config, _GATE_TEXTS["relay"])
    terminal_host = _host()
    monkeypatch.setattr(wiring, "build_terminal_host", lambda kind: terminal_host)
    _use_telegram(monkeypatch)

    result = runner.invoke(cli.app, _gate_command("relay", OWNER_PLACE))

    assert result.exit_code == 0, result.output
    assert terminal_host.sent == [("t12", "hi")]


def test_handoff_in_a_telegram_chat_has_no_thread_link(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _use_telegram(monkeypatch)
    monkeypatch.setattr(wiring, "build_slack_adapter", _refuse_to_build)

    assert cli.thread_link(wiring.Wiring(config), _TELEGRAM) is None


def test_telegram_whoami_prints_the_sender_ids_it_saw(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path, telegram=False)

    class _Bot:
        def recent_sender_ids(self) -> list[int]:
            return [99, OWNER_USER_ID]

    monkeypatch.setattr(wiring, "build_telegram_adapter", lambda config: _Bot())

    result = runner.invoke(cli.app, ["telegram", "whoami"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "user ids that sent the bot a message:",
        "99",
        str(OWNER_USER_ID),
    ]


def test_telegram_whoami_with_no_messages_says_to_send_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path, telegram=False)

    class _Bot:
        def recent_sender_ids(self) -> list[int]:
            return []

    monkeypatch.setattr(wiring, "build_telegram_adapter", lambda config: _Bot())

    result = runner.invoke(cli.app, ["telegram", "whoami"])

    assert result.exit_code == 0
    assert "send the bot a message" in result.output


def test_set_telegram_token_keeps_the_slack_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    save_credentials(
        SlackCredentials(bot_token=SecretStr("xoxb-fake"), app_token=SecretStr("xapp-fake")),
        config.paths.credentials,
    )

    result = runner.invoke(
        cli.app, ["config", "set-telegram-token"], input=f"{_FAKE_TELEGRAM_TOKEN}\n"
    )

    assert result.exit_code == 0, result.output
    assert _FAKE_TELEGRAM_TOKEN not in result.output
    saved = load_telegram_credentials(config.paths.credentials)
    assert saved.bot_token.get_secret_value() == _FAKE_TELEGRAM_TOKEN
    assert load_credentials(config.paths.credentials).app_token.get_secret_value() == "xapp-fake"


def test_config_show_says_whether_the_telegram_token_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    config.paths.credentials.write_text(json.dumps({"telegram_bot_token": _FAKE_TELEGRAM_TOKEN}))

    result = runner.invoke(cli.app, ["config", "show"])

    assert result.exit_code == 0, result.output
    assert _FAKE_TELEGRAM_TOKEN not in result.output
    assert "telegram token: set" in result.output


def _exit_code(monkeypatch: pytest.MonkeyPatch, arguments: list[str]) -> int | str | None:
    monkeypatch.setattr(sys, "argv", ["pan", *arguments])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    return exit_info.value.code


def test_the_telegram_gateway_needs_the_telegram_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_config(monkeypatch, tmp_path, telegram=False)

    assert _exit_code(monkeypatch, ["telegram-gateway"]) == 11


@pytest.mark.parametrize(
    "error, expected_code",
    [(TelegramPostError("send failed: NetworkError"), 44), (CredentialsError("no token"), 12)],
)
def test_telegram_failures_exit_with_their_codes(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected_code: int
) -> None:
    def raise_error(**_kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(cli, "app", raise_error)

    assert _exit_code(monkeypatch, []) == expected_code


def test_require_telegram_config_names_the_key_to_add(tmp_path: Path) -> None:
    with pytest.raises(ConfigMissingError, match="owner_user_id"):
        wiring.require_telegram_config(_config(tmp_path, telegram=False))
    assert wiring.require_telegram_config(_config(tmp_path)) == TelegramConfig(
        owner_user_id=OWNER_USER_ID
    )


@pytest.mark.parametrize(
    "typed", ["done --discard", "@pan done --discard", "@PAN done \u2014discard"]
)
def test_done_discard_typed_in_telegram_passes_the_gate_end_to_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, typed: str
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_telegram_record(config)
    _use_telegram(monkeypatch)
    monkeypatch.setattr(wiring, "build_terminal_host", lambda kind: FakeTerminalHost())
    gateway = TelegramGateway(
        FakeTelegramAdapter(),
        FileInboxStore(config.paths.inbox),
        MemoryReplyIndex(),
        SystemClock(),
        attachments=MemoryAttachmentStore(),
        confirmations=FilePendingConfirmations(confirmations_path(config.paths.threads)),
        live_conversations=list,
        owner_user_id=OWNER_USER_ID,
    )
    gateway.handle_message(
        IncomingTelegramMessage(
            update_id=9001,
            message_id=130,
            chat_id=OWNER_CHAT_ID,
            chat_type="private",
            sender_id=OWNER_USER_ID,
            kind=TelegramMessageKind.TEXT,
            text=typed,
            reply_to_message_id=int(_ROOT),
            bot_username="pan_test_bot",
        )
    )
    captured: dict[str, Any] = {}
    monkeypatch.setattr(cli, "done_thread", lambda **kwargs: captured.update(kwargs))

    drained = runner.invoke(cli.app, ["inbox", "drain", "--json"])
    (entry,) = json.loads(drained.output)
    result = runner.invoke(
        cli.app,
        [
            "done",
            "--thread",
            entry["item"]["thread_ts"],
            "--channel",
            entry["item"]["channel"],
            "--discard",
            "--item",
            entry["item"]["id"],
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["conversation"] == _TELEGRAM
    assert captured["discard"] is True


def _missing_credentials(*_args: object) -> Any:
    raise CredentialsError("no Telegram bot token")


@pytest.mark.parametrize(
    "command, payload_fields",
    [
        ("stop", {"hook_event_name": "Stop", "transcript_path": None}),
        (
            "notification",
            {
                "hook_event_name": "Notification",
                "notification_type": "permission_prompt",
                "message": "need input",
            },
        ),
    ],
)
def test_a_completion_hook_without_the_chats_credentials_fails_before_changing_anything(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: str,
    payload_fields: dict[str, Any],
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_telegram_record(config)
    monkeypatch.setattr(wiring, "build_telegram_adapter", _missing_credentials)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    tied = thread_map.get(_TELEGRAM)
    payload = json.dumps({**payload_fields, "cwd": str(config.orchestrator.worktree_base / "task")})

    result = runner.invoke(cli.app, ["hook", command], input=payload)

    assert isinstance(result.exception, CredentialsError)
    assert thread_map.get(_TELEGRAM) == tied


def test_a_plain_yes_after_pans_question_answers_it_in_that_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    reply_index = FileReplyIndex(reply_index_path(config.paths.threads))
    asked_at = datetime.now(UTC)
    reply_index.record(_TELEGRAM, _ROOT, sent_by_pan=False, now=asked_at)
    reply_index.record(_TELEGRAM, "500", sent_by_pan=True, now=asked_at)
    FilePendingConfirmations(confirmations_path(config.paths.threads)).put(
        PendingConfirmation(
            conversation=_TELEGRAM,
            selector="backend",
            task="hi",
            requester=str(OWNER_USER_ID),
            candidates=[
                ConfirmationCandidate(address="t12", name="pan-backend", cwd=tmp_path, label="b")
            ],
            created_at=asked_at,
        )
    )
    gateway = TelegramGateway(
        FakeTelegramAdapter(),
        FileInboxStore(config.paths.inbox),
        reply_index,
        SystemClock(),
        attachments=MemoryAttachmentStore(),
        confirmations=FilePendingConfirmations(confirmations_path(config.paths.threads)),
        live_conversations=list,
        owner_user_id=OWNER_USER_ID,
    )

    gateway.handle_message(
        IncomingTelegramMessage(
            update_id=9002,
            message_id=131,
            chat_id=OWNER_CHAT_ID,
            chat_type="private",
            sender_id=OWNER_USER_ID,
            kind=TelegramMessageKind.TEXT,
            text="yes",
        )
    )
    drained = runner.invoke(cli.app, ["inbox", "drain", "--json"])

    (entry,) = json.loads(drained.output)
    assert (entry["item"]["thread_ts"], entry["item"]["channel"]) == (_ROOT, OWNER_PLACE)
    assert entry["item"]["is_thread_reply"] is True
    assert entry["open_question"]["answered_by_requester"] is True
    assert entry["open_question"]["answer_text"] == "yes"


@pytest.mark.parametrize(
    "tapped, choice, expected_sent",
    [("pan:2", "2", True), ("pan:none", "2", False), ("pan:1", "2", False)],
    ids=["tapped-2-confirms-2", "tapped-none-refuses", "tapped-1-does-not-confirm-2"],
)
def test_a_tapped_answer_passes_pan_confirm_exactly_as_a_typed_one(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tapped: str,
    choice: str,
    expected_sent: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _use_telegram(monkeypatch)
    terminal_host = FakeTerminalHost()
    terminal_host.add(make_terminal("t12", name="pan-backend"))
    terminal_host.add(make_terminal("t13", name="pan-docs"))
    monkeypatch.setattr(wiring, "build_terminal_host", lambda kind: terminal_host)
    monkeypatch.setattr(wiring, "ShellPlannotatorInboxAdapter", FakeInboxDirectory)
    reply_index = FileReplyIndex(reply_index_path(config.paths.threads))
    asked_at = datetime.now(UTC)
    reply_index.record(_TELEGRAM, _ROOT, sent_by_pan=False, now=asked_at)
    reply_index.record(_TELEGRAM, "501", sent_by_pan=True, now=asked_at)
    confirmations = FilePendingConfirmations(confirmations_path(config.paths.threads))
    confirmations.put(
        PendingConfirmation(
            conversation=_TELEGRAM,
            selector="pan",
            task="add the tests",
            requester=str(OWNER_USER_ID),
            candidates=[
                ConfirmationCandidate(
                    address="t12", name="pan-backend", cwd=Path("/tmp/x"), label="a"
                ),
                ConfirmationCandidate(
                    address="t13", name="pan-docs", cwd=Path("/tmp/x"), label="b"
                ),
            ],
            created_at=asked_at,
        )
    )
    gateway = TelegramGateway(
        FakeTelegramAdapter(),
        FileInboxStore(config.paths.inbox),
        reply_index,
        SystemClock(),
        attachments=MemoryAttachmentStore(),
        confirmations=confirmations,
        live_conversations=list,
        owner_user_id=OWNER_USER_ID,
    )

    gateway.handle_callback(
        IncomingTelegramCallback(
            update_id=9003,
            callback_id="cb-1",
            sender_id=OWNER_USER_ID,
            chat_id=OWNER_CHAT_ID,
            chat_type="private",
            message_id=501,
            message_text="Which session?",
            data=tapped,
        )
    )
    drained = runner.invoke(cli.app, ["inbox", "drain", "--json"])
    (entry,) = json.loads(drained.output)
    assert entry["open_question"]["answered_by_requester"] is True
    result = runner.invoke(
        cli.app, ["confirm", "--thread", _ROOT, "--channel", OWNER_PLACE, "--choice", choice]
    )

    if expected_sent:
        assert result.exit_code == 0, result.output
        assert [address for address, _text in terminal_host.sent] == ["t13"]
    else:
        # Exit 34 at the CLI's error boundary.
        assert isinstance(result.exception, UnansweredQuestionError)
        assert terminal_host.sent == []


_DONE = ["done", "--thread", _ROOT, "--channel", OWNER_PLACE]


@pytest.mark.parametrize(
    "command, record_changes, expected_kept",
    [
        (_DONE, {"tied": False}, False),
        (_DONE, {"started_by_pan": False}, True),
        (["stop", "--thread", _ROOT], {}, True),
        (["forget", "--thread", _ROOT, "--channel", OWNER_PLACE], {}, True),
    ],
    ids=[
        "done-without-a-session-deletes",
        "done-on-a-desk-session-keeps",
        "stop-keeps",
        "forget-keeps",
    ],
)
def test_only_done_deletes_a_requests_attachments(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    command: list[str],
    record_changes: dict[str, object],
    expected_kept: bool,
) -> None:
    config = _use_config(monkeypatch, tmp_path)
    _tie_telegram_record(config)
    thread_map = FileThreadMap(config.paths.threads, SystemClock())
    record = thread_map.get(_TELEGRAM)
    assert record is not None
    thread_map.put(record.model_copy(update=record_changes))
    _use_telegram(monkeypatch)
    monkeypatch.setattr(wiring, "build_terminal_host", lambda kind: FakeTerminalHost())
    store = FileAttachmentStore(attachments_path(config.paths.threads))
    attached = store.new_file(_TELEGRAM, "photo-100.jpg")
    other_request = store.new_file(Conversation.telegram("200", OWNER_CHAT_ID), "b.txt")

    result = runner.invoke(cli.app, command)

    assert result.exit_code == 0, result.output
    assert attached.exists() is expected_kept
    assert other_request.exists()
