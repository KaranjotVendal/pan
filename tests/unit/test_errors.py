from __future__ import annotations

import pytest

from pan.core.errors import (
    ConfigMissingError,
    CredentialsError,
    InboxError,
    PanError,
    ReportError,
    ServiceError,
    SlackPostError,
    SpawnError,
    TargetBlockedError,
    TelegramFormatError,
    TelegramPostError,
    TerminalGoneError,
    TerminalHostError,
    TerminalNameTakenError,
    ThreadNotFoundError,
    UnauthorizedSenderError,
)


def test_pan_error_is_exception_subclass() -> None:
    assert issubclass(PanError, Exception)


@pytest.mark.parametrize(
    "exception_class",
    [
        UnauthorizedSenderError,
        ConfigMissingError,
        CredentialsError,
        InboxError,
        ThreadNotFoundError,
        SpawnError,
        TerminalHostError,
        SlackPostError,
        ServiceError,
    ],
)
def test_taxonomy_subclasses_pan_error(exception_class: type[PanError]) -> None:
    assert issubclass(exception_class, PanError)


@pytest.mark.parametrize(
    "exception_class", [TerminalGoneError, TargetBlockedError, TerminalNameTakenError]
)
def test_terminal_host_failure_kinds_subclass_terminal_host_error(
    exception_class: type[PanError],
) -> None:
    assert issubclass(exception_class, TerminalHostError)


@pytest.mark.parametrize("exception_class", [SlackPostError, TelegramPostError])
def test_each_reporters_failure_is_a_report_error(exception_class: type[PanError]) -> None:
    assert issubclass(exception_class, ReportError)
    assert issubclass(ReportError, PanError)


def test_a_refused_telegram_format_is_a_telegram_post_error() -> None:
    assert issubclass(TelegramFormatError, TelegramPostError)
