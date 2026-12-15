"""Orchestrate background preparation and expose the existing service API.

Audio conversion, asset generation and storage cleanup live in focused modules.
The active broadcast remains untouched throughout preparation.
"""

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from zipfile import ZipFile

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import BackgroundStream

from .locks import (
    processing_lock,
    inherited_processing_lock,
)
from .status import (
    default_processing_status,
    write_processing_status,
    update_processing_status,
)
from .stream_audio import convert_audio_files
from .stream_assets import (
    generate_playlist,
    generate_ezstream_config,
    validate_prepared_stream,
)
from .stream_storage import (
    cleanup_prepared_files,
    initialize_runtime_directories,
    safely_cleanup_orphaned_archives,
)

logger = logging.getLogger(__name__)


def _process_background_stream(background_stream):
    """Prepare a replacement and commit its metadata before deleting the ZIP."""
    if not background_stream.archive:
        raise ValueError("No ZIP archive has been uploaded.")
    storage = background_stream.archive.storage
    archive_name = background_stream.archive.name
    if not storage.exists(archive_name):
        raise FileNotFoundError("Uploaded ZIP archive does not exist.")
    with ZipFile(background_stream.archive.path):
        pass

    background_stream.pending_track_names = ""
    background_stream.save(update_fields=["pending_track_names"])
    cleanup_prepared_files()
    try:
        files = convert_audio_files(background_stream)
        update_processing_status(status="finalizing", current_track=None)
        playlist = generate_playlist()
        config = generate_ezstream_config()
        # Commit the prepared state together; retain the original ZIP on DB failure.
        with transaction.atomic():
            background_stream.pending_track_names = "\n".join(file.name for file in sorted(files))
            background_stream.archive = ""
            background_stream.save(update_fields=["pending_track_names", "archive"])
    except BaseException:
        try:
            cleanup_prepared_files()
        except (OSError, ValueError):
            logger.exception("Unable to clean failed preparation outputs.")
        raise

    # A cleanup failure must not invalidate a successfully committed replacement.
    try:
        storage.delete(archive_name)
    except OSError:
        logger.exception("Prepared stream committed, but source archive deletion failed.")
    safely_cleanup_orphaned_archives(background_stream)
    print(f"\nBackground stream preparation complete. Tracks: {len(files)}", flush=True)
    print(f"Playlist: {playlist}\nConfiguration: {config}", flush=True)
    return {"track_count": len(files), "playlist_path": str(playlist), "config_path": str(config)}


def process_background_stream(background_stream, lock_fd=None):
    """Run exclusive preparation and report its lifecycle in processing.json."""
    lock = processing_lock() if lock_fd is None else inherited_processing_lock(lock_fd)

    with lock:
        background_stream.refresh_from_db()

        rollback = Path(settings.BACKGROUND_STREAM_ROOT) / "rollback"

        if rollback.exists() or rollback.is_symlink():
            raise RuntimeError("An unresolved rollback directory exists.")

        if not background_stream.archive:
            raise ValueError("No ZIP archive has been uploaded.")

        if not transaction.get_autocommit() or transaction.get_connection().in_atomic_block:
            raise RuntimeError("Preparation must run outside an existing database transaction.")

        initialize_runtime_directories(
            require_current=background_stream.has_active_stream,
        )

        status = default_processing_status()
        status.update(status="processing", started_at=timezone.now().isoformat())
        write_processing_status(status)

        try:
            result = _process_background_stream(background_stream)
        except BaseException as exception:
            try:
                update_processing_status(
                    status="failed",
                    current_track=None,
                    finished_at=timezone.now().isoformat(),
                    error=str(exception) or type(exception).__name__,
                )
            except OSError:
                logger.exception("Unable to record preparation failure.")
            raise

        try:
            update_processing_status(
                status="completed",
                current_track=None,
                finished_at=timezone.now().isoformat(),
                error=None,
            )
        except OSError:
            logger.exception("Preparation succeeded, but status could not be updated.")

        return result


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
