"""
Launch asynchronous background stream management commands.

Workers inherit the processing lock from the launcher, allowing
operations to continue independently after the admin request ends.
"""

import os
import subprocess
import sys
import threading

from pathlib import Path

from django.conf import settings

from .locks import processing_lock
from .models import BackgroundStream
from .stream_assets import validate_prepared_stream


def _ensure_no_pending_rollback():
    """Prevent new operations while unresolved rollback assets exist."""

    rollback_dir = Path(settings.BACKGROUND_STREAM_ROOT) / "rollback"

    if rollback_dir.exists() or rollback_dir.is_symlink():
        raise RuntimeError(
            "An unresolved rollback directory exists."
        )


def _launch_worker(command_name, log_filename, lock_fd, log_mode="ab"):
    """Launch a management command with an inherited processing lock."""

    root = Path(settings.BACKGROUND_STREAM_ROOT)
    base_dir = Path(settings.BASE_DIR)

    command = [
        sys.executable,
        "-u",
        str(base_dir / "manage.py"),
        command_name,
        "--lock-fd",
        str(lock_fd),
    ]

    log_path = root / log_filename

    # Keep worker output private and independent of the parent process.
    with open(
        log_path,
        log_mode,
        opener=lambda name, flags: os.open(name, flags, 0o600),
    ) as log_file:
        os.fchmod(log_file.fileno(), 0o600)

        process = subprocess.Popen(
            command,
            cwd=str(base_dir),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            pass_fds=(lock_fd,),
        )

    # Reap the child without blocking the initiating admin request.
    threading.Thread(
        target=process.wait,
        daemon=True,
    ).start()

    return process.pid


def start_background_stream_processing():
    """Validate the uploaded archive and launch its preparation worker."""

    with processing_lock() as lock_file:
        _ensure_no_pending_rollback()

        stream = BackgroundStream.objects.get(
            pk=BackgroundStream.SINGLETON_PK
        )

        if not stream.has_archive:
            raise ValueError("No ZIP archive has been uploaded.")

        if not stream.archive.storage.exists(stream.archive.name):
            raise FileNotFoundError(
                "Uploaded ZIP archive does not exist."
            )

        return _launch_worker(
            command_name="process_background_stream",
            log_filename="processing.log",
            lock_fd=lock_file.fileno(),
            log_mode="wb",
        )


def start_background_stream_activation():
    """Validate the prepared replacement and launch its activation worker."""

    with processing_lock() as lock_file:
        _ensure_no_pending_rollback()

        stream = BackgroundStream.objects.get(
            pk=BackgroundStream.SINGLETON_PK
        )

        validate_prepared_stream(stream)

        return _launch_worker(
            command_name="activate_background_stream",
            log_filename="activation.log",
            lock_fd=lock_file.fileno(),
        )