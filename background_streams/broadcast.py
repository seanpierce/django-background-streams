"""Control the background Ezstream service."""

import subprocess
import time
from urllib.request import urlopen

from django.conf import settings


SERVICE = "ezstream.service"
SYSTEMCTL = "/usr/bin/systemctl"


def get_background_stream_pid():
    result = subprocess.check_output(
        [SYSTEMCTL, "show", SERVICE, "--property=MainPID", "--value"],
        text=True,
        timeout=5,
    )
    return int(result.strip()) or None


def is_background_stream_running():
    return get_background_stream_pid() is not None


def start_background_stream():
    subprocess.run(
        ["sudo", "-n", SYSTEMCTL, "start", SERVICE],
        check=True,
        timeout=30,
    )

    pid = get_background_stream_pid()

    if not pid:
        raise RuntimeError("Ezstream failed to start.")

    return pid


def stop_background_stream():
    subprocess.run(
        ["sudo", "-n", SYSTEMCTL, "stop", SERVICE],
        check=True,
        timeout=30,
    )


def verify_background_stream(timeout=15):
    url = (
        f"http://{settings.EZSTREAM_HOST}:"
        f"{settings.EZSTREAM_PORT}/"
        f"{settings.BACKGROUND_MOUNTPOINT.lstrip('/')}"
    )

    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        try:
            if is_background_stream_running():
                with urlopen(url, timeout=3) as response:
                    if (
                        response.headers.get_content_type() == "audio/mpeg"
                        and response.read(4096)
                    ):
                        return True

        except OSError:
            pass

        time.sleep(0.5)

    raise RuntimeError("Unable to verify background stream playback.")