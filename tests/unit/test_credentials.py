from __future__ import annotations

import json
import logging
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from pan.core.errors import CredentialsError
from pan.core.models import SlackCredentials, TelegramCredentials
from pan.utils.credentials import (
    load_credentials,
    load_telegram_credentials,
    save_credentials,
    save_telegram_credentials,
)

FAKE_BOT_TOKEN = "xoxb-fake-bot-000000-abcdef"
FAKE_APP_TOKEN = "xapp-fake-app-111111-uvwxyz"
FAKE_TELEGRAM_TOKEN = "000000:fake-telegram-token"


def _fake_credentials() -> SlackCredentials:
    return SlackCredentials(
        bot_token=SecretStr(FAKE_BOT_TOKEN),
        app_token=SecretStr(FAKE_APP_TOKEN),
    )


@pytest.fixture
def credentials_logger_capture(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    logger = logging.getLogger("pan.utils.credentials")
    logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)


def test_save_credentials_writes_mode_0600(tmp_path: Path) -> None:
    credentials_path = tmp_path / "credentials.json"

    save_credentials(_fake_credentials(), credentials_path)

    mode = stat.S_IMODE(credentials_path.stat().st_mode)
    assert mode == 0o600


def test_save_over_pre_existing_loose_file_ends_at_0600(tmp_path: Path) -> None:
    credentials_path = tmp_path / "credentials.json"
    credentials_path.write_text("{}")
    credentials_path.chmod(0o644)

    save_credentials(_fake_credentials(), credentials_path)

    assert stat.S_IMODE(credentials_path.stat().st_mode) == 0o600


def test_saved_credentials_round_trip_through_disk(tmp_path: Path) -> None:
    credentials_path = tmp_path / "credentials.json"
    save_credentials(_fake_credentials(), credentials_path)

    loaded = load_credentials(credentials_path)

    assert loaded.bot_token.get_secret_value() == FAKE_BOT_TOKEN
    assert loaded.app_token.get_secret_value() == FAKE_APP_TOKEN


def test_loaded_credentials_mask_tokens_in_repr_and_str(tmp_path: Path) -> None:
    credentials_path = tmp_path / "credentials.json"
    save_credentials(_fake_credentials(), credentials_path)

    loaded = load_credentials(credentials_path)

    for rendered in (repr(loaded), str(loaded)):
        assert FAKE_BOT_TOKEN not in rendered
        assert FAKE_APP_TOKEN not in rendered
        assert "**********" in rendered


def test_missing_file_raises_credentials_error(tmp_path: Path) -> None:
    with pytest.raises(CredentialsError):
        load_credentials(tmp_path / "absent.json")


def test_malformed_file_raises_credentials_error(tmp_path: Path) -> None:
    credentials_path = tmp_path / "credentials.json"
    credentials_path.write_text("{ not json")

    with pytest.raises(CredentialsError):
        load_credentials(credentials_path)


@pytest.mark.usefixtures("credentials_logger_capture")
def test_loose_permissions_load_but_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    credentials_path = tmp_path / "credentials.json"
    credentials_path.write_text(
        json.dumps({"bot_token": FAKE_BOT_TOKEN, "app_token": FAKE_APP_TOKEN})
    )
    credentials_path.chmod(0o644)

    with caplog.at_level(logging.WARNING, logger="pan.utils.credentials"):
        loaded = load_credentials(credentials_path)

    assert loaded.bot_token.get_secret_value() == FAKE_BOT_TOKEN
    assert any(record.levelno == logging.WARNING for record in caplog.records)
    # The warning must never carry a token value.
    for record in caplog.records:
        assert FAKE_BOT_TOKEN not in record.getMessage()
        assert FAKE_APP_TOKEN not in record.getMessage()


@pytest.mark.usefixtures("credentials_logger_capture")
def test_mode_0600_does_not_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    credentials_path = tmp_path / "credentials.json"
    save_credentials(_fake_credentials(), credentials_path)

    with caplog.at_level(logging.WARNING, logger="pan.utils.credentials"):
        load_credentials(credentials_path)

    assert not any(record.levelno == logging.WARNING for record in caplog.records)


def _fake_telegram_credentials() -> TelegramCredentials:
    return TelegramCredentials(bot_token=SecretStr(FAKE_TELEGRAM_TOKEN))


def _save_slack(path: Path) -> None:
    save_credentials(_fake_credentials(), path)


def _save_telegram(path: Path) -> None:
    save_telegram_credentials(_fake_telegram_credentials(), path)


@pytest.mark.parametrize(
    "first_save, second_save",
    [(_save_slack, _save_telegram), (_save_telegram, _save_slack)],
    ids=["telegram-after-slack", "slack-after-telegram"],
)
def test_saving_one_token_keeps_the_others(
    tmp_path: Path,
    first_save: Callable[[Path], None],
    second_save: Callable[[Path], None],
) -> None:
    credentials_path = tmp_path / "credentials.json"

    first_save(credentials_path)
    second_save(credentials_path)

    slack = load_credentials(credentials_path)
    assert slack.bot_token.get_secret_value() == FAKE_BOT_TOKEN
    assert slack.app_token.get_secret_value() == FAKE_APP_TOKEN
    telegram = load_telegram_credentials(credentials_path)
    assert telegram.bot_token.get_secret_value() == FAKE_TELEGRAM_TOKEN
    assert stat.S_IMODE(credentials_path.stat().st_mode) == 0o600


def test_saving_over_an_unreadable_file_starts_it_afresh(tmp_path: Path) -> None:
    credentials_path = tmp_path / "credentials.json"
    credentials_path.write_text("{ not json")

    _save_telegram(credentials_path)

    assert json.loads(credentials_path.read_text()) == {"telegram_bot_token": FAKE_TELEGRAM_TOKEN}


@pytest.mark.parametrize(
    "contents",
    [None, "{ not json", json.dumps({"bot_token": FAKE_BOT_TOKEN, "app_token": FAKE_APP_TOKEN})],
    ids=["missing-file", "malformed", "slack-only"],
)
def test_telegram_credentials_raise_when_the_token_is_not_set(
    tmp_path: Path, contents: str | None
) -> None:
    credentials_path = tmp_path / "credentials.json"
    if contents is not None:
        credentials_path.write_text(contents)

    with pytest.raises(CredentialsError):
        load_telegram_credentials(credentials_path)
