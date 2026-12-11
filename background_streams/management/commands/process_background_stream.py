"""
Management command for preparing an uploaded background stream archive.

Supports manual processing and asynchronous execution initiated
through the Django administration interface.
"""

from django.core.management.base import BaseCommand, CommandError

from ...models import BackgroundStream
from ...services import process_background_stream


class Command(BaseCommand):
    """
    Prepare uploaded audio for the singleton background stream.

    Delegates archive extraction, audio conversion, playlist generation,
    configuration generation, and cleanup to the preparation service.
    """

    help = "Prepare the uploaded background stream archive."

    def add_arguments(self, parser):
        """Register optional arguments for background execution."""

        parser.add_argument(
            "--lock-fd",
            type=int,
            default=None,
            help=(
                "Inherited processing lock file descriptor used "
                "during asynchronous preparation."
            ),
        )

    def handle(self, *args, **options):
        """Execute archive preparation and report the resulting track count."""

        try:
            stream = BackgroundStream.objects.get(pk=1)

        except BackgroundStream.DoesNotExist as exception:
            raise CommandError("No background stream has been configured.") from exception

        if not stream.archive:
            raise CommandError("No ZIP archive has been uploaded.")

        self.stdout.write("Processing background stream...")

        try:
            result = process_background_stream(
                stream,
                lock_fd=options["lock_fd"],
            )

        except Exception as exception:
            raise CommandError(f"Background stream processing failed: {exception}") from exception

        self.stdout.write(
            self.style.SUCCESS(f"Successfully prepared {result['track_count']} tracks.")
        )