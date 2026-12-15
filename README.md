# Django Background Streams

`django-background-streams` is a reusable Django application for managing a continuous background radio stream with FFmpeg, Ezstream and Icecast.

Upload a ZIP archive of music through Django's administration interface, prepare a streaming-ready playlist in the background, and activate it when ready. The existing broadcast continues during preparation. Activation verifies playback before committing the replacement and attempts to restore the previous stream if switching fails.

The application maintains one active stream and one pending replacement. It is designed for internet radio stations, automated music channels and other continuous audio services that need a straightforward administrative workflow without Celery, Redis or an external task queue.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Django configuration](#django-configuration)
- [Icecast setup](#icecast-setup)
- [Using the admin interface](#using-the-admin-interface)
- [Management commands](#management-commands)
- [Runtime storage](#runtime-storage)
- [Architecture](#architecture)
- [Local development and testing](#local-development-and-testing)
- [Production considerations](#production-considerations)
- [Troubleshooting](#troubleshooting)

## Features

- ZIP archive uploads through the Django admin.
- Support for MP3, WAV, AIFF, AIF, FLAC, M4A, AAC, OGG, OPUS and WMA input files, subject to the installed FFmpeg codecs.
- Individual file extraction and conversion to minimize temporary disk usage.
- Consistent stereo MP3 output at 44.1 kHz and 128 kbps constant bitrate.
- Preservation of useful textual metadata, including artist and title, with embedded artwork removed.
- Sanitized audio filenames and collision handling.
- FFprobe validation of converted audio.
- Automatic M3U playlist and Ezstream XML generation with shuffled, continuous playback.
- Background preparation and activation using separate Python subprocesses.
- Processing progress, track listings and confirmation dialogs in the admin.
- Automatic initialization of private runtime directories.
- Filesystem locking to prevent conflicting operations.
- Systemd-managed Ezstream broadcasting with automatic restart and playback verification.
- Playback verification and best-effort rollback during activation.
- Cleanup of successfully processed archives and superseded streaming assets.

Preparation does not intentionally interrupt the active stream. Activation requires switching the broadcast process and may cause a brief interruption. This package is not a scheduled-show manager, listener-facing audio player or general-purpose streaming server.

## Requirements

| Component | Requirement |
| --- | --- |
| Python | 3.12 or newer |
| Django | 6.0.x (`>=6.0,<6.1`) |
| Operating system | Linux with systemd and `flock` support |
| FFmpeg | Audio conversion with the `libmp3lame` encoder |
| FFprobe | Audio validation |
| Ezstream | Executable at `/usr/bin/ezstream`, supporting the generated `servers`, `streams` and `intakes` XML configuration |
| Icecast | A reachable server with source authentication and a dedicated mountpoint |
| Django project | Standard admin, authentication, sessions, messages, static files and a `manage.py` at `settings.BASE_DIR` |

The package has been tested with Python 3.12 and Django 6.0.6 on Linux. Other Python versions and distributions have not been independently verified. Native Windows and macOS are not supported by the current Linux-specific process management implementation. WSL 2 with a compatible Linux distribution is suitable for local development.

### Install system dependencies

On Debian or Ubuntu:

```bash
sudo apt update
sudo apt install ffmpeg ezstream
```

If you also need a local Icecast server:

```bash
sudo apt install icecast2
```

Icecast can run on a separate host; it does not need to be installed locally if an existing server is available.

Verify the required tools:

```bash
ffmpeg -version
ffprobe -version
/usr/bin/ezstream -V
ffmpeg -hide_banner -encoders | grep libmp3lame
```

## Installation

The distribution name is `django-background-streams`. Its Python import name and Django application label are both `background_streams`.

Activate your host Django project's virtual environment before installing.

### Install from GitHub

Install a pinned release directly from GitHub using pip:

```bash
python -m pip install "django-background-streams @ git+https://github.com/seanpierce/django-background-streams.git@v0.1.2"
```

Git must be installed to use a Git-based installation. No PyPI publication is required.

For reproducible deployments, add the same pinned requirement to your project's `requirements.txt` or dependency configuration. Avoid tracking an unpinned development branch in production.

### Install from a local checkout

```bash
python -m pip install /path/to/django-background-streams
```

For development, use an editable installation so source changes are immediately available to the host project:

```bash
python -m pip install -e /path/to/django-background-streams
```

### Install a built wheel

If you have built or obtained the release wheel:

```bash
python -m pip install /path/to/django_background_streams-0.1.2-py3-none-any.whl
```

Verify installation:

```bash
python -m pip show django-background-streams
python -m pip check
python -c 'import background_streams; print(background_streams.__file__)'
```

## Django configuration

### 1. Register the application

Add the following entry to your existing `INSTALLED_APPS` in `settings.py`:

```python
INSTALLED_APPS = [
    # Existing applications, including Django admin dependencies.
    "background_streams.apps.BackgroundStreamsConfig",
]
```

The standard Django admin must be enabled, including its authentication, session, message, template and static-file configuration. If the admin is not already exposed, add it to your project's URL configuration:

```python
from django.contrib import admin
from django.urls import path

urlpatterns = [
    path("admin/", admin.site.urls),
]
```

Retain any existing URL patterns. No separate application URL include is required; the package registers its workflow endpoints through Django admin.

### 2. Configure the stream

Add these settings to your host project, adjusting the paths and connection details to suit your deployment:

```python
import os
from pathlib import Path

BACKGROUND_STREAM_ROOT = Path(BASE_DIR) / "runtime" / "background_streams"
BACKGROUND_MOUNTPOINT = "/background.mp3"

EZSTREAM_HOST = "127.0.0.1"
EZSTREAM_PORT = 8001
EZSTREAM_PASSWORD = os.environ["EZSTREAM_PASSWORD"]
```

Supply `EZSTREAM_PASSWORD` through your application's environment or secret-management configuration before running Django commands or starting the web service. The password must be available to the subprocesses launched by Django as well. Do not commit real credentials.

The port and mountpoint above are examples, not package defaults. Use your actual Icecast connection details. All five settings must be defined by the host project.

| Setting | Description |
| --- | --- |
| `BACKGROUND_STREAM_ROOT` | Absolute, private filesystem directory for archives, audio, configuration, logs and process state. |
| `BACKGROUND_MOUNTPOINT` | Dedicated Icecast mountpoint, including its leading slash. |
| `EZSTREAM_HOST` | Icecast hostname or IP address reachable from the Django host. |
| `EZSTREAM_PORT` | Icecast listening port. |
| `EZSTREAM_PASSWORD` | Icecast source authentication password. |
| `BASE_DIR` | Existing Django project setting. The task launcher expects `manage.py` directly inside this directory. |

The current implementation uses the Icecast source username `source` and verifies playback over HTTP using the configured host, port and mountpoint. The connection must support that arrangement.

### 3. Configure private runtime storage

The package automatically creates its required runtime directories
when needed. No manual directory creation is necessary.

Uploading an archive initializes the required upload storage.
Preparation and activation initialize the remaining runtime
directories under the exclusive processing lock.

The configured runtime root does not need to exist before
installation, migration or Django startup. Its parent location
must be writable by the account running Django.

New runtime directories are created with restrictive permissions
(`0700`), and uploaded archives use file permissions of `0600`.
Existing directory permissions are not automatically changed.

Ensure the Django worker account can read, write and traverse the
runtime tree, launch FFmpeg and Ezstream, and manage the associated
processes.

Keep the runtime directory outside publicly served media and static
roots. All runtime subdirectories must reside on the same filesystem
so activation can promote assets using renames rather than copying
audio collections.

### 4. Apply migrations

```bash
python manage.py migrate
python manage.py check
```

The application creates the singleton model's database table through its bundled migrations. No separate application creation or migration generation is necessary.

### 5. Configure administrative access

If your project does not already have an administrator:

```bash
python manage.py createsuperuser
```

For delegated access, grant trusted staff the appropriate `BackgroundStream` view, add and change permissions. The admin permits only one stream record and disables record deletion.

### 6. Collect static files

For deployments using Django's static-file collection:

```bash
python manage.py collectstatic --noinput
```

Configure `STATIC_ROOT`, `STATIC_URL` and the production static-file server as usual. The package includes its admin templates, stylesheet and JavaScript modules. Ensure JavaScript modules are served with an appropriate JavaScript MIME type and that relative module imports remain available. The standard static-file storage has been tested; custom fingerprinting or post-processing configurations should be verified separately.

## Icecast setup

Use an existing Icecast installation or configure a local server. On a typical Debian or Ubuntu installation, the server configuration is located at `/etc/icecast2/icecast.xml`.

Configure the listening port and source password to match the Django settings. For example, the following fragments illustrate a port of 8001 and a dedicated MP3 mount:

```xml
<authentication>
    <source-password>REPLACE_WITH_A_SECURE_PASSWORD</source-password>
    <!-- Retain the other authentication settings required by your server. -->
</authentication>

<listen-socket>
    <port>8001</port>
</listen-socket>
```

These are fragments to integrate into the existing Icecast configuration, not a complete replacement file. Preserve other authentication, networking and mount settings. The package's generated Ezstream configuration supplies the mountpoint when connecting; a separate explicit mount definition is not normally necessary unless the server requires custom mount options.

After configuring Icecast, enable and start the service:

```bash
sudo systemctl enable --now icecast2
sudo systemctl status icecast2
```

If it was already running, apply configuration changes using the server's supported reload or restart procedure. Restarting a shared Icecast server can interrupt other broadcasts.

Check connectivity before attempting activation:

```bash
curl -I http://127.0.0.1:8001/
```

Reserve a mountpoint exclusively for the background stream. Do not configure another Ezstream instance or streaming client to publish to that same mountpoint. The package controls Ezstream through a dedicated systemd service named
`ezstream.service`. Do not launch another Ezstream process independently.

After successful activation, listeners can connect to a URL such as:

```text
http://127.0.0.1:8001/background.mp3
```

For remote listeners, substitute your public streaming hostname or reverse-proxy URL. Configure access controls, TLS and any public streaming endpoint separately. The loopback example is only accessible on the local host.

## Ezstream setup

The package uses systemd to manage the Ezstream broadcast process,
including startup, shutdown, automatic restart and logging.

### 1. Configure the systemd service

Create `/etc/systemd/system/ezstream.service`:

```ini
[Unit]
Description=Background Ezstream Broadcast
After=network.target icecast2.service
PartOf=icecast2.service

[Service]
Type=simple
User=django
Group=django
WorkingDirectory=/path/to/background_streams/current
ExecStart=/usr/bin/ezstream -c /path/to/background_streams/current/ezstream.xml
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Replace the example user, group and directory paths with those
appropriate for your installation. The service must have permission
to access the generated configuration, playlist and audio files.

The working directory must correspond to the `current` directory
under your configured background stream root.

Validate and load the service:

```bash
sudo systemd-analyze verify /etc/systemd/system/ezstream.service
sudo systemctl daemon-reload
```

### 2. Configure service permissions

The Django application requires permission to start and stop the
Ezstream service without an interactive password prompt.

Create a restricted sudoers configuration:

```bash
sudo visudo -f /etc/sudoers.d/background-streams
```

Add the following rule, replacing `django` with the operating system
user running your Django application:

```text
django ALL=(root) NOPASSWD: /usr/bin/systemctl start ezstream.service, /usr/bin/systemctl stop ezstream.service
```

Set the appropriate permissions and validate the configuration:

```bash
sudo chown root:root /etc/sudoers.d/background-streams
sudo chmod 0440 /etc/sudoers.d/background-streams
sudo visudo -c
```

### 3. Verify the service

```bash
systemctl show ezstream.service \
    -p LoadState \
    -p ActiveState \
    -p MainPID
```

On a new installation, the service should be loaded but inactive.
Do not start it before activating your first background stream
through the Django admin.

After successful activation, enable the service to automatically
start following a system reboot:

```bash
sudo systemctl enable ezstream.service
```

### 4. Troubleshooting

Inspect the service status and broadcast logs:

```bash
systemctl status ezstream.service
sudo journalctl -u ezstream.service -n 100 --no-pager
```

Follow broadcast logs in real time:

```bash
sudo journalctl -u ezstream.service -f
```

## Using the admin interface

For local development, start Django:

```bash
python manage.py runserver
```

Open `http://127.0.0.1:8000/admin/` and sign in. Locate **Background Streams** and create the single **Background Stream** record if one does not already exist.

### 1. Upload an archive

Select a ZIP archive containing audio files and save the record. Supported files may be organized into subdirectories inside the archive. Hidden files and common macOS archive metadata are ignored.

Use ordinary, unencrypted ZIP archives containing audio you are authorized to broadcast. Allow sufficient disk capacity for the archive, converted audio and the existing active stream.

### 2. Prepare the replacement

Start preparation using the admin's processing action. A separate management-command subprocess extracts, converts and validates each audio file, updates progress, and creates the pending playlist and Ezstream configuration.

The active stream continues independently during preparation. Following successful preparation, the uploaded ZIP is removed and the pending track listing is retained. If preparation fails, review the error and processing log before retrying or discarding the archive.

### 3. Review and activate

Review the prepared track listing and confirm activation when ready. The application stops the previous managed broadcast, preserves its assets temporarily, promotes the replacement, regenerates absolute configuration paths and starts Ezstream. Playback is verified before active database metadata is updated and old assets are removed.

If activation fails, the application attempts to restore the previous assets and restart the previous broadcast if it was running. A brief interruption is possible, and rollback is not guaranteed to succeed.

### 4. Discard a replacement

A prepared replacement can be discarded instead of activated. This removes the pending assets without intentionally modifying the active stream. Activate or discard a prepared replacement before uploading another archive.

## Management commands

The same operations used by the admin can be invoked directly from the host project's directory:

```bash
python manage.py process_background_stream
python manage.py activate_background_stream
```

| Command | Purpose |
| --- | --- |
| `process_background_stream` | Prepare the ZIP referenced by the singleton record. Requires an uploaded archive. |
| `activate_background_stream` | Activate an already prepared replacement. Changes the configured broadcast. |

These commands run synchronously when invoked directly. The admin launches them as detached subprocesses and transfers the processing lock to the child. The internal `--lock-fd` argument is reserved for that handoff; ordinary manual invocations should omit it.

Run commands under the same account and Django settings as the web application. Do not manually modify runtime assets while an operation is underway. Neither command is a general-purpose restart command for an already activated stream.

## Runtime storage

All generated assets are stored under `BACKGROUND_STREAM_ROOT`, independently of the installed Python package.

```text
BACKGROUND_STREAM_ROOT/
├── current/
│   ├── audio/
│   ├── playlist.m3u
│   └── ezstream.xml
├── temp/
│   ├── uploads/
│   ├── extraction/
│   ├── audio/
│   ├── playlist.m3u
│   └── ezstream.xml
├── rollback/
├── processing.lock
├── processing.json
├── processing.log
├── activation.log
```

Not every directory or file exists at every stage.

Runtime directories are initialized automatically as operations
require them. Initialization preserves existing files and directories
and rejects invalid runtime paths and unresolved rollback directories.

If an active stream is recorded, missing permanent stream directories
are treated as an error rather than silently recreated. Investigate
missing active assets before attempting another operation.

| Directory | Purpose |
| --- | --- |
| `current/` | Active audio collection and streaming configuration. |
| `temp/uploads/` | Uploaded archives awaiting preparation. |
| `temp/extraction/` | Temporary workspace for individual source files. |
| `temp/audio/` | Converted audio for the pending replacement. |
| `temp/` | Pending playlist and configuration. |
| `rollback/` | Previous active assets preserved during switching or unresolved recovery. |

| Runtime file | Purpose |
| --- | --- |
| `processing.lock` | Exclusive filesystem lock for protected operations. |
| `processing.json` | Preparation state, counters, timestamps and errors. |
| `processing.log` | Preparation subprocess output. |
| `activation.log` | Activation subprocess output. |
| `playlist.m3u` | List of absolute paths to converted audio. |
| `ezstream.xml` | Generated Icecast connection and shuffled, looping playlist configuration. |

The playlist and configuration are regenerated during activation because temporary audio paths change when promoted. Keep configuration files private: Ezstream XML contains the source password. Exclude the entire runtime directory from version control and public file serving.

## Architecture

The application separates persistent stream information, audio preparation, asset management, activation, asynchronous task execution and broadcast control.

### Persistent model

`BackgroundStream` is a singleton with primary key `1`.

| Field | Purpose |
| --- | --- |
| `archive` | Uploaded ZIP awaiting preparation. |
| `uploaded_at` | Upload timestamp of the active stream. |
| `track_names` | Active stream track listing. |
| `activated_at` | Most recent successful activation timestamp. |
| `pending_uploaded_at` | Upload timestamp of the pending replacement. |
| `pending_track_names` | Prepared replacement track listing. |

The database records the configured stream, not continuous live broadcast health. A populated active track listing does not guarantee that Ezstream is currently running.

### Module responsibilities

| Module | Responsibility |
| --- | --- |
| `apps.py` | Django application registration. |
| `models.py` | Singleton model and stream metadata. |
| `storage.py` | Host-configured filesystem storage factory for ZIP uploads. |
| `admin.py` | Admin forms, permissions, workflow endpoints and notifications. |
| `services.py` | Archive preparation, management-command subprocess launch, lock handoff, activation and rollback orchestration. |
| `stream_audio.py` | ZIP audio extraction, filenames, FFmpeg conversion and FFprobe validation. |
| `stream_assets.py` | Playlist and XML generation and prepared asset validation. |
| `stream_storage.py` | Runtime directory initialization, path validation and temporary asset cleanup. |
| `broadcast.py` | Systemd service control and HTTP playback verification. |
| `locks.py` | Linux filesystem locking. |
| `status.py` | Atomic JSON progress records and interrupted preparation detection. |
| `tests.py` | Automated regression tests. |

The admin frontend uses HTML templates and reusable partials, `admin.css`, and five JavaScript modules: `admin.js`, `api.js`, `dialogs.js`, `operations.js` and `view.js`. The interface polls for progress and exposes actions appropriate to the current workflow state. Server-side permissions and locking enforce the restrictions independently of the browser.

### Preparation and activation

```mermaid
flowchart TD
    A[Upload ZIP] --> B[Prepare under processing lock]
    B --> C[Extract, convert and validate each track]
    C --> D[Generate pending playlist and configuration]
    D --> E[Record pending metadata and clean archive]
    E --> F{Administrator decision}
    F -->|Discard| G[Remove pending assets]
    F -->|Activate| H[Validate and stop previous managed broadcast]
    H --> I[Preserve previous assets and promote replacement]
    I --> J[Regenerate paths and start Ezstream]
    J --> K{Playback verified?}
    K -->|Yes| L[Commit active metadata and remove old assets]
    K -->|No| M[Attempt rollback and restore previous broadcast]
```

Preparation and activation share an exclusive operation lock. Ezstream itself does not retain the lock, so playback can continue while a new archive is prepared. Filesystem renames avoid an additional full copy of the replacement audio collection.

Broadcast control validates the Linux boot ID, process start time, executable, configuration path and process group before treating a recorded PID as the managed Ezstream process. PID file descriptors help target termination safely. Activation checks that the expected Icecast mount responds with MP3 content and delivers audio bytes; this is a practical startup check, not comprehensive audio decoding or definitive source authentication.

## Local development and testing

Broadcast control delegates Ezstream startup, shutdown and process tracking
to systemd. The systemd service handles automatic restart according to its
configured restart policy and records broadcast output in the system journal.

Activation checks that the expected Icecast mount responds with MP3 content
and delivers audio bytes. This is a practical startup check, not comprehensive
audio decoding or definitive source authentication.

Clone the repository:

```bash
git clone https://github.com/seanpierce/django-background-streams.git
```

Activate the virtual environment belonging to your host Django
project and install the package in editable mode:

```bash
python -m pip install -e /path/to/django-background-streams
```

Register and configure the application using the Django
configuration instructions above.

Run the following commands from the host project's directory
containing `manage.py`:

```bash
python manage.py check
python manage.py migrate
python manage.py test background_streams
python manage.py makemigrations background_streams --check --dry-run
```

The v0.1.2 regression suite contains 45 tests covering filesystem
locking, processing status, audio conversion, asset management,
runtime initialization, preparation, activation, rollback,
subprocess launching, broadcast management and admin behavior.

Tests use temporary runtime directories and Django's test database.
Tests requiring FFmpeg and FFprobe are skipped when those tools
are unavailable. External broadcast operations are mocked where
appropriate.

Functional testing against a dedicated Icecast mountpoint is
recommended before deploying changes to production.

Verify that the host project is importing the editable checkout:

```bash
python -c 'import background_streams; print(background_streams.__file__)'
```

Restart the Django development server after modifying package code
when necessary.

## Production considerations

- Install a pinned package release for reproducible deployments.
- Run Django and background stream operations under the same
  dedicated, unprivileged service account.
- Keep runtime storage outside publicly served directories.
- Exclude runtime files from version control.
- Protect the Icecast source password and generated Ezstream XML.
- Reserve a dedicated Icecast mountpoint.
- Allow sufficient disk space for active and prepared audio,
  uploaded archives and temporary conversion files.
- Configure web server and application upload limits appropriately.
- Back up the application database and permanent streaming assets.
- Monitor available disk space, broadcast availability and runtime logs.
- Restrict administrative access to trusted staff.

Background preparation and activation run as separate subprocesses.
The package does not require Celery, Redis or an external task queue.

The deployment environment must allow subprocesses to continue
running independently of the initiating HTTP request. Review the
process lifecycle and shutdown behavior of your web service manager.

The package does not provide automatic broadcast recovery after a
server reboot or continuous stream health monitoring. Configure
external monitoring and an appropriate recovery procedure if required.

Activation includes best-effort rollback, but database and filesystem
changes are not a single atomic transaction. Unexpected termination
during activation may require manual recovery.

## Troubleshooting

Start by checking the Django admin error message and the private runtime logs:

```bash
# Adjust this path to match BACKGROUND_STREAM_ROOT.
ROOT=runtime/background_streams

tail -n 100 "$ROOT/processing.log"
tail -n 100 "$ROOT/activation.log"
journalctl -u ezstream.service -n 100 --no-pager
```

Some log files may not exist until their corresponding operation has run. Review logs locally and redact secrets and sensitive paths before sharing them.

| Symptom | Checks |
| --- | --- |
| Application not found | Confirm installation in the active virtual environment and the `INSTALLED_APPS` entry. |
| Missing tables | Run `python manage.py migrate` using the correct settings and database. |
| Admin controls missing or unstyled | Check static-file collection, template discovery, browser console and JavaScript module requests. |
| ZIP upload rejected | Check ZIP validity, staff permissions, upload limits, available disk and whether a prepared replacement already exists. |
| Conversion fails | Check FFmpeg, FFprobe, `libmp3lame`, source format support, free space and `processing.log`. |
| Preparation appears stuck | Check whether the worker still holds the operation lock and whether the subprocess is running. A lock file's existence alone does not indicate a held lock. |
| Activation fails | Check source credentials, Icecast availability, mount conflicts, `/usr/bin/ezstream`, runtime permissions and activation/broadcast logs. |
| Active tracks shown but no audio | Check actual Ezstream process health and the Icecast mount; database metadata is not a live health check. |
| Operations blocked by rollback state | Preserve the database and runtime files, investigate the interrupted activation, and recover the intended assets before attempting another operation. |

If developing under a debugger that automatically attaches to child processes, disable automatic subprocess debugging or run Django outside the debugger when diagnosing preparation lock delays.

## License

This project is licensed under the MIT License.

See the [LICENSE](LICENSE) file for details.

Copyright (c) 2026 Sean Pierce.
