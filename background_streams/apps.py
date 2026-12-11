"""Application configuration for the reusable background stream package."""

from django.apps import AppConfig


class BackgroundStreamsConfig(AppConfig):
    """Register the background streaming application."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "background_streams"
    label = "background_streams"
    verbose_name = "Background Streams"