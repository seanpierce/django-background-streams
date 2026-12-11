"""
Management command for activating a prepared background stream.

Supports manual activation and asynchronous execution initiated
through the Django administration interface.
"""

from django.core.management.base import BaseCommand, CommandError

from ...activation import activate_background_stream
from ...models import BackgroundStream

class Command(BaseCommand):
    """
    Activate the prepared replacement for the singleton background stream.

    Delegates stream validation, asset promotion, broadcast management,
    and rollback handling to the activation service.
    """

    help = "Activate the prepared background stream."

    def add_arguments(self, parser):
        """Register optional arguments for background execution."""

        parser.add_argument(
            "--lock-fd",
            type=int,
            default=None,
            help=(
                "Inherited processing lock file descriptor used "
                "during asynchronous activation."
            ),
        )

    def handle(self, *args, **options):
        """Execute activation and report the resulting broadcast status."""

        try:
            stream = BackgroundStream.objects.get(pk=1)

        except BackgroundStream.DoesNotExist as exception:
            raise CommandError("No background stream has been configured.") from exception

        try:
            result = activate_background_stream(
                stream,
                lock_fd=options["lock_fd"],
            )

        except Exception as exception:
            raise CommandError(f"Background stream activation failed: {exception}") from exception

        self.stdout.write(
            self.style.SUCCESS(
                f"Background stream activated successfully. "
                f"PID: {result['pid']}, "
                f"Tracks: {result['track_count']}"
            )
        )