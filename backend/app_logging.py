# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Small logging shim used across the backend.

It prefers the active Uvicorn logger when available so startup and request logs
land in the same stream, but still falls back to plain stdout in contexts like
scripts or tests where the app logger stack has not been configured yet.

The level is a statement about who needs to know. `log_error` is a failure someone should look at — a step
that failed after the work around it succeeded is the usual case — and it reaches Settings -> Error log and
the Tasks reminder for administrators (`app_log_file.py`). `log_warning` is something the server coped
with, or that is already reported where a user will see it; it stays in the file. An info line stays out of
the file unless it is logged with `keep_in_file` — for work the server undertakes on its own that a reader
diagnosing a stall would need to line up against it, such as compacting the database, and for the rare
events that change what the installation is: a migration, a database created, a location adopted.

**Kept does not depend on what the console shows.** How much reaches the console is the launcher's
choice — the packaged build runs uvicorn at warning level, the dev server at info — and an info line the
console drops falls back to a plain `print`, which no handler sees. A line asked to be kept is therefore
also sent to a logger of its own, enabled at info whatever the console's level, which reaches the file
and nothing else.
"""

import logging
import sys
import traceback

# The record attribute `app_log_file` reads to keep a line below WARNING.
KEEP_IN_FILE_ATTR = "keep_in_file"
# The record attribute marking a line that a client's request alone produces, which the file limits.
FROM_CLIENT_ATTR = "from_client"


# Where a kept line goes when the console's logger would have dropped it. It has no handler of its own:
# the record propagates to the root, where the file's handler sits once `app_log_file.install` has run.
_KEPT_LOGGER = logging.getLogger("luma.kept")
_KEPT_LOGGER.setLevel(logging.INFO)


def printable_line(value, limit: int) -> str:
    """Text from outside, reduced to one capped line of printable characters, so it cannot forge further log
    lines or send control codes to a terminal showing the log."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value or "")[:limit])
    return text.strip()


def _resolve_logger(level: int, logger_name: str | None = None) -> tuple[logging.Logger, bool]:
    uvicorn_logger = logging.getLogger("uvicorn.error")
    if uvicorn_logger.hasHandlers() and uvicorn_logger.isEnabledFor(level):
        return uvicorn_logger, False

    logger = logging.getLogger(logger_name or "luma")
    if logger.hasHandlers() and logger.isEnabledFor(level):
        return logger, False

    return logger, True


def log_message(level: int, message: str, logger_name: str | None = None,
                exc_info: BaseException | None = None, *, keep_in_file: bool = False,
                from_client: bool = False):
    logger, fallback_to_print = _resolve_logger(level, logger_name)
    if fallback_to_print:
        print(f"{logging.getLevelName(level)}: {message}")
        if exc_info is not None:
            traceback.print_exception(exc_info, file=sys.stdout)
        if keep_in_file:
            _KEPT_LOGGER.log(level, message, exc_info=exc_info, extra={KEEP_IN_FILE_ATTR: True})
        return
    extra = {name: True for name, wanted in ((KEEP_IN_FILE_ATTR, keep_in_file), (FROM_CLIENT_ATTR, from_client)) if wanted}
    logger.log(level, message, exc_info=exc_info, extra=extra or None)


def log_info(message: str, logger_name: str | None = None, *, keep_in_file: bool = False):
    log_message(logging.INFO, message, logger_name, keep_in_file=keep_in_file)


def log_warning(message: str, logger_name: str | None = None, *, from_client: bool = False):
    """`from_client` marks a line that any client can cause just by sending requests."""
    log_message(logging.WARNING, message, logger_name, from_client=from_client)


def log_error(message: str, logger_name: str | None = None, exc_info: BaseException | None = None):
    """Pass the caught exception as `exc_info` wherever there is one: its traceback is what the Error log
    shows, and the message alone rarely says where the failure was."""
    log_message(logging.ERROR, message, logger_name, exc_info)
