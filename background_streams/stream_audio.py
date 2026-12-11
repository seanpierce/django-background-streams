"""Extract and normalize one audio track at a time using FFmpeg."""

import json
import logging
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .status import update_processing_status
from .stream_storage import audio_directory, cleanup_extraction_workspace, preparation_directory

logger = logging.getLogger(__name__)
AUDIO_EXTENSIONS = frozenset({
    ".mp3", ".wav", ".aif", ".aiff", ".flac", ".m4a",
    ".aac", ".ogg", ".opus", ".wma",
})
SAMPLE_RATE = 44100
BITRATE = "128k"
CHANNELS = 2
DISK_RESERVE = 100 * 1024**2


def _audio_members(archive):
    """Select supported, non-hidden ZIP members in deterministic order."""
    return sorted(
        (member for member in archive.infolist()
         if not member.is_dir()
         and PurePosixPath(member.filename).suffix.lower() in AUDIO_EXTENSIONS
         and not any(part.startswith(".") or part == "__MACOSX"
                     for part in PurePosixPath(member.filename).parts)),
        key=lambda member: member.filename.casefold(),
    )


def convert_audio_files(background_stream):
    """Convert a ZIP into validated MP3s; caller must hold the processing lock."""
    if not background_stream.archive:
        raise ValueError("No ZIP archive has been uploaded.")

    directory = preparation_directory()
    audio = audio_directory(directory)
    audio.mkdir(parents=True, exist_ok=True)
    if any(path.name != ".gitkeep" for path in audio.iterdir()):
        raise RuntimeError("The temporary audio directory is not empty.")

    cleanup_extraction_workspace()
    workspace = directory / "extraction"
    converted = []
    try:
        with ZipFile(background_stream.archive.path) as archive:
            members = _audio_members(archive)
            if not members:
                raise ValueError("No supported audio files found.")
            total = len(members)
            update_processing_status(total_tracks=total, processed_tracks=0)
            print(f"Found {total} audio files.", flush=True)
            workspace.mkdir(mode=0o700)
            for index, member in enumerate(members, start=1):
                name = PurePosixPath(member.filename).name
                update_processing_status(current_track=name)
                print(f"[{index}/{total}] {name}", flush=True)
                if shutil.disk_usage(directory).free < member.file_size + DISK_RESERVE:
                    raise RuntimeError("Insufficient disk space for conversion.")
                # Never extract a ZIP member using its supplied directory path.
                with TemporaryDirectory(dir=workspace) as work:
                    source = Path(work) / f"source{Path(name).suffix.lower()}"
                    with archive.open(member) as src, source.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    output = generate_audio_filename(audio, get_audio_metadata(source), name)
                    update_processing_status(current_track=output.name)
                    convert_to_mp3(source, output)
                    validate_mp3(output)
                converted.append(output)
                update_processing_status(processed_tracks=len(converted))
                print(f"  Converted: {output.name}", flush=True)
    except BaseException:
        try:
            for path in audio.glob("*.mp3"):
                path.unlink()
        except OSError:
            logger.exception("Unable to clean incomplete audio outputs.")
        raise
    finally:
        try:
            cleanup_extraction_workspace()
        except OSError:
            logger.exception("Unable to clean extraction workspace.")
    return converted


def convert_to_mp3(source, output):
    """Encode the first audio stream as stereo MP3, omitting artwork."""
    command = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-n",
        "-i", str(source),
        "-map", "0:a:0",
        "-map_metadata", "0",
        "-vn",
        "-c:a", "libmp3lame",
        "-ar", str(SAMPLE_RATE),
        "-ac", str(CHANNELS),
        "-b:a", BITRATE,
        str(output),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"FFmpeg conversion failed:\n{result.stderr}"
        )


def validate_mp3(path):
    """Verify the output audio format and absence of additional streams."""
    command = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,sample_rate,channels,bit_rate",
        "-of",
        "json",
        str(path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
    )

    streams = json.loads(result.stdout).get("streams", [])

    if len(streams) != 1 or streams[0].get("codec_type") != "audio":
        raise ValueError(
            f"Expected exactly one audio stream and no embedded "
            f"artwork: {path.name}"
        )

    audio = streams[0]

    expected = {
        "codec_name": "mp3",
        "sample_rate": str(SAMPLE_RATE),
        "channels": CHANNELS,
        "bit_rate": "128000",
    }

    for key, value in expected.items():
        if audio.get(key) != value:
            raise ValueError(
                f"Invalid {key} in {path.name}: "
                f"expected {value}, got {audio.get(key)}"
            )


def get_audio_metadata(path):
    """
    Retrieve artist and title metadata using ffprobe.
    """
    command = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format_tags=artist,title",
        "-of", "json",
        str(path),
    ]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True,
    )

    metadata = json.loads(result.stdout)
    tags = metadata.get("format", {}).get("tags", {})

    return {
        key.lower(): value.strip()
        for key, value in tags.items()
        if isinstance(value, str)
    }


def sanitize_filename(value):
    """
    Remove unsafe filename characters while preserving
    readable text and Unicode characters.
    """
    value = unicodedata.normalize("NFC", value)

    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", value)
    value = re.sub(r"\s+", " ", value)

    return value.strip(" .")


def generate_audio_filename(audio_dir, metadata, original_name):
    """
    Generate a metadata-based filename without overwriting
    an existing audio file.
    """
    artist = sanitize_filename(metadata.get("artist", ""))
    title = sanitize_filename(metadata.get("title", ""))

    original_title = sanitize_filename(
        Path(original_name).stem
    ) or "Untitled"

    if artist:
        filename = f"{artist} - {title or original_title}"
    elif title:
        filename = f"Unknown Artist - {title}"
    else:
        filename = original_title

    # Leave room for the extension and duplicate suffix.
    filename = filename.encode("utf-8")[:200].decode(
        "utf-8", errors="ignore"
    )

    existing_names = {
        path.name.casefold()
        for path in audio_dir.iterdir()
    }

    output = audio_dir / f"{filename}.mp3"
    counter = 2

    while output.name.casefold() in existing_names:
        output = audio_dir / f"{filename} ({counter}).mp3"
        counter += 1

    return output
