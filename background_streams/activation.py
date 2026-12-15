import logging
import shutil

from django.conf import settings
from django.utils import timezone
from django.db import transaction
from pathlib import Path

from .broadcast import (
    start_background_stream,
    stop_background_stream,
    is_background_stream_running,
    verify_background_stream
    )
from .locks import processing_lock, inherited_processing_lock
from .status import reset_processing_status
from .stream_assets import (
    validate_prepared_stream,
    generate_playlist,
    generate_ezstream_config,
)
from .stream_storage import (
    cleanup_prepared_files,
    initialize_runtime_directories,
    safely_cleanup_orphaned_archives,
)


logger = logging.getLogger(__name__)

STREAM_ASSETS = ("audio", "playlist.m3u", "ezstream.xml")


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
    """
    Activate a prepared background stream.

    Preserve the previous stream until the replacement
    has been started and playback has been verified.
    """
    root = Path(settings.BACKGROUND_STREAM_ROOT)

    current_dir = root / "current"
    temp_dir = root / "temp"
    rollback_dir = root / "rollback"

    lock = (
        processing_lock()
        if lock_fd is None
        else inherited_processing_lock(lock_fd)
    )

    with lock:
        background_stream.refresh_from_db()

        files = validate_prepared_stream(background_stream)

        if rollback_dir.exists() or rollback_dir.is_symlink():
            raise RuntimeError(
                "An unresolved rollback directory exists."
            )

        if transaction.get_connection().in_atomic_block:
            raise RuntimeError(
                "Activation must run outside an existing "
                "database transaction."
            )

        previous_running = is_background_stream_running()

        # Initialize directories required for first-time activation.
        initialize_runtime_directories(
            root,
            require_current=(
                background_stream.has_active_stream or previous_running
            ),
        )

        promoted = False
        replacement_started = False

        try:
            # Stop the previous managed broadcast.
            if previous_running:
                stop_background_stream()

            # Preserve previous assets and promote the replacement.
            promote_prepared_assets(root)
            promoted = True

            # Regenerate configurations using permanent paths.
            generate_playlist(current_dir)
            generate_ezstream_config(current_dir)

            # Start the replacement broadcast.
            pid = start_background_stream()
            replacement_started = True

            # Confirm actual audio delivery through Icecast.
            verify_background_stream()

            # Record the successful activation.
            with transaction.atomic():
                background_stream.uploaded_at = (
                    background_stream.pending_uploaded_at
                )

                background_stream.track_names = (
                    background_stream.pending_track_names
                )

                background_stream.activated_at = timezone.now()

                background_stream.pending_uploaded_at = None
                background_stream.pending_track_names = ""

                background_stream.save(update_fields=[
                    "uploaded_at",
                    "track_names",
                    "activated_at",
                    "pending_uploaded_at",
                    "pending_track_names",
                ])

        except Exception:
            logger.exception(
                "Background stream activation failed."
            )

            try:
                if replacement_started:
                    stop_background_stream()

                if promoted:
                    rollback_promoted_assets(root)

                    # Restore temporary configuration paths.
                    generate_playlist(temp_dir)
                    generate_ezstream_config(temp_dir)

                if rollback_dir.exists() or rollback_dir.is_symlink():
                    raise RuntimeError("An unresolved rollback directory exists.")

                # Restart the previous broadcast if necessary.
                if (
                    previous_running
                    and not is_background_stream_running()
                ):
                    start_background_stream()
                    verify_background_stream()

            except Exception:
                logger.exception(
                    "Background stream rollback failed. "
                    "Manual recovery may be required."
                )

                raise RuntimeError(
                    "Activation and rollback failed. "
                    "Inspect the streaming assets and logs "
                    "before attempting another activation."
                )

            raise

        # Activation succeeded. Previous assets are no longer needed.
        try:
            (temp_dir / "audio").mkdir(
                parents=True,
                exist_ok=True,
            )

            (temp_dir / "audio" / ".gitkeep").touch()

            shutil.rmtree(rollback_dir)

        except OSError:
            logger.exception(
                "Activation succeeded, but post-activation "
                "filesystem cleanup failed."
            )

        try:
            reset_processing_status()

        except OSError:
            logger.exception(
                "Activation succeeded, but processing status "
                "could not be reset."
            )

        logger.info(
            "Background stream activated successfully. "
            "PID: %s, tracks: %s",
            pid,
            len(files),
        )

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

        if (root / "rollback").exists():
            raise RuntimeError(
                "An unresolved rollback directory exists."
            )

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