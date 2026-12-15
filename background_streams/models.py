"""
Persistent configuration and metadata for the background stream.

A singleton record maintains the currently active stream and its
pending replacement. Preparation does not modify active stream
metadata until activation succeeds.
"""

from django.core.validators import FileExtensionValidator
from django.db import models

from .storage import get_archive_storage


ARCHIVE_HELP_TEXT = (
    "<strong>The initial archive upload may take several minutes, depending on its size and your internet connection.</strong><br><br>"
    "* Upload a ZIP archive containing audio files for the new background stream.\n"
    "* Supported formats: MP3, WAV, AIFF, AIF, FLAC, M4A, AAC, OGG, OPUS and WMA.\n"
    "* All tracks will be converted to stereo MP3 (44.1 kHz, 128 kbps CBR).\n"
    "* Artist and title metadata will be preserved where available, and embedded artwork will be removed.\n"
    "* The new playlist will be prepared without interrupting the current stream."
)


class BackgroundStream(models.Model):
    """
    Maintain the active broadcast and its pending replacement.

    Only one record may exist. Audio files and runtime configuration
    are maintained by the background stream services.
    """

    SINGLETON_PK = 1

    # Uploaded archive
    archive = models.FileField(
        verbose_name="Upload new ZIP archive to stream",
        storage=get_archive_storage,
        upload_to="temp/uploads/",
        validators=[FileExtensionValidator(["zip"])],
        max_length=500,
        blank=True,
        help_text=ARCHIVE_HELP_TEXT,
    )

    # Prepared replacement metadata
    pending_uploaded_at = models.DateTimeField(
        verbose_name="Pending archive uploaded at",
        null=True,
        blank=True,
        editable=False,
    )

    pending_track_names = models.TextField(
        verbose_name="Prepared stream track listing",
        blank=True,
        editable=False,
    )

    # Active stream metadata
    uploaded_at = models.DateTimeField(
        verbose_name="Current stream uploaded at",
        null=True,
        editable=False,
    )

    activated_at = models.DateTimeField(
        verbose_name="Current stream activated at",
        null=True,
        blank=True,
        editable=False,
    )

    track_names = models.TextField(
        verbose_name="Current stream track listing",
        blank=True,
        editable=False,
    )

    class Meta:
        verbose_name = "Background Stream"
        verbose_name_plural = "Background Stream"

        constraints = [
            models.CheckConstraint(
                condition=models.Q(id=1),
                name="background_stream_singleton",
            ),
        ]

    @property
    def has_archive(self):
        """Determine whether an uploaded archive awaits preparation."""

        return bool(self.archive)

    @property
    def has_prepared_stream(self):
        """Determine whether a prepared replacement awaits services."""

        return bool(
            self.pending_track_names
            and not self.archive
        )

    @property
    def has_active_stream(self):
        """Determine whether an activated stream has been recorded."""

        return bool(
            self.activated_at
            and self.track_names
        )

    def save(self, *args, **kwargs):
        """Enforce the singleton record during ordinary model saves."""

        self.pk = self.SINGLETON_PK
        super().save(*args, **kwargs)

    def __str__(self):
        return "Background Stream"