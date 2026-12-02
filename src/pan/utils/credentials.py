from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from pan.core.errors import CredentialsError
from pan.core.models import SlackCredentials, TelegramCredentials
from pan.utils.logging import initialise_logger

logger = initialise_logger(__name__)

DEFAULT_CREDENTIALS_PATH = Path.home() / ".pan" / "credentials.json"
# The key of the Telegram bot token in the credentials file, next to the two Slack tokens.
TELEGRAM_TOKEN_KEY = "telegram_bot_token"

# Any group- or other-permission bit means the file is readable beyond the owner.
_GROUP_AND_OTHER_BITS = 0o077


def _stored_tokens(credentials_path: Path) -> dict[str, Any]:
    # The tokens already in the file, so saving one never drops the others. A missing or
    # unreadable file holds none: saving starts it afresh (that is how a broken file is fixed).
    try:
        stored = json.loads(credentials_path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning(
            f"credentials file unreadable, saving a fresh one: {type(e).__name__} "
            f"path={credentials_path}"
        )
        return {}
    return stored if isinstance(stored, dict) else {}


def _merge_save(updates: dict[str, str], path: Path | None) -> None:
    credentials_path = path if path is not None else DEFAULT_CREDENTIALS_PATH
    credentials_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**_stored_tokens(credentials_path), **updates}

    # Write the secret to a fresh temp file that is 0600 from the instant it is
    # created (O_EXCL refuses to open an existing path, so a truncated pre-existing
    # loose-perm file — or a planted symlink — can never receive the token bytes),
    # then atomically swap it into place with Path.replace, which carries the temp
    # file's 0600 mode. This closes the write-window race a create-then-chmod on the
    # destination would leave open when the destination already existed at looser perms.
    temp_path = credentials_path.with_name(credentials_path.name + ".tmp")
    temp_path.unlink(missing_ok=True)
    descriptor = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as credentials_file:
            json.dump(payload, credentials_file)
        temp_path.replace(credentials_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise

    logger.info(f"credentials saved keys={sorted(updates)} path={credentials_path}")


def save_credentials(credentials: SlackCredentials, path: Path | None = None) -> None:
    # The Slack tokens; any Telegram token already saved is kept.
    _merge_save(
        {
            "bot_token": credentials.bot_token.get_secret_value(),
            "app_token": credentials.app_token.get_secret_value(),
        },
        path,
    )


def save_telegram_credentials(credentials: TelegramCredentials, path: Path | None = None) -> None:
    # The Telegram bot token; any Slack tokens already saved are kept.
    _merge_save({TELEGRAM_TOKEN_KEY: credentials.bot_token.get_secret_value()}, path)


def _read_raw(path: Path | None) -> tuple[Path, Any]:
    credentials_path = path if path is not None else DEFAULT_CREDENTIALS_PATH

    try:
        raw_text = credentials_path.read_text()
    except FileNotFoundError as error:
        raise CredentialsError(f"credentials file not found: {credentials_path}") from error

    mode = stat.S_IMODE(credentials_path.stat().st_mode)
    if mode & _GROUP_AND_OTHER_BITS:
        logger.warning(
            f"credentials file has loose permissions mode={mode:#o} path={credentials_path}"
        )

    try:
        return credentials_path, json.loads(raw_text)
    except json.JSONDecodeError as error:
        raise CredentialsError(f"credentials file is malformed: {credentials_path}") from error


def load_credentials(path: Path | None = None) -> SlackCredentials:
    credentials_path, raw_credentials = _read_raw(path)
    try:
        return SlackCredentials.model_validate(raw_credentials)
    except ValidationError as error:
        raise CredentialsError(f"credentials file is malformed: {credentials_path}") from error


def load_telegram_credentials(path: Path | None = None) -> TelegramCredentials:
    # CredentialsError (exit 12) when no Telegram token is saved: run
    # `pan config set-telegram-token`.
    credentials_path, raw_credentials = _read_raw(path)
    token = raw_credentials.get(TELEGRAM_TOKEN_KEY) if isinstance(raw_credentials, dict) else None
    if not isinstance(token, str) or not token:
        raise CredentialsError(
            f"no Telegram bot token in {credentials_path}; run pan config set-telegram-token"
        )
    return TelegramCredentials.model_validate({"bot_token": token})
