"""Manage background stream directories and temporary files."""

import logging
import shutil
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)


def _validate_directory(directory):
    """Reject symbolic links and non-directory paths."""
    if directory.is_symlink():
        raise ValueError(
            f"Runtime directory cannot be a symbolic link: {directory}"
        )

    if directory.exists() and not directory.is_dir():
        raise NotADirectoryError(
            f"Invalid runtime directory: {directory}"
        )

    return directory


def initialize_runtime_directories(root=None, *, require_current=False):
    """Initialize runtime storage. Caller must hold the processing lock."""
    root = Path(
        settings.BACKGROUND_STREAM_ROOT if root is None else root
    )

    rollback = root / "rollback"
    current = root / "current"
    temp = root / "temp"

    if rollback.exists() or rollback.is_symlink():
        raise RuntimeError("An unresolved rollback directory exists.")

    if require_current:
        for directory in (current, current / "audio"):
            if directory.is_symlink() or not directory.is_dir():
                raise FileNotFoundError(
                    f"Existing active stream directory is missing "
                    f"or invalid: {directory}"
                )

    directories = (
        root,
        current,
        current / "audio",
        temp,
        temp / "audio",
        temp / "uploads",
    )

    for directory in directories:
        _validate_directory(directory)

    for directory in directories:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    return root


def preparation_directory():
    """Return the temporary workspace."""
    return _validate_directory(
        Path(settings.BACKGROUND_STREAM_ROOT) / "temp"
    )


def audio_directory(stream_dir):
    """Return the validated audio directory."""
    return _validate_directory(
        _validate_directory(Path(stream_dir)) / "audio"
    )


def cleanup_extraction_workspace():
    """Remove the extraction workspace."""
    directory = _validate_directory(
        preparation_directory() / "extraction"
    )

    if directory.exists():
        shutil.rmtree(directory)


def cleanup_prepared_files():
    """Remove prepared outputs without touching uploads or active audio."""
    directory = preparation_directory()

    for path in audio_directory(directory).glob("*.mp3"):
        path.unlink()

    for name in ("playlist.m3u", "ezstream.xml"):
        (directory / name).unlink(missing_ok=True)

    cleanup_extraction_workspace()


def cleanup_orphaned_archives(background_stream, dry_run=True):
    """Remove unreferenced ZIP archives. Caller must hold the lock."""
    uploads = _validate_directory(
        preparation_directory() / "uploads"
    )

    if not uploads.exists():
        return []

    referenced = (
        Path(background_stream.archive.path).resolve()
        if background_stream.archive
        else None
    )

    removed = []

    for path in uploads.iterdir():
        if (
            path.is_symlink()
            or not path.is_file()
            or path.suffix.lower() != ".zip"
            or path.resolve() == referenced
        ):
            continue

        removed.append({
            "name": path.name,
            "size": path.stat().st_size,
        })

        if not dry_run:
            path.unlink()

    return removed


def safely_cleanup_orphaned_archives(background_stream):
    """Clean up unused archives without failing a successful operation."""
    try:
        removed = cleanup_orphaned_archives(
            background_stream, dry_run=False
        )

        for file in removed:
            logger.info(
                "Removed orphaned archive: %s (%s bytes)",
                file["name"],
                file["size"],
            )

        return removed

    except (OSError, ValueError):
        logger.exception("Unable to complete orphaned archive cleanup.")
        return []