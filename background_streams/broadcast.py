"""Manage the dedicated background Ezstream process on Linux.

Scheduled shows and archive preparation are independent of this broadcast.
Callers must hold the processing lock when starting or stopping Ezstream.
"""

import json
import os
import select
import signal
import subprocess
import threading
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from django.conf import settings


EZSTREAM_BINARY = "/usr/bin/ezstream"
STOP_TIMEOUT = 5
VERIFY_TIMEOUT = 15
VERIFY_REQUEST_TIMEOUT = 3
VERIFY_RETRY_INTERVAL = 0.5
VERIFY_SAMPLE_SIZE = 4096


def get_broadcast_paths():
    """Return the runtime paths for the dedicated background broadcast."""
    root = Path(settings.BACKGROUND_STREAM_ROOT).resolve()
    return {
        "root": root,
        "config": root / "current" / "ezstream.xml",
        "pid": root / "ezstream.pid",
        "log": root / "ezstream.log",
    }


def get_boot_id():
    """Identify the current Linux boot session."""
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def get_process_start_time(pid):
    """Read process start time in clock ticks since boot (proc stat field 22)."""
    stat = Path(f"/proc/{pid}/stat").read_text()
    # The process name may contain spaces or parentheses.
    return int(stat.rsplit(")", 1)[1].split()[19])


def pid_matches_background_process(pid, start_time, boot_id):
    """Match the recorded identity and dedicated Ezstream configuration."""
    if type(pid) is not int or pid <= 1:
        return False

    paths = get_broadcast_paths()
    proc = Path(f"/proc/{pid}")
    try:
        if boot_id != get_boot_id() or get_process_start_time(pid) != start_time:
            return False
        if (proc / "exe").resolve(strict=True) != Path(EZSTREAM_BINARY).resolve():
            return False

        arguments = os.fsdecode((proc / "cmdline").read_bytes()).rstrip("\x00").split("\x00")
        config_index = arguments.index("-c") + 1
        return (
            arguments[config_index] == str(paths["config"])
            and os.getpgid(pid) == pid
            and get_process_start_time(pid) == start_time
        )
    except (OSError, ValueError, IndexError):
        return False


def _read_process_identity():
    """Read a well-formed PID record without asserting process ownership."""
    try:
        identity = json.loads(get_broadcast_paths()["pid"].read_text(encoding="utf-8"))
        if (
            type(identity["pid"]) is int
            and identity["pid"] > 1
            and type(identity["start_time"]) is int
            and isinstance(identity["boot_id"], str)
        ):
            return identity
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def get_background_stream_pid():
    """Return the validated managed PID, or None if ownership cannot be verified."""
    identity = _read_process_identity()
    if identity and pid_matches_background_process(
        identity["pid"], identity["start_time"], identity["boot_id"]
    ):
        return identity["pid"]
    return None


def is_background_stream_running():
    """Report managed process presence, not audio delivery."""
    return get_background_stream_pid() is not None


def write_process_identity(pid):
    """Atomically publish a private PID record that guards against PID reuse."""
    paths = get_broadcast_paths()
    identity = {
        "pid": pid,
        "start_time": get_process_start_time(pid),
        "boot_id": get_boot_id(),
    }
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=paths["root"],
            prefix=".ezstream-pid-", delete=False,
        ) as file:
            temporary_path = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            json.dump(identity, file, indent=4)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary_path, paths["pid"])
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return identity


def _stop_child(process):
    """Terminate and reap a child launched by this interpreter."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=STOP_TIMEOUT)


def start_background_stream():
    """Launch and identify Ezstream; caller must hold the processing lock."""
    paths = get_broadcast_paths()
    if is_background_stream_running():
        raise RuntimeError("The background stream is already running.")
    if not paths["config"].is_file():
        raise FileNotFoundError("The background stream configuration does not exist.")
    if not os.access(EZSTREAM_BINARY, os.X_OK):
        raise RuntimeError("The Ezstream executable is unavailable.")

    paths["pid"].unlink(missing_ok=True)
    with open(
        paths["log"], "ab",
        opener=lambda name, flags: os.open(name, flags, 0o600),
    ) as log_file:
        os.fchmod(log_file.fileno(), 0o600)
        process = subprocess.Popen(
            [EZSTREAM_BINARY, "-c", str(paths["config"])],
            cwd=str(paths["root"]),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    try:
        write_process_identity(process.pid)
        if process.poll() is not None:
            raise RuntimeError("Ezstream exited immediately after startup.")
        if get_background_stream_pid() != process.pid:
            raise RuntimeError("Unable to validate the broadcast process.")
        # Reap the child if this interpreter remains alive after launch.
        threading.Thread(target=process.wait, daemon=True).start()
    except BaseException:
        # Retain the identity if termination fails, for subsequent recovery.
        _stop_child(process)
        paths["pid"].unlink(missing_ok=True)
        raise
    return process.pid


def _wait_for_exit(pid_fd, timeout):
    """Wait for the kernel to report exit of the exact process held by pidfd."""
    poller = select.poll()
    poller.register(pid_fd, select.POLLIN)
    events = poller.poll(round(timeout * 1000))
    for _, event in events:
        if event & (select.POLLERR | select.POLLNVAL):
            raise RuntimeError("Unable to monitor the broadcast process descriptor.")
        if event & (select.POLLIN | select.POLLHUP):
            return True
    return False


def _signal_and_wait(pid_fd, sig):
    """Signal the exact managed process and wait for actual termination."""
    try:
        signal.pidfd_send_signal(pid_fd, sig)
    except ProcessLookupError:
        return True
    return _wait_for_exit(pid_fd, STOP_TIMEOUT)


def stop_background_stream():
    """Stop the managed process, escalating if needed; caller holds the lock.

    Return True if stopped, or False if no validated managed process exists.
    Never signal a process solely because its numeric PID matches a record.
    """
    paths = get_broadcast_paths()
    identity = _read_process_identity()
    if not identity or not pid_matches_background_process(
        identity["pid"], identity["start_time"], identity["boot_id"]
    ):
        paths["pid"].unlink(missing_ok=True)
        return False

    pid = identity["pid"]
    try:
        pid_fd = os.pidfd_open(pid)
    except ProcessLookupError:
        paths["pid"].unlink(missing_ok=True)
        return False

    try:
        # Recheck the original identity after opening the kernel descriptor.
        if not pid_matches_background_process(pid, identity["start_time"], identity["boot_id"]):
            if not _wait_for_exit(pid_fd, 0):
                raise RuntimeError("Broadcast process identity changed.")
        elif not _signal_and_wait(pid_fd, signal.SIGTERM):
            if not _signal_and_wait(pid_fd, signal.SIGKILL):
                raise RuntimeError("Unable to stop the background broadcast.")
    finally:
        os.close(pid_fd)

    paths["pid"].unlink(missing_ok=True)
    return True


def verify_background_stream(timeout=VERIFY_TIMEOUT):
    """Check managed process continuity and MP3 delivery from the Icecast mount.

    This is a delivery probe, not proof of source ownership or audio identity.
    Network timeouts apply to socket operations rather than an absolute deadline.
    """
    if timeout <= 0:
        raise ValueError("Playback verification timeout must be positive.")

    host = settings.EZSTREAM_HOST
    port = settings.EZSTREAM_PORT
    mountpoint = settings.BACKGROUND_MOUNTPOINT.lstrip("/")
    url = f"http://{host}:{port}/{mountpoint}"
    deadline = time.monotonic() + timeout
    identity = _read_process_identity()
    if not identity or not pid_matches_background_process(
        identity["pid"], identity["start_time"], identity["boot_id"]
    ):
        raise RuntimeError("The background broadcast process is not running.")

    def same_process_running():
        return pid_matches_background_process(
            identity["pid"], identity["start_time"], identity["boot_id"]
        )

    last_error = "Verification deadline expired."
    while (remaining := deadline - time.monotonic()) > 0:
        if not same_process_running():
            raise RuntimeError("The background broadcast stopped during verification.")
        try:
            with urlopen(url, timeout=min(VERIFY_REQUEST_TIMEOUT, remaining)) as response:
                content_type = response.headers.get_content_type()
                if content_type != "audio/mpeg":
                    raise RuntimeError(f"Unexpected stream content type: {content_type}")
                audio_data = response.read(VERIFY_SAMPLE_SIZE)
                if len(audio_data) != VERIFY_SAMPLE_SIZE:
                    raise RuntimeError(f"Incomplete audio sample: {len(audio_data)} bytes.")
            if not same_process_running():
                raise RuntimeError("The background broadcast stopped during verification.")
            if time.monotonic() <= deadline:
                return True
            last_error = "Audio sample arrived after the verification deadline."
        except (OSError, RuntimeError) as exception:
            last_error = str(exception)
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(VERIFY_RETRY_INTERVAL, remaining))

    raise RuntimeError(f"Unable to verify background stream playback: {last_error}")
