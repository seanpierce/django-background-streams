"""
Maintain persistent background stream preparation status.

Status is stored in an atomically updated JSON file, allowing the
admin interface to monitor asynchronous workers without introducing
additional database models or external dependencies.
"""

import json
import logging
import os

from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings
from django.utils import timezone

from .locks import ProcessingInProgressError, processing_lock


logger = logging.getLogger(__name__)

STATUS_FILENAME = "processing.json"
IN_PROGRESS_STATUSES = frozenset({"processing", "finalizing"})


def get_status_path():
    """Return the persistent processing status file path."""

    return Path(settings.BACKGROUND_STREAM_ROOT) / STATUS_FILENAME


def default_processing_status():
    """Return a fresh, idle processing status."""

    return {
        "status": "idle",
        "total_tracks": 0,
        "processed_tracks": 0,
        "current_track": None,
        "started_at": None,
        "finished_at": None,
        "updated_at": None,
        "error": None,
    }


def get_processing_status():
    """Read the current status without modifying persistent state."""

    path = get_status_path()

    try:
        with path.open("r", encoding="utf-8") as file:
            status = json.load(file)

        if not isinstance(status, dict):
            raise ValueError("Processing status must be a JSON object.")

        return {
            **default_processing_status(),
            **status,
        }

    except FileNotFoundError:
        return default_processing_status()

    except (ValueError, UnicodeError):
        logger.exception("Invalid background stream processing status.")

        return {
            **default_processing_status(),
            "status": "failed",
            "error": "The processing status file is invalid.",
        }


def write_processing_status(status):
    """
    Publish a complete processing status atomically.

    The caller must hold the processing lock.
    """

    path = get_status_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    status = {
        **default_processing_status(),
        **status,
        "updated_at": timezone.now().isoformat(),
    }

    temporary_path = None

    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".processing-",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_path = Path(file.name)

            os.fchmod(file.fileno(), 0o600)

            json.dump(
                status,
                file,
                ensure_ascii=False,
                indent=4,
            )

            file.flush()
            os.fsync(file.fileno())

        # Readers see either the previous or the complete new status.
        os.replace(temporary_path, path)

    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    return status


def update_processing_status(**changes):
    """Update selected status properties while holding the processing lock."""

    status = get_processing_status()
    status.update(changes)

    return write_processing_status(status)


def reset_processing_status():
    """Restore the idle status while holding the processing lock."""

    return write_processing_status(default_processing_status())


def recover_interrupted_processing():
    """
    Mark abandoned preparation operations as failed.

    An active worker's status is never modified while it holds
    the processing lock.
    """

    try:
        with processing_lock():
            status = get_processing_status()

            if status["status"] in IN_PROGRESS_STATUSES:
                status.update(
                    status="failed",
                    current_track=None,
                    finished_at=timezone.now().isoformat(),
                    error="Background stream processing was interrupted.",
                )

                return write_processing_status(status)

            return status

    except ProcessingInProgressError:
        return get_processing_status()