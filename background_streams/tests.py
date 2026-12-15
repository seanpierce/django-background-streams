"""Regression tests for background stream preparation, activation and administration.

All runtime files are isolated. Broadcast operations are mocked; the optional
FFmpeg tests convert generated audio rather than contacting a streaming server.
"""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import Mock, patch
from zipfile import ZipFile

from django.contrib.admin import AdminSite
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.db import IntegrityError, transaction
from django.test import RequestFactory, SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from . import broadcast, services, status, stream_assets, stream_audio, stream_storage
from .admin import BackgroundStreamAdmin
from .locks import ProcessingInProgressError, inherited_processing_lock, is_processing_locked, processing_lock
from .models import BackgroundStream


class RuntimeMixin:
    """Redirect runtime paths and model storage before creating any records."""

    def setUp(self):
        super().setUp()
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        overrides = override_settings(
            BACKGROUND_STREAM_ROOT=str(self.root),
            EZSTREAM_HOST="127.0.0.1",
            EZSTREAM_PORT=8001,
            BACKGROUND_MOUNTPOINT="/test-only",
            EZSTREAM_PASSWORD="test-password",
        )
        overrides.enable()
        self.addCleanup(overrides.disable)
        storage = patch.object(
            BackgroundStream._meta.get_field("archive"),
            "storage", FileSystemStorage(location=self.root),
        )
        storage.start()
        self.addCleanup(storage.stop)
        for directory in ("current/audio", "temp/audio", "temp/uploads"):
            (self.root / directory).mkdir(parents=True)
            (self.root / directory / ".gitkeep").touch()

    def make_assets(self, directory, name):
        """Create synthetic assets for filesystem tests, not playable audio."""
        directory = self.root / directory
        audio = directory / "audio" / name
        audio.parent.mkdir(parents=True, exist_ok=True)
        audio.write_bytes(b"synthetic audio fixture")
        stream_assets.generate_playlist(directory)
        stream_assets.generate_ezstream_config(directory)
        return audio

    def snapshot(self, directory="current"):
        return {str(p.relative_to(self.root)): p.read_bytes()
                for p in (self.root / directory).rglob("*") if p.is_file()}

    def prepared_record(self):
        return SimpleNamespace(archive=None, pending_track_names="New.mp3")


class RuntimeInitializationTests(RuntimeMixin, SimpleTestCase):
    """Verify automatic and safe runtime directory initialization."""

    def setUp(self):
        super().setUp()

        # Simulate a completely fresh installation.
        shutil.rmtree(self.root)

    def test_creates_missing_runtime_directories(self):
        self.assertFalse(self.root.exists())

        with processing_lock():
            stream_storage.initialize_runtime_directories()

        for name in (
            "",
            "current",
            "current/audio",
            "temp",
            "temp/audio",
            "temp/uploads",
        ):
            with self.subTest(directory=name):
                directory = self.root / name

                self.assertTrue(directory.is_dir())
                self.assertEqual(
                    stat.S_IMODE(directory.stat().st_mode),
                    0o700,
                )

        self.assertFalse((self.root / "rollback").exists())
        self.assertFalse((self.root / "temp/extraction").exists())

    def test_repeated_initialization_preserves_assets(self):
        with processing_lock():
            stream_storage.initialize_runtime_directories()

            self.make_assets("current", "Existing.mp3")
            before = self.snapshot()

            stream_storage.initialize_runtime_directories()

        self.assertEqual(self.snapshot(), before)

    def test_missing_active_directories_are_not_recreated(self):
        with processing_lock():
            with self.assertRaises(FileNotFoundError):
                stream_storage.initialize_runtime_directories(
                    require_current=True,
                )

        self.assertFalse((self.root / "current").exists())

    def test_unresolved_rollback_blocks_initialization(self):
        with processing_lock():
            (self.root / "rollback").mkdir()

            with self.assertRaises(RuntimeError):
                stream_storage.initialize_runtime_directories()

        self.assertFalse((self.root / "current").exists())

    def test_symlinked_directory_is_rejected(self):
        with processing_lock():
            target = self.root / "other"
            target.mkdir()

            (self.root / "current").symlink_to(
                target,
                target_is_directory=True,
            )

            with self.assertRaises(ValueError):
                stream_storage.initialize_runtime_directories()

        self.assertFalse((target / "audio").exists())

    def test_file_in_place_of_directory_is_rejected(self):
        with processing_lock():
            (self.root / "temp").write_text("invalid")

            with self.assertRaises(NotADirectoryError):
                stream_storage.initialize_runtime_directories()

        self.assertFalse((self.root / "current").exists())


class LockTests(RuntimeMixin, SimpleTestCase):
    def test_exclusive_lock_and_release(self):
        self.assertFalse(is_processing_locked())
        with processing_lock():
            self.assertTrue(is_processing_locked())
            with self.assertRaises(ProcessingInProgressError):
                with processing_lock():
                    pass
        self.assertFalse(is_processing_locked())
        self.assertTrue((self.root / "processing.lock").exists())

    def test_inherited_descriptor_keeps_lock_after_parent_closes(self):
        with processing_lock() as handle:
            duplicate = os.dup(handle.fileno())
        with inherited_processing_lock(duplicate):
            self.assertTrue(is_processing_locked())
        self.assertFalse(is_processing_locked())

    def test_inherited_descriptor_rejects_unrelated_file(self):
        fd = os.open(self.root / "unrelated", os.O_CREAT | os.O_WRONLY, 0o600)
        with processing_lock():
            with self.assertRaises(ValueError):
                with inherited_processing_lock(fd):
                    pass

    def test_worker_inherits_lock_across_process_boundary(self):
        code = "import sys; print('ready', flush=True); sys.stdin.read()"
        child = None
        try:
            with processing_lock() as handle:
                child = subprocess.Popen(
                    [sys.executable, "-u", "-c", code],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    pass_fds=(handle.fileno(),),
                )
            self.assertTrue(is_processing_locked())
            child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0)
            self.assertFalse(is_processing_locked())
        finally:
            if child is not None and child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


class StatusTests(RuntimeMixin, SimpleTestCase):
    def test_missing_status_defaults_to_idle(self):
        self.assertEqual(status.get_processing_status(), status.default_processing_status())

    def test_update_preserves_fields_and_private_permissions(self):
        with processing_lock():
            status.write_processing_status({"status": "processing", "total_tracks": 4})
            result = status.update_processing_status(processed_tracks=2)
        self.assertEqual(result, status.get_processing_status())
        self.assertEqual(result["total_tracks"], 4)
        self.assertEqual(result["processed_tracks"], 2)
        self.assertIsNotNone(result["updated_at"])
        self.assertEqual(stat.S_IMODE(status.get_status_path().stat().st_mode), 0o600)

    def test_corrupt_json_is_reported_without_overwriting(self):
        path = status.get_status_path()
        path.write_text("{invalid", encoding="utf-8")
        with self.assertLogs(status.__name__, level="ERROR"):
            self.assertEqual(status.get_processing_status()["status"], "failed")
        self.assertEqual(path.read_text(), "{invalid")

    def test_abandoned_processing_is_marked_failed(self):
        for state in ("processing", "finalizing"):
            with self.subTest(state=state):
                with processing_lock():
                    status.write_processing_status({"status": state, "current_track": "Track"})
                result = status.recover_interrupted_processing()
                self.assertEqual(result["status"], "failed")
                self.assertIsNone(result["current_track"])
                self.assertIsNotNone(result["finished_at"])

    def test_active_worker_is_not_marked_failed(self):
        with processing_lock():
            original = status.write_processing_status({"status": "processing"})
            self.assertEqual(status.recover_interrupted_processing(), original)

    def test_reset_restores_idle(self):
        with processing_lock():
            status.write_processing_status({"status": "failed", "error": "test"})
            result = status.reset_processing_status()
        self.assertEqual(result["status"], "idle")
        self.assertIsNone(result["error"])


class AudioTests(RuntimeMixin, SimpleTestCase):
    def test_filename_sanitization_and_duplicate_handling(self):
        directory = self.root / "temp/audio"
        metadata = {"artist": "Artist", "title": "Title"}
        first = stream_audio.generate_audio_filename(directory, metadata, "original.wav")
        self.assertEqual(first.name, "Artist - Title.mp3")
        first.touch()
        second = stream_audio.generate_audio_filename(directory, metadata, "original.wav")
        self.assertEqual(second.name, "Artist - Title (2).mp3")
        self.assertEqual(stream_audio.sanitize_filename("  Café / Test  "), "Café _ Test")
        long_name = stream_audio.generate_audio_filename(directory, {"title": "é" * 300}, "x.wav")
        self.assertLessEqual(len(long_name.name.encode("utf-8")), 255)

    def test_case_insensitive_collision(self):
        directory = self.root / "temp/audio"
        (directory / "ARTIST - TITLE.MP3").touch()
        result = stream_audio.generate_audio_filename(directory, {"artist": "Artist", "title": "Title"}, "x.wav")
        self.assertEqual(result.name, "Artist - Title (2).mp3")


class AssetTests(RuntimeMixin, SimpleTestCase):
    def test_playlist_and_xml_match_prepared_assets(self):
        audio = self.make_assets("temp", "New.mp3")
        self.assertEqual(stream_assets.validate_prepared_stream(self.prepared_record()), [audio])
        config = self.root / "temp/ezstream.xml"
        tree = ET.parse(config)
        self.assertEqual(tree.findtext("intakes/intake/shuffle"), "1")
        self.assertEqual(tree.findtext("intakes/intake/stream_once"), "0")
        self.assertEqual(tree.findtext("streams/stream/mountpoint"), "/test-only")
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

    def test_mismatched_playlist_or_metadata_is_rejected(self):
        self.make_assets("temp", "New.mp3")
        record = self.prepared_record()
        record.pending_track_names = "Wrong.mp3"
        with self.assertRaises(ValueError):
            stream_assets.validate_prepared_stream(record)
        record.pending_track_names = "New.mp3"
        (self.root / "temp/playlist.m3u").write_text("/wrong.mp3\n")
        with self.assertRaises(ValueError):
            stream_assets.validate_prepared_stream(record)

    def test_invalid_xml_is_rejected(self):
        self.make_assets("temp", "New.mp3")
        (self.root / "temp/ezstream.xml").write_text("<broken")
        with self.assertRaises(ValueError):
            stream_assets.validate_prepared_stream(self.prepared_record())

    def test_symlinked_audio_is_rejected(self):
        target = self.make_assets("current", "New.mp3")
        (self.root / "temp/audio/New.mp3").symlink_to(target)
        with self.assertRaises(ValueError):
            stream_assets.generate_playlist()

    def test_cleanup_preserves_active_assets_and_uploads(self):
        self.make_assets("current", "Old.mp3")
        before = self.snapshot()
        self.make_assets("temp", "New.mp3")
        archive = self.root / "temp/uploads/keep.zip"
        archive.write_bytes(b"zip fixture")
        extraction = self.root / "temp/extraction"
        extraction.mkdir()
        (extraction / "source.wav").touch()
        with processing_lock():
            stream_storage.cleanup_prepared_files()
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(archive.exists())
        self.assertFalse(extraction.exists())
        self.assertFalse((self.root / "temp/audio/New.mp3").exists())
        self.assertTrue((self.root / "temp/audio/.gitkeep").exists())

    def test_orphan_cleanup_dry_run_and_reference_protection(self):
        uploads = self.root / "temp/uploads"
        keep, orphan = uploads / "keep.zip", uploads / "orphan.zip"
        keep.write_bytes(b"keep")
        orphan.write_bytes(b"orphan")
        (uploads / "other.txt").touch()
        record = SimpleNamespace(archive=SimpleNamespace(path=str(keep)))
        with processing_lock():
            self.assertEqual(stream_storage.cleanup_orphaned_archives(record), [{"name": "orphan.zip", "size": 6}])
            self.assertTrue(orphan.exists())
            stream_storage.cleanup_orphaned_archives(record, dry_run=False)
        self.assertTrue(keep.exists())
        self.assertFalse(orphan.exists())
        self.assertTrue((uploads / "other.txt").exists())

    def test_promotion_and_rollback_restore_original_assets(self):
        self.make_assets("current", "Old.mp3")
        self.make_assets("temp", "New.mp3")
        before = self.snapshot()
        pending = self.snapshot("temp")
        with processing_lock():
            services.promote_prepared_assets(self.root)
            self.assertTrue((self.root / "current/audio/New.mp3").exists())
            services.rollback_promoted_assets(self.root)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot("temp"), pending)
        self.assertFalse((self.root / "rollback").exists())

    def test_promotion_failure_reverses_completed_moves(self):
        self.make_assets("current", "Old.mp3")
        self.make_assets("temp", "New.mp3")
        before, pending = self.snapshot(), self.snapshot("temp")
        rename = Path.rename
        def fail_on_replacement(path, destination):
            if path == self.root / "temp/playlist.m3u":
                raise OSError("injected rename failure")
            return rename(path, destination)
        with processing_lock(), patch.object(Path, "rename", fail_on_replacement):
            with self.assertRaises(OSError):
                services.promote_prepared_assets(self.root)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.snapshot("temp"), pending)
        self.assertFalse((self.root / "rollback").exists())


class ModelTests(RuntimeMixin, TransactionTestCase):
    def test_singleton_and_state_properties(self):
        stream = BackgroundStream.objects.create()
        self.assertEqual(stream.pk, BackgroundStream.SINGLETON_PK)
        self.assertFalse(stream.has_archive)
        self.assertFalse(stream.has_prepared_stream)
        self.assertFalse(stream.has_active_stream)
        stream.pending_track_names = "New.mp3"
        self.assertTrue(stream.has_prepared_stream)
        stream.activated_at = timezone.now()
        stream.track_names = "Old.mp3"
        self.assertTrue(stream.has_active_stream)
        stream.archive = "temp/uploads/new.zip"
        self.assertTrue(stream.has_archive)
        self.assertFalse(stream.has_prepared_stream)

    def test_database_rejects_non_singleton_id(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            BackgroundStream.objects.bulk_create([BackgroundStream(pk=2)])


class WorkflowTests(RuntimeMixin, TransactionTestCase):
    """Use real database commits; never start or stop a real broadcast."""

    def setUp(self):
        super().setUp()

        original_run = services.subprocess.run

        def mock_run(command, *args, **kwargs):
            if command[:3] == ["sudo", "-n", "-l"]:
                return services.subprocess.CompletedProcess(command, 0)

            return original_run(command, *args, **kwargs)

        patcher = patch.object(
            services.subprocess, "run", side_effect=mock_run
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.make_assets("current", "Old.mp3")
        self.stream = BackgroundStream.objects.create(
            track_names="Old.mp3",
            uploaded_at=timezone.now(),
            activated_at=timezone.now(),
        )
        self.original = self.snapshot()

    def upload(self, *, valid_audio=True):
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as archive:
            if valid_audio:
                samples = io.BytesIO()
                with wave.open(samples, "wb") as wav:
                    wav.setnchannels(1)
                    wav.setsampwidth(2)
                    wav.setframerate(44100)
                    wav.writeframes(b"\x00\x00" * 22050)
                archive.writestr("album/Track.wav", samples.getvalue())
                archive.writestr("__MACOSX/ignored.wav", b"ignored")
                archive.writestr("album/.hidden.wav", b"ignored")
            else:
                archive.writestr("readme.txt", "No audio")
        self.stream.archive.save("fixture.zip", ContentFile(buffer.getvalue()), save=False)
        self.stream.pending_uploaded_at = timezone.now()
        self.stream.save()
        return Path(self.stream.archive.path)

    def prepare_fixture(self):
        self.make_assets("temp", "New.mp3")
        self.stream.pending_track_names = "New.mp3"
        self.stream.pending_uploaded_at = timezone.now()
        self.stream.save()
        with processing_lock():
            status.write_processing_status({"status": "completed"})

    @skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required")
    def test_actual_audio_preparation_preserves_active_stream(self):
        archive = self.upload()
        result = services.process_background_stream(self.stream)
        self.stream.refresh_from_db()
        self.assertEqual(result["track_count"], 1)
        self.assertFalse(archive.exists())
        self.assertTrue(self.stream.has_prepared_stream)
        self.assertEqual(self.stream.track_names, "Old.mp3")
        self.assertEqual(self.snapshot(), self.original)
        with processing_lock():
            files = stream_assets.validate_prepared_stream(self.stream)
        stream_audio.validate_mp3(files[0])
        self.assertEqual(status.get_processing_status()["status"], "completed")
        self.assertFalse((self.root / "temp/extraction").exists())

    def test_archive_without_audio_fails_without_losing_upload(self):
        archive = self.upload(valid_audio=False)
        with self.assertRaises(ValueError):
            services.process_background_stream(self.stream)
        self.stream.refresh_from_db()
        self.assertTrue(archive.exists())
        self.assertTrue(self.stream.has_archive)
        self.assertFalse(self.stream.has_prepared_stream)
        self.assertEqual(status.get_processing_status()["status"], "failed")
        self.assertEqual(self.snapshot(), self.original)

    def test_unresolved_rollback_blocks_preparation(self):
        archive = self.upload()
        (self.root / "rollback").mkdir()
        with self.assertRaises(RuntimeError):
            services.process_background_stream(self.stream)
        self.assertTrue(archive.exists())
        self.assertEqual(self.snapshot(), self.original)

    def test_activation_permission_denied_preserves_assets(self):
        self.prepare_fixture()
        previous_time = self.stream.activated_at

        with patch.object(
            services.subprocess,
            "run",
            side_effect=services.subprocess.CalledProcessError(1, "sudo"),
        ), patch.object(
            services, "start_background_stream"
        ) as start, patch.object(
            services, "stop_background_stream"
        ) as stop:
            with self.assertRaises(services.subprocess.CalledProcessError):
                services.activate_background_stream(self.stream)

        start.assert_not_called()
        stop.assert_not_called()

        self.stream.refresh_from_db()

    def test_activation_commits_only_after_verification(self):
        self.prepare_fixture()
        with patch.object(services, "is_background_stream_running", return_value=False), \
             patch.object(services, "start_background_stream", return_value=12345), \
             patch.object(services, "verify_background_stream", return_value=True) as verify, \
             patch.object(services, "stop_background_stream"):
            result = services.activate_background_stream(self.stream)
        verify.assert_called_once()
        self.stream.refresh_from_db()
        self.assertEqual(result["pid"], 12345)
        self.assertEqual(self.stream.track_names, "New.mp3")
        self.assertFalse(self.stream.has_prepared_stream)
        self.assertFalse((self.root / "rollback").exists())
        self.assertTrue((self.root / "current/audio/New.mp3").exists())
        self.assertEqual(status.get_processing_status()["status"], "idle")

    def test_failed_activation_restores_previous_broadcast_and_metadata(self):
        self.prepare_fixture()
        previous_time = self.stream.activated_at
        running = True
        def stop():
            nonlocal running
            running = False
        def start():
            nonlocal running
            running = True
            return 12345
        with patch.object(services, "is_background_stream_running", side_effect=lambda: running), \
             patch.object(services, "start_background_stream", side_effect=start) as launch, \
             patch.object(services, "stop_background_stream", side_effect=stop), \
             patch.object(services, "verify_background_stream", side_effect=[RuntimeError("verification failed"), True]), \
             self.assertLogs(services.__name__, level="ERROR"):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                services.activate_background_stream(self.stream)
        self.stream.refresh_from_db()
        self.assertEqual(launch.call_count, 2)
        self.assertTrue(running)
        self.assertEqual(self.stream.activated_at, previous_time)
        self.assertEqual(self.stream.track_names, "Old.mp3")
        self.assertTrue(self.stream.has_prepared_stream)
        self.assertEqual(self.snapshot(), self.original)
        self.assertFalse((self.root / "rollback").exists())
        with processing_lock():
            stream_assets.validate_prepared_stream(self.stream)

    def test_discard_prepared_preserves_active_stream(self):
        self.prepare_fixture()
        services.discard_prepared_stream(self.stream)
        self.stream.refresh_from_db()
        self.assertFalse(self.stream.has_prepared_stream)
        self.assertIsNone(self.stream.pending_uploaded_at)
        self.assertEqual(self.snapshot(), self.original)
        self.assertFalse((self.root / "temp/audio/New.mp3").exists())


class FreshInstallationTests(RuntimeMixin, TransactionTestCase):
    """Exercise streaming workflows without preexisting runtime directories."""

    def setUp(self):
        super().setUp()

        original_run = services.subprocess.run

        def mock_run(command, *args, **kwargs):
            if command[:3] == ["sudo", "-n", "-l"]:
                return services.subprocess.CompletedProcess(command, 0)

            return original_run(command, *args, **kwargs)

        patcher = patch.object(
            services.subprocess, "run", side_effect=mock_run
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        shutil.rmtree(self.root)

        self.stream = BackgroundStream.objects.create()

    def prepare_fixture(self):
        self.make_assets("temp", "New.mp3")

        self.stream.pending_track_names = "New.mp3"
        self.stream.pending_uploaded_at = timezone.now()

        self.stream.save()

    @skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "FFmpeg and FFprobe required",
    )
    def test_first_preparation_and_activation(self):
        self.assertFalse(self.root.exists())

        samples = io.BytesIO()

        with wave.open(samples, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(44100)
            wav.writeframes(b"\x00\x00" * 22050)

        buffer = io.BytesIO()

        with ZipFile(buffer, "w") as archive:
            archive.writestr(
                "Track.wav",
                samples.getvalue(),
            )

        self.stream.archive.save(
            "fixture.zip",
            ContentFile(buffer.getvalue()),
            save=False,
        )

        self.stream.pending_uploaded_at = timezone.now()
        self.stream.save()

        self.assertFalse((self.root / "current").exists())

        result = services.process_background_stream(self.stream)

        self.stream.refresh_from_db()

        self.assertEqual(result["track_count"], 1)
        self.assertTrue(self.stream.has_prepared_stream)
        self.assertFalse(self.stream.has_archive)
        self.assertTrue((self.root / "current/audio").is_dir())
        self.assertTrue((self.root / "temp/audio/Track.mp3").is_file())

        with (
            patch.object(
                services,
                "is_background_stream_running",
                return_value=False,
            ),
            patch.object(
                services,
                "start_background_stream",
                return_value=12345,
            ),
            patch.object(
                services,
                "verify_background_stream",
                return_value=True,
            ),
            patch.object(
                services,
                "stop_background_stream",
            ),
        ):
            result = services.activate_background_stream(self.stream)

        self.stream.refresh_from_db()

        self.assertEqual(result["track_count"], 1)
        self.assertTrue(self.stream.has_active_stream)
        self.assertFalse(self.stream.has_prepared_stream)

        self.assertTrue(
            (self.root / "current/audio/Track.mp3").is_file()
        )

        self.assertFalse((self.root / "rollback").exists())

    def test_first_activation_without_current_directory(self):
        self.prepare_fixture()

        self.assertFalse((self.root / "current").exists())

        with (
            patch.object(
                services,
                "is_background_stream_running",
                return_value=False,
            ),
            patch.object(
                services,
                "start_background_stream",
                return_value=12345,
            ),
            patch.object(
                services,
                "verify_background_stream",
                return_value=True,
            ),
            patch.object(
                services,
                "stop_background_stream",
            ),
        ):
            result = services.activate_background_stream(self.stream)

        self.stream.refresh_from_db()

        self.assertEqual(result["track_count"], 1)
        self.assertTrue(self.stream.has_active_stream)
        self.assertFalse(self.stream.has_prepared_stream)

        self.assertTrue(
            (self.root / "current/audio/New.mp3").is_file()
        )

        self.assertFalse((self.root / "rollback").exists())

    def test_failed_first_activation_preserves_prepared_assets(self):
        self.prepare_fixture()

        with (
            patch.object(
                services,
                "is_background_stream_running",
                return_value=False,
            ),
            patch.object(
                services,
                "start_background_stream",
                return_value=12345,
            ),
            patch.object(
                services,
                "verify_background_stream",
                side_effect=RuntimeError("Verification failed"),
            ),
            patch.object(
                services,
                "stop_background_stream",
            ),
            self.assertLogs(
                services.__name__,
                level="ERROR",
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Verification failed",
            ):
                services.activate_background_stream(self.stream)

        self.stream.refresh_from_db()

        self.assertFalse(self.stream.has_active_stream)
        self.assertTrue(self.stream.has_prepared_stream)

        self.assertTrue(
            (self.root / "temp/audio/New.mp3").is_file()
        )

        self.assertFalse(
            (self.root / "current/audio/New.mp3").exists()
        )

        self.assertFalse((self.root / "rollback").exists())

        with processing_lock():
            stream_assets.validate_prepared_stream(self.stream)


class LauncherTests(RuntimeMixin, TransactionTestCase):
    def test_processing_worker_receives_lock_and_private_log(self):
        stream = BackgroundStream.objects.create()
        stream.archive.save("fixture.zip", ContentFile(b"fixture"))
        child = Mock(pid=12345)
        def launch(*args, **kwargs):
            self.assertTrue(is_processing_locked())
            fd, = kwargs["pass_fds"]
            self.assertTrue(os.path.samestat(os.fstat(fd), (self.root / "processing.lock").stat()))
            self.assertIn("process_background_stream", args[0])
            self.assertEqual(args[0][-1], str(fd))
            self.assertTrue(kwargs["start_new_session"])
            self.assertTrue(kwargs["close_fds"])
            return child
        with patch.object(services.subprocess, "Popen", side_effect=launch), \
             patch.object(services.threading, "Thread") as thread:
            self.assertEqual(services.start_background_stream_processing(), 12345)
        thread.return_value.start.assert_called_once()
        self.assertEqual(stat.S_IMODE((self.root / "processing.log").stat().st_mode), 0o600)
        self.assertFalse(is_processing_locked())


class BroadcastTests(RuntimeMixin, SimpleTestCase):
    def test_running_service(self):
        with patch.object(
            broadcast.subprocess,
            "check_output",
            return_value="12345\n",
        ):
            self.assertEqual(
                broadcast.get_background_stream_pid(), 12345
            )
            self.assertTrue(
                broadcast.is_background_stream_running()
            )

    def test_stopped_service(self):
        with patch.object(
            broadcast.subprocess,
            "check_output",
            return_value="0\n",
        ):
            self.assertFalse(
                broadcast.is_background_stream_running()
            )

    def test_playback_verification(self):
        response = Mock()
        response.headers.get_content_type.return_value = "audio/mpeg"
        response.read.return_value = b"a" * 4096

        with patch.object(
            broadcast,
            "is_background_stream_running",
            return_value=True,
        ), patch.object(broadcast, "urlopen") as open_url:
            open_url.return_value.__enter__.return_value = response
            self.assertTrue(broadcast.verify_background_stream())


class AdminTests(RuntimeMixin, TransactionTestCase):
    """Exercise endpoint handlers without relying on project URL configuration."""

    def setUp(self):
        super().setUp()
        self.admin = BackgroundStreamAdmin(BackgroundStream, AdminSite())
        self.stream = BackgroundStream.objects.create()
        self.factory = RequestFactory()

    def request(self, method="post"):
        request = getattr(self.factory, method)("/admin/test/")
        request.session = {}
        request.user = Mock(is_active=True, is_staff=True)
        return request

    def test_unauthorized_operation_does_not_launch_worker(self):
        with patch.object(self.admin, "has_change_permission", return_value=False), \
             patch("%s.start_background_stream_processing" % BackgroundStreamAdmin.__module__) as launch:
            response = self.admin.process_archive_view(self.request())
        self.assertEqual(response.status_code, 403)
        launch.assert_not_called()

    def test_accepted_activation_records_previous_timestamp(self):
        self.stream.activated_at = timezone.now()
        self.stream.save()
        request = self.request()
        with patch.object(self.admin, "has_change_permission", return_value=True), \
             patch("%s.start_background_stream_activation" % BackgroundStreamAdmin.__module__, return_value=12345):
            response = self.admin.activate_stream_view(request)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.content)["pid"], 12345)
        self.assertEqual(request.session["background_stream_pending_activation"]["previous_activated_at"], self.stream.activated_at.isoformat())

    def test_status_disables_mutations_while_locked(self):
        request = self.request("get")
        with processing_lock(), patch.object(self.admin, "has_view_or_change_permission", return_value=True), \
             patch.object(self.admin, "has_change_permission", return_value=True):
            response = self.admin.processing_status_view(request)
        data = json.loads(response.content)
        self.assertTrue(data["locked"])
        for key in ("can_upload", "can_process", "can_discard", "can_activate", "can_discard_prepared"):
            self.assertFalse(data[key], key)
