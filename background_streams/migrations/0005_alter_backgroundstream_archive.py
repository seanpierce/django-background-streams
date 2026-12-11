"""Make background stream archive storage portable."""

import background_streams.storage
import django.core.validators

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("background_streams", "0004_alter_backgroundstream_archive"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.AlterField(
                    model_name="backgroundstream",
                    name="archive",
                    field=models.FileField(
                        blank=True,
                        help_text=(
                            "* Upload a ZIP archive containing audio files for the new background stream.\n"
                            "* Supported formats: MP3, WAV, AIFF, AIF, FLAC, M4A, AAC, OGG, OPUS and WMA.\n"
                            "* All tracks will be converted to stereo MP3 (44.1 kHz, 128 kbps CBR).\n"
                            "* Artist and title metadata will be preserved where available, and embedded artwork will be removed.\n"
                            "* The new playlist will be prepared without interrupting the current stream."
                        ),
                        max_length=500,
                        storage=background_streams.storage.get_archive_storage,
                        upload_to="temp/uploads/",
                        validators=[
                            django.core.validators.FileExtensionValidator(["zip"])
                        ],
                        verbose_name="Upload new ZIP archive to stream",
                    ),
                ),
            ],
        ),
    ]