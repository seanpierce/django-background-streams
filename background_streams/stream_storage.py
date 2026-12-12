"""Manage temporary stream assets without touching the active broadcast."""

import logging
import shutil
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)


def initialize_runtime_directories(root=None, *, require_current=False):
    """
    Create the directory structure required for background streaming.

    Existing files and directories are preserved.

    When require_current is True, the permanent stream directories
    must already exist.

    The caller must hold the processing lock.
    """
    root = Path(
        settings.BACKGROUND_STREAM_ROOT if root is None else root
    )

    rollback = root / "rollback"

    if rollback.exists() or rollback.is_symlink():
        raise RuntimeError(
            "An unresolved rollback directory exists."
        )

    current_dir = root / "current"
    current_audio_dir = current_dir / "audio"

    if require_current:
        for directory in (current_dir, current_audio_dir):
            if directory.is_symlink() or not directory.is_dir():
                raise FileNotFoundError(
                    f"Existing active stream directory is missing "
                    f"or invalid: {directory}"
                )

    directories = (
        root,
        current_dir,
        current_audio_dir,
        root / "temp",
        root / "temp" / "audio",
        root / "temp" / "uploads",
    )

    # Validate all paths before creating any directories.
    for directory in directories:
        if directory.is_symlink():
            raise ValueError(
                f"Runtime directory cannot be a symbolic link: {directory}"
            )

        if directory.exists() and not directory.is_dir():
            raise NotADirectoryError(
                f"Invalid runtime directory: {directory}"
            )

    for directory in directories:
        directory.mkdir(
            mode=0o700,
            parents=True,
            exist_ok=True,
        )

    return root

def preparation_directory():
    """Return the temporary workspace, rejecting symlinked directories."""
    root = Path(settings.BACKGROUND_STREAM_ROOT)
    directory = root / "temp"
    if directory.is_symlink():
        raise ValueError("Temporary stream directory cannot be a symbolic link.")
    return directory


def audio_directory(stream_dir):
    """Return an audio directory without following a symbolic link."""
    directory = Path(stream_dir) / "audio"
    if Path(stream_dir).is_symlink() or directory.is_symlink():
        raise ValueError("Stream audio directory cannot be a symbolic link.")
    return directory


def cleanup_extraction_workspace():
    """Remove only the dedicated extraction workspace; caller holds the lock."""
    directory = preparation_directory() / "extraction"
    if directory.is_symlink():
        raise ValueError("Extraction workspace cannot be a symbolic link.")
    if directory.exists():
        shutil.rmtree(directory)


def cleanup_prepared_files():
    """Remove temporary outputs, preserving uploads and the active stream."""
    directory = preparation_directory()
    audio = audio_directory(directory)
    if audio.exists():
        for path in audio.glob("*.mp3"):
            path.unlink()
    for name in ("playlist.m3u", "ezstream.xml"):
        (directory / name).unlink(missing_ok=True)
    cleanup_extraction_workspace()


def cleanup_orphaned_archives(background_stream, dry_run=True):
    """
    Remove uploaded ZIP archives that are no longer
    referenced by the BackgroundStream record.

    Caller must hold the processing lock.
    """
    uploads_dir = preparation_directory() / "uploads"
    if uploads_dir.is_symlink():
        raise ValueError("Archive directory cannot be a symbolic link.")

    if not uploads_dir.exists():
        return []

    referenced_archive = (
        Path(background_stream.archive.path).resolve()
        if background_stream.archive
        else None
    )

    removed = []

    for path in uploads_dir.iterdir():
        if path.is_symlink() or not path.is_file():
            continue

        if path.suffix.lower() != ".zip":
            continue

        if path.resolve() == referenced_archive:
            continue

        size = path.stat().st_size

        if not dry_run:
            path.unlink()

        removed.append({
            "name": path.name,
            "size": size,
        })

    return removed


def safely_cleanup_orphaned_archives(background_stream):
    """
    Clean up orphaned archives without failing an otherwise
    successful operation.

    Caller must hold the processing lock.
    """
    try:
        removed = cleanup_orphaned_archives(
            background_stream,
            dry_run=False,
        )

        for file in removed:
            logger.info(
                "Removed orphaned archive: %s (%s bytes)",
                file["name"],
                file["size"],
            )

        return removed

    except (OSError, ValueError):
        logger.exception(
            "Unable to complete orphaned archive cleanup."
        )

        return []
