"""
Coordinate background stream operations using an exclusive filesystem lock.

The lock prevents concurrent uploads, preparation, activation, and discard
operations. Asynchronous workers inherit the launcher's lock descriptor
to maintain uninterrupted ownership throughout an operation.
"""

import fcntl
import os

from contextlib import contextmanager
from pathlib import Path

from django.conf import settings


LOCK_FILENAME = "processing.lock"
LOCK_BUSY_MESSAGE = "Another background stream operation is already in progress."


class ProcessingInProgressError(RuntimeError):
    """Raised when another operation holds the processing lock."""


def _get_lock_path():
    """Return the shared processing lock path."""

    return Path(settings.BACKGROUND_STREAM_ROOT) / LOCK_FILENAME


def _acquire_lock(lock_file):
    """Acquire an exclusive lock without waiting for another operation."""

    try:
        fcntl.flock(
            lock_file.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )

    except BlockingIOError as exception:
        raise ProcessingInProgressError(
            LOCK_BUSY_MESSAGE
        ) from exception


@contextmanager
def processing_lock():
    """Acquire the processing lock for the duration of an operation."""

    lock_path = _get_lock_path()
    lock_path.parent.mkdir(
        mode=0o700,
        parents=True,
        exist_ok=True,
    )

    with open(
        lock_path,
        "a",
        opener=lambda path, flags: os.open(path, flags, 0o600),
    ) as lock_file:
        _acquire_lock(lock_file)

        # Closing the descriptor preserves ownership in inherited workers.
        yield lock_file


@contextmanager
def inherited_processing_lock(lock_fd):
    """Adopt and validate a processing lock inherited from the launcher."""

    with os.fdopen(lock_fd, "a") as lock_file:
        lock_path = _get_lock_path()

        if not os.path.samestat(
            os.fstat(lock_file.fileno()),
            lock_path.stat(),
        ):
            raise ValueError("Invalid processing lock descriptor.")

        _acquire_lock(lock_file)

        yield lock_file


def is_processing_locked():
    """Determine whether another operation holds the processing lock."""

    try:
        with processing_lock():
            return False

    except ProcessingInProgressError:
        return True