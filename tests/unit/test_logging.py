from __future__ import annotations

import logging
import os
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

from pan.frontend.gateway import slack_post
from pan.utils.logging import LOG_DIR, LOG_DIR_ENV, initialise_logger


def _unique_name() -> str:
    return f"pan.test.{uuid.uuid4().hex}"


def test_has_file_handler_at_debug_and_stderr_stream_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PAN_LOG_LEVEL", raising=False)
    logger = initialise_logger(_unique_name())

    file_handlers = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
    assert len(file_handlers) == 1
    assert file_handlers[0].level == logging.DEBUG

    stream_handlers = [
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    assert len(stream_handlers) == 1
    assert stream_handlers[0].stream is sys.stderr


def test_console_level_defaults_to_warning_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAN_LOG_LEVEL", raising=False)
    logger = initialise_logger(_unique_name())

    stream_handler = next(
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    )
    assert stream_handler.level == logging.WARNING


def test_console_level_follows_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAN_LOG_LEVEL", "DEBUG")
    logger = initialise_logger(_unique_name())

    stream_handler = next(
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    )
    assert stream_handler.level == logging.DEBUG


def test_invalid_env_falls_back_to_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAN_LOG_LEVEL", "NONSENSE")
    logger = initialise_logger(_unique_name())

    stream_handler = next(
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    )
    assert stream_handler.level == logging.WARNING


def test_idempotent_no_stacked_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAN_LOG_LEVEL", raising=False)
    name = _unique_name()
    first = initialise_logger(name)
    handler_count = len(first.handlers)
    second = initialise_logger(name)

    assert second is first
    assert len(second.handlers) == handler_count


def test_overwrite_level_adjusts_existing_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAN_LOG_LEVEL", raising=False)
    name = _unique_name()
    initialise_logger(name)
    logger = initialise_logger(name, overwrite_level=logging.ERROR)

    assert logger.level == logging.ERROR


def test_propagate_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAN_LOG_LEVEL", raising=False)
    logger = initialise_logger(_unique_name())

    assert logger.propagate is False


def test_file_handler_writes_into_the_log_dir_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path / "logs"))
    logger = initialise_logger(_unique_name())

    file_handler = next(h for h in logger.handlers if isinstance(h, logging.FileHandler))
    assert Path(file_handler.baseFilename) == tmp_path / "logs" / "pan.log"


def test_the_suite_never_writes_to_the_real_log_dir() -> None:
    # tests/conftest.py points PAN_LOG_DIR at a throwaway folder before any test module imports
    # pan, so loggers made at import time (slack_post's among them) write there, never to the
    # real ~/.pan/logs.
    file_paths = [
        Path(handler.baseFilename)
        for name, logger in logging.root.manager.loggerDict.items()
        if name.startswith("pan.") and isinstance(logger, logging.Logger)
        for handler in logger.handlers
        if isinstance(handler, logging.FileHandler)
    ]
    slack_post_paths = [
        Path(handler.baseFilename)
        for handler in slack_post.logger.handlers
        # pytest's own log-file handler (os.devnull unless --log-file is given) is not pan's.
        if isinstance(handler, logging.FileHandler) and handler.baseFilename != os.devnull
    ]

    assert file_paths
    assert not [path for path in file_paths if path.is_relative_to(LOG_DIR)]
    assert slack_post_paths
    assert all(path.is_relative_to(tempfile.gettempdir()) for path in slack_post_paths)
