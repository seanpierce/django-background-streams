"""Admin interface for preparing, activating and discarding background streams.

Long-running work belongs to the service layer and management processes. This
module coordinates permissions, form submissions, operation status and feedback.
"""

import logging

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseRedirect, JsonResponse
from django.urls import path, reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .activation import discard_prepared_stream
from .locks import ProcessingInProgressError, is_processing_locked, processing_lock
from .models import BackgroundStream
from .processes import (
    start_background_stream_activation,
    start_background_stream_processing,
)
from .stream_storage import (
    cleanup_prepared_files,
    safely_cleanup_orphaned_archives,
)
from .status import (
    get_processing_status,
    recover_interrupted_processing,
    reset_processing_status,
)

logger = logging.getLogger(__name__)

STREAM_PK = 1
ACTIVATION_SESSION_KEY = "background_stream_pending_activation"
DISCARDABLE_STATUSES = ("idle", "failed")


def _has_prepared_stream(stream):
    """A prepared replacement has track metadata but no remaining ZIP."""
    return bool(stream and stream.pending_track_names and not stream.archive)


def _has_active_stream(stream):
    """Check recorded activation metadata, not live broadcast health."""
    return bool(stream and stream.activated_at and stream.track_names)


def _timestamp(value):
    return value.isoformat() if value else None


def _error(message, status=400):
    return JsonResponse({"success": False, "error": str(message)}, status=status)


def _success(status=200, **data):
    return JsonResponse({"success": True, **data}, status=status)


@admin.register(BackgroundStream)
class BackgroundStreamAdmin(admin.ModelAdmin):
    """Manage the singleton stream through the upload and activation workflow."""

    list_display = ("__str__", "uploaded_at")
    readonly_fields = ("uploaded_at", "activated_at", "track_names")
    fields = ("archive", "activated_at", "track_names")
    change_form_template = "admin/background_streams/backgroundstream/change_form.html"

    def _get_stream(self):
        return self.model.objects.filter(pk=STREAM_PK).first()

    def _get_changeable_stream(self, request):
        """Return the singleton and any JSON error for mutation endpoints."""
        stream = self._get_stream()
        if not self.has_change_permission(request, stream):
            return None, _error("Permission denied.", 403)
        if stream is None:
            return None, _error("No background stream has been configured.", 404)
        return stream, None

    # Singleton form and upload lifecycle.

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not self.model.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        """Prevent editing during background operations or pending replacements."""
        readonly = list(super().get_readonly_fields(request, obj))
        # POST validation runs under the lock owned by changeform_view().
        if request.method != "POST" and (
            is_processing_locked() or _has_prepared_stream(obj)
        ):
            readonly.append("archive")
        return readonly

    def save_model(self, request, obj, form, change):
        """Timestamp a new upload and clean obsolete ZIPs after the save commits."""
        archive_changed = "archive" in form.changed_data
        if archive_changed:
            obj.pending_uploaded_at = timezone.now() if obj.archive else None

        super().save_model(request, obj, form, change)

        if archive_changed:
            def finalize_archive_upload():
                obj.refresh_from_db()
                try:
                    reset_processing_status()
                except OSError:
                    logger.exception("Unable to reset status after archive upload.")
                    self.message_user(
                        request,
                        "Archive saved, but processing status could not be reset.",
                        level=messages.WARNING,
                    )
                safely_cleanup_orphaned_archives(obj)

            transaction.on_commit(finalize_archive_upload, using=obj._state.db)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        """Serialize upload saves with background operations."""
        context = {
            **(extra_context or {}),
            "show_save_and_continue": False,
            "show_save_and_add_another": False,
        }

        if request.method != "POST":
            if request.method == "GET" and object_id == str(STREAM_PK):
                self._notify_activation_success(request)
            return super().changeform_view(request, object_id, form_url, context)

        try:
            with processing_lock():
                stream = self._get_stream()
                if _has_prepared_stream(stream):
                    self.message_user(
                        request,
                        "Activate or discard the prepared replacement before uploading another archive.",
                        level=messages.WARNING,
                    )
                    return HttpResponseRedirect(request.path)

                # Django commits the form transaction before this lock is released
                # in the normal autocommit request lifecycle.
                return super().changeform_view(request, object_id, form_url, context)
        except ProcessingInProgressError:
            self.message_user(
                request,
                "Background stream processing is in progress. "
                "Please wait until processing has completed before making changes.",
                level=messages.WARNING,
            )
            return HttpResponseRedirect(request.path)

    def response_change(self, request, obj):
        """Return to the form without Django's generic upload success banner."""
        return HttpResponseRedirect(request.path)

    def response_add(self, request, obj, post_url_continue=None):
        """Open the newly created singleton without a generic save banner."""
        opts = self.model._meta
        url = reverse(
            f"admin:{opts.app_label}_{opts.model_name}_change",
            args=[obj.pk],
            current_app=self.admin_site.name,
        )
        return HttpResponseRedirect(url)

    def _notify_activation_success(self, request):
        """Consume the session marker only after a completed new activation."""
        pending = request.session.get(ACTIVATION_SESSION_KEY)
        if not pending or is_processing_locked():
            return

        stream = self._get_stream()
        if not stream or not self.has_change_permission(request, stream):
            return

        if (
            _has_active_stream(stream)
            and not stream.pending_track_names
            and not stream.archive
            and _timestamp(stream.activated_at) != pending.get("previous_activated_at")
        ):
            request.session.pop(ACTIVATION_SESSION_KEY, None)
            self.message_user(
                request,
                "The background stream was successfully activated. "
                "The new playlist is now broadcasting.",
                level=messages.SUCCESS,
            )

    # Admin-protected JSON endpoints. admin_view adds CSRF and no-cache handling.

    def get_urls(self):
        routes = (
            ("process/", self.process_archive_view, "process", require_POST),
            ("status/", self.processing_status_view, "status", require_GET),
            ("discard/", self.discard_archive_view, "discard", require_POST),
            ("activate/", self.activate_stream_view, "activate", require_POST),
            ("discard-prepared/", self.discard_prepared_view, "discard_prepared", require_POST),
        )
        custom_urls = [
            path(route, self.admin_site.admin_view(method(view)), name=f"background_streams_{name}")
            for route, view, name, method in routes
        ]
        return custom_urls + super().get_urls()

    def _launch_operation(self, request, launcher, *, activating=False):
        """Launch a worker; HTTP 202 acknowledges launch, not completion."""
        stream, error = self._get_changeable_stream(request)
        if error is not None:
            return error

        previous_activation = _timestamp(stream.activated_at)
        try:
            pid = launcher()
        except ProcessingInProgressError:
            return _error("Another operation is in progress.", 409)
        except (ValueError, FileNotFoundError, RuntimeError) as exception:
            return _error(exception)
        except OSError:
            logger.exception("Unable to launch background stream operation.")
            return _error("Unable to launch the background stream operation.", 500)

        if activating:
            request.session[ACTIVATION_SESSION_KEY] = {
                "previous_activated_at": previous_activation,
            }
        return _success(status=202, pid=pid)

    def process_archive_view(self, request):
        """Start asynchronous archive preparation."""
        return self._launch_operation(request, start_background_stream_processing)

    def activate_stream_view(self, request):
        """Start asynchronous activation and remember the prior activation time."""
        return self._launch_operation(
            request, start_background_stream_activation, activating=True
        )

    def discard_prepared_view(self, request):
        """Discard a prepared replacement through the activation service."""
        stream, error = self._get_changeable_stream(request)
        if error is not None:
            return error

        try:
            discard_prepared_stream(stream)
        except ProcessingInProgressError:
            return _error("Another operation is in progress.", 409)
        except (ValueError, RuntimeError) as exception:
            return _error(exception)
        except OSError:
            logger.exception("Prepared replacement cleanup failed.")
            return _error("Unable to complete prepared replacement cleanup.", 500)

        request.session.pop(ACTIVATION_SESSION_KEY, None)
        self.message_user(
            request,
            "Prepared replacement discarded. The current background stream was not affected.",
            level=messages.SUCCESS,
        )
        return _success()

    def processing_status_view(self, request):
        """Expose preparation progress and permitted UI actions to the client."""
        stream = self._get_stream()
        if not self.has_view_or_change_permission(request, stream):
            raise PermissionDenied

        status = recover_interrupted_processing()
        locked = is_processing_locked()
        # Read metadata after lock inspection to reduce stale completion snapshots.
        stream = self._get_stream()
        has_archive = bool(stream and stream.archive)
        has_prepared = _has_prepared_stream(stream)
        can_change = bool(stream and self.has_change_permission(request, stream))
        available = can_change and not locked

        return JsonResponse({
            **status,
            "locked": locked,
            "has_archive": has_archive,
            "has_prepared_stream": has_prepared,
            "has_active_stream": _has_active_stream(stream),
            "activated_at": _timestamp(stream.activated_at) if stream else None,
            "pending_uploaded_at": _timestamp(stream.pending_uploaded_at) if stream else None,
            "pending_track_names": stream.pending_track_names.splitlines() if has_prepared else [],
            "can_process": available and has_archive,
            "can_discard": available and has_archive and status["status"] in DISCARDABLE_STATUSES,
            "can_upload": available and not has_prepared,
            "can_activate": available and has_prepared,
            "can_discard_prepared": available and has_prepared,
        })

    def discard_archive_view(self, request):
        """Discard an uploaded ZIP without modifying the active broadcast."""
        _, error = self._get_changeable_stream(request)
        if error is not None:
            return error

        try:
            with processing_lock():
                stream = self._get_stream()
                if not stream or not stream.archive:
                    return _error("No uploaded archive to discard.")
                if not self.has_change_permission(request, stream):
                    return _error("Permission denied.", 403)

                status = get_processing_status()
                if status["status"] not in DISCARDABLE_STATUSES:
                    return _error("The archive cannot be discarded while processing is in progress.", 409)

                self._discard_uploaded_archive(stream, failed=status["status"] == "failed")
        except ProcessingInProgressError:
            return _error("Another operation is in progress.", 409)
        except OSError:
            logger.exception("Uploaded archive cleanup failed.")
            return _error("Unable to complete uploaded archive cleanup. Check server logs.", 500)

        request.session.pop(ACTIVATION_SESSION_KEY, None)
        self.message_user(
            request,
            "Uploaded archive discarded successfully. Your existing background stream has not been modified.",
            level=messages.SUCCESS,
        )
        return _success()

    @staticmethod
    def _discard_uploaded_archive(stream, *, failed):
        """Clear the pending ZIP reference, delete it and clean failed output.

        The caller must hold the processing lock. Restore the database reference
        if deleting the archive raises an operating system error.
        """
        storage = stream.archive.storage
        archive_name = stream.archive.name
        previous_timestamp = stream.pending_uploaded_at
        fields = ["archive", "pending_uploaded_at"]

        stream.archive = ""
        stream.pending_uploaded_at = None
        stream.save(update_fields=fields)

        try:
            storage.delete(archive_name)
        except OSError:
            stream.archive = archive_name
            stream.pending_uploaded_at = previous_timestamp
            stream.save(update_fields=fields)
            raise

        if failed:
            stream.pending_track_names = ""
            stream.save(update_fields=["pending_track_names"])
            cleanup_prepared_files()

        reset_processing_status()
        safely_cleanup_orphaned_archives(stream)
