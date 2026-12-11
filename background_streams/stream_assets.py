"""Generate and validate playlists and private Ezstream configuration files."""

import os
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings

from .stream_storage import preparation_directory, audio_directory


def _stream_directory(stream_dir):
    return preparation_directory() if stream_dir is None else Path(stream_dir)


def _audio_files(stream_dir):
    """Return sorted, nonempty MP3 files, rejecting symlinks."""
    files = sorted(audio_directory(stream_dir).glob("*.mp3"))
    if not files:
        raise ValueError("No converted audio files found.")
    for path in files:
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Invalid prepared audio file: {path.name}")
        if "\n" in str(path) or "\r" in str(path):
            raise ValueError("Audio paths cannot contain line breaks.")
    return files


def _atomic_write(path, writer):
    """Publish a complete private file using a same-directory rename."""
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as handle:
            temporary = Path(handle.name)
            writer(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def generate_playlist(stream_dir=None):
    """Write a sorted M3U containing absolute audio paths."""
    directory = _stream_directory(stream_dir)
    files = _audio_files(directory)
    path = directory / "playlist.m3u"
    content = "".join(f"{file.resolve()}\n" for file in files).encode("utf-8")
    _atomic_write(path, lambda handle: handle.write(content))
    print(f"Generated playlist with {len(files)} tracks.", flush=True)
    return path


def _config_tree(playlist_path):
    """Build the existing looping, shuffled Ezstream configuration."""
    root = ET.Element("ezstream")
    sections = (
        ("servers", "server", {
            "hostname": settings.EZSTREAM_HOST, "user": "source",
            "port": settings.EZSTREAM_PORT, "password": settings.EZSTREAM_PASSWORD,
        }),
        ("streams", "stream", {
            "mountpoint": settings.BACKGROUND_MOUNTPOINT, "format": "MP3",
        }),
        ("intakes", "intake", {
            "type": "playlist", "filename": playlist_path.resolve(),
            "shuffle": "1", "stream_once": "0",
        }),
    )
    for section, element, values in sections:
        node = ET.SubElement(ET.SubElement(root, section), element)
        for key, value in values.items():
            ET.SubElement(node, key).text = str(value)
    tree = ET.ElementTree(root)
    ET.indent(tree, space="    ")
    return tree


def generate_ezstream_config(stream_dir=None):
    """Write the private configuration without exposing Icecast credentials."""
    directory = _stream_directory(stream_dir)
    playlist = directory / "playlist.m3u"
    if directory.is_symlink() or playlist.is_symlink() or not playlist.is_file():
        raise FileNotFoundError("Playlist does not exist or is invalid.")
    path = directory / "ezstream.xml"
    tree = _config_tree(playlist)
    _atomic_write(path, lambda handle: tree.write(handle, encoding="utf-8", xml_declaration=True))
    print(f"Generated Ezstream configuration: {path}", flush=True)
    return path


def validate_prepared_stream(background_stream):
    """Check prepared files and recorded metadata under the processing lock."""
    if background_stream.archive:
        raise ValueError("An uploaded archive is still awaiting processing.")
    if not background_stream.pending_track_names.strip():
        raise ValueError("No prepared replacement stream exists.")
    directory = preparation_directory()
    playlist = directory / "playlist.m3u"
    config = directory / "ezstream.xml"
    for path in (playlist, config):
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"Invalid prepared asset: {path.name}")
    files = _audio_files(directory)
    if [file.name for file in files] != background_stream.pending_track_names.splitlines():
        raise ValueError("Prepared audio does not match the database track listing.")
    if [str(file.resolve()) for file in files] != playlist.read_text(encoding="utf-8").splitlines():
        raise ValueError("Prepared playlist does not match the audio files.")
    try:
        root = ET.parse(config).getroot()
    except ET.ParseError as exception:
        raise ValueError("Prepared Ezstream configuration is invalid XML.") from exception
    if root.tag != "ezstream" or root.findtext("intakes/intake/filename") != str(playlist.resolve()):
        raise ValueError("Prepared Ezstream configuration references an invalid playlist.")
    return files
