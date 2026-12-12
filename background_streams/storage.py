"""Provide portable filesystem storage for uploaded stream archives."""

from django.conf import settings
from django.core.files.storage import FileSystemStorage


def get_archive_storage():
    """Return archive storage configured by the host Django project."""
    return FileSystemStorage(
        location=settings.BACKGROUND_STREAM_ROOT,
        file_permissions_mode=0o600,
        directory_permissions_mode=0o700,
    )