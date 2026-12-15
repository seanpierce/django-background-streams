"""Orchestrate background preparation and expose the existing service API.

Audio conversion, asset generation and storage cleanup live in focused modules.
The active broadcast remains untouched throughout preparation.
"""

import logging
import shutil
import os
import subprocess
import sys
import threading
from pathlib import Path
from zipfile import ZipFile

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .broadcast import (
    start_background_stream,
    stop_background_stream,
    is_background_stream_running,
    verify_background_stream,
)
from .models import BackgroundStream

from .locks import (
    processing_lock,
    inherited_processing_lock,
)
from .status import (
    reset_processing_status,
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

STREAM_ASSETS = ("audio", "playlist.m3u", "ezstream.xml")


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

        _ensure_no_pending_rollback()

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
    with processing_lock() as lock_file:
        _ensure_no_pending_rollback()
        stream = BackgroundStream.objects.get(
            pk=BackgroundStream.SINGLETON_PK
        )

        if not stream.has_archive:
            raise ValueError("No ZIP archive has been uploaded.")

        if not stream.archive.storage.exists(stream.archive.name):
            raise FileNotFoundError("Uploaded ZIP archive does not exist.")

        return _launch_worker(
            "process_background_stream",
            "processing.log",
            lock_file.fileno(),
            "wb",
        )


def start_background_stream_activation():
    with processing_lock() as lock_file:
        _ensure_no_pending_rollback()
        stream = BackgroundStream.objects.get(
            pk=BackgroundStream.SINGLETON_PK
        )

        validate_prepared_stream(stream)

        return _launch_worker(
            "activate_background_stream",
            "activation.log",
            lock_file.fileno(),
        )


def _move_assets(source, destination, completed):
    """Move stream assets and record successful moves for recovery."""
    for name in STREAM_ASSETS:
        src = source / name
        dst = destination / name

        if src.is_symlink():
            raise ValueError(f"Invalid stream asset: {src}")

        if not src.exists():
            continue

        if dst.exists() or dst.is_symlink():
            raise FileExistsError(f"Stream asset already exists: {dst}")

        src.rename(dst)
        completed.append((src, dst))


def promote_prepared_assets(root):
    """Replace the current collection, preserving the previous assets."""
    root = Path(root)
    current = root / "current"
    temp = root / "temp"
    rollback = root / "rollback"

    if rollback.exists() or rollback.is_symlink():
        raise RuntimeError("An unresolved rollback directory exists.")

    if not current.is_dir() or current.is_symlink():
        raise FileNotFoundError("Current stream directory is missing or invalid.")

    for name in STREAM_ASSETS:
        path = temp / name
        if not path.exists() or path.is_symlink():
            raise FileNotFoundError(f"Invalid prepared asset: {name}")

    rollback.mkdir(mode=0o700)
    completed = []

    try:
        _move_assets(current, rollback, completed)
        _move_assets(temp, current, completed)

    except BaseException:
        for source, destination in reversed(completed):
            destination.rename(source)

        rollback.rmdir()
        raise

    return current


def rollback_promoted_assets(root):
    """Restore the previous collection and preserve the replacement."""
    root = Path(root)
    current = root / "current"
    temp = root / "temp"
    rollback = root / "rollback"

    if not rollback.is_dir() or rollback.is_symlink():
        raise FileNotFoundError("Rollback directory is missing or invalid.")

    for name in STREAM_ASSETS:
        path = temp / name
        if path.exists() or path.is_symlink():
            raise RuntimeError(f"Rollback destination already exists: {name}")

    completed = []

    try:
        _move_assets(current, temp, completed)
        _move_assets(rollback, current, completed)

    except BaseException:
        for source, destination in reversed(completed):
            destination.rename(source)
        raise

    rollback.rmdir()


def activate_background_stream(background_stream, lock_fd=None):
    """Activate the prepared collection, restoring the previous one on failure."""
    root = Path(settings.BACKGROUND_STREAM_ROOT)
    current = root / "current"
    temp = root / "temp"
    rollback = root / "rollback"

    lock = (
        processing_lock()
        if lock_fd is None
        else inherited_processing_lock(lock_fd)
    )

    with lock:
        background_stream.refresh_from_db()
        _ensure_no_pending_rollback()
        files = validate_prepared_stream(background_stream)

        if transaction.get_connection().in_atomic_block:
            raise RuntimeError(
                "Activation must run outside a database transaction."
            )

        for action in ("start", "stop"):
            subprocess.run(
                [
                    "sudo", "-n", "-l",
                    "/usr/bin/systemctl", action, "ezstream.service",
                ],
                check=True,
                timeout=5,
                stdout=subprocess.DEVNULL,
            )

        previous_running = is_background_stream_running()

        initialize_runtime_directories(
            root,
            require_current=(
                background_stream.has_active_stream or previous_running
            ),
        )

        promoted = False
        start_attempted = False

        try:
            if previous_running:
                stop_background_stream()

            promote_prepared_assets(root)
            promoted = True

            generate_playlist(current)
            generate_ezstream_config(current)

            start_attempted = True
            pid = start_background_stream()
            verify_background_stream()

            background_stream.uploaded_at = background_stream.pending_uploaded_at
            background_stream.track_names = background_stream.pending_track_names
            background_stream.activated_at = timezone.now()
            background_stream.pending_uploaded_at = None
            background_stream.pending_track_names = ""

            with transaction.atomic():
                background_stream.save(update_fields=[
                    "uploaded_at",
                    "track_names",
                    "activated_at",
                    "pending_uploaded_at",
                    "pending_track_names",
                ])

        except Exception:
            logger.exception("Background stream activation failed.")

            try:
                if start_attempted:
                    stop_background_stream()

                if promoted:
                    rollback_promoted_assets(root)
                    generate_playlist(temp)
                    generate_ezstream_config(temp)

                _ensure_no_pending_rollback()

                if previous_running and not is_background_stream_running():
                    start_background_stream()
                    verify_background_stream()

            except Exception as error:
                logger.exception("Background stream rollback failed.")
                raise RuntimeError(
                    "Activation and rollback failed. Manual recovery required."
                ) from error

            raise

        try:
            (temp / "audio").mkdir(mode=0o700, exist_ok=True)
            (temp / "audio" / ".gitkeep").touch()
            shutil.rmtree(rollback)
        except OSError:
            logger.exception("Post-activation cleanup failed.")

        try:
            reset_processing_status()
        except OSError:
            logger.exception("Unable to reset processing status.")

        return {
            "pid": pid,
            "track_count": len(files),
            "activated_at": background_stream.activated_at,
        }


def discard_prepared_stream(background_stream):
    """
    Discard prepared replacement assets without modifying
    the currently active background stream.
    """
    root = Path(settings.BACKGROUND_STREAM_ROOT)

    with processing_lock():
        background_stream.refresh_from_db()

        _ensure_no_pending_rollback()

        if background_stream.archive:
            raise ValueError(
                "An uploaded archive is awaiting processing."
            )

        if not background_stream.pending_track_names:
            raise ValueError(
                "No prepared replacement exists."
            )

        if transaction.get_connection().in_atomic_block:
            raise RuntimeError(
                "Discard must run outside an existing "
                "database transaction."
            )

        # Invalidate the replacement before deleting its files.
        background_stream.pending_track_names = ""
        background_stream.pending_uploaded_at = None

        background_stream.save(update_fields=[
            "pending_track_names",
            "pending_uploaded_at",
        ])

        cleanup_prepared_files()
        safely_cleanup_orphaned_archives(background_stream)

        reset_processing_status()

        logger.info("Prepared background stream discarded.")
