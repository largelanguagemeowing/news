from __future__ import annotations

import json
import logging
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Protocol, Sequence
from urllib.parse import parse_qs, urlparse


logger = logging.getLogger("news.pipeline")

_ATOM_NS = "http://www.w3.org/2005/Atom"
_DATE_LOOKUP_WORKERS = 4

ET.register_namespace("", _ATOM_NS)


class CommandRunner(Protocol):
    """Run a command and return its stdout; raise RuntimeError on failure."""

    def __call__(
        self, args: Sequence[str], *, timeout_seconds: int
    ) -> str: ...


@dataclass(frozen=True)
class _PlaylistEntry:
    video_id: str
    title: str


@dataclass(frozen=True)
class _Playlist:
    playlist_id: str
    title: str
    entries: tuple[_PlaylistEntry, ...]


def _playlist_id_from_url(url: str) -> str | None:
    try:
        parsed = urlparse((url or "").strip())
    except Exception:
        return None
    hostname = (parsed.hostname or "").lower()
    if not (
        hostname == "youtube.com" or hostname.endswith(".youtube.com")
    ):
        return None
    path = parsed.path.rstrip("/")
    params = parse_qs(parsed.query)
    key = None
    if path == "/playlist":
        key = "list"
    elif path == "/feeds/videos.xml":
        key = "playlist_id"
    elif path == "/watch":
        key = "list"
    if key is None:
        return None
    values = params.get(key)
    if not values:
        return None
    value = values[0].strip()
    return value or None


def is_playlist_url(url: str) -> bool:
    return _playlist_id_from_url(url) is not None


def _default_run(args: Sequence[str], *, timeout_seconds: int) -> str:
    try:
        completed = subprocess.run(
            list(args),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"yt-dlp failed to start: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip()[:500]
        raise RuntimeError(
            f"yt-dlp exited with status {completed.returncode}: {detail}"
        )
    return completed.stdout or ""


def _parse_playlist(raw: str, fallback_playlist_id: str) -> _Playlist:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("yt-dlp returned invalid playlist JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError("yt-dlp returned a non-object playlist payload")
    entries_raw = data.get("entries")
    if not isinstance(entries_raw, list):
        raise RuntimeError("yt-dlp playlist payload is missing entries")

    playlist_id = data.get("id")
    if not isinstance(playlist_id, str) or not playlist_id.strip():
        playlist_id = fallback_playlist_id
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        title = "YouTube playlist"

    entries: list[_PlaylistEntry] = []
    seen: set[str] = set()
    for item in entries_raw:
        if not isinstance(item, dict):
            raise RuntimeError("yt-dlp playlist contains a malformed entry")
        video_id = item.get("id")
        if not isinstance(video_id, str) or not video_id.strip():
            raise RuntimeError("yt-dlp playlist entry is missing an id")
        video_id = video_id.strip()
        if video_id in seen:
            continue
        seen.add(video_id)
        item_title = item.get("title")
        if not isinstance(item_title, str) or not item_title.strip():
            item_title = video_id
        entries.append(_PlaylistEntry(video_id=video_id, title=item_title.strip()))

    return _Playlist(
        playlist_id=playlist_id.strip(),
        title=title.strip(),
        entries=tuple(entries),
    )


def _parse_upload_date(value: str) -> str | None:
    value = value.strip()
    if len(value) != 8 or not value.isdigit():
        return None
    try:
        parsed = datetime.strptime(value, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return parsed.isoformat()


def _parse_date_output(video_id: str, output: str) -> str | None:
    for line in output.splitlines():
        if "|" not in line:
            continue
        printed_id, upload_date = line.split("|", 1)
        if printed_id.strip() != video_id:
            continue
        return _parse_upload_date(upload_date)
    return None


def _lookup_published(
    video_id: str, runner: CommandRunner, timeout_seconds: int
) -> str | None:
    args = [
        "yt-dlp",
        "--skip-download",
        "--no-warnings",
        "--print",
        "%(id)s|%(upload_date)s",
        f"https://www.youtube.com/watch?v={video_id}",
    ]
    try:
        output = runner(args, timeout_seconds=timeout_seconds)
    except Exception as exc:
        logger.warning(
            "YouTube upload date lookup failed video_id=%s error=%s",
            video_id,
            exc,
        )
        return None
    return _parse_date_output(video_id, output)


def _render_feed(
    *,
    url: str,
    playlist: _Playlist,
    published_by_id: Mapping[str, str],
) -> bytes:
    feed = ET.Element(f"{{{_ATOM_NS}}}feed")
    ET.SubElement(feed, f"{{{_ATOM_NS}}}id").text = (
        f"yt:playlist:{playlist.playlist_id}"
    )
    ET.SubElement(feed, f"{{{_ATOM_NS}}}title").text = playlist.title

    published_values = [
        published_by_id[entry.video_id]
        for entry in playlist.entries
        if entry.video_id in published_by_id
    ]
    feed_updated = (
        max(published_values)
        if published_values
        else datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    )
    ET.SubElement(feed, f"{{{_ATOM_NS}}}updated").text = feed_updated
    ET.SubElement(
        feed,
        f"{{{_ATOM_NS}}}link",
        {"rel": "self", "href": url},
    )
    ET.SubElement(
        feed,
        f"{{{_ATOM_NS}}}link",
        {"rel": "alternate", "href": url},
    )

    for entry in playlist.entries:
        entry_el = ET.SubElement(feed, f"{{{_ATOM_NS}}}entry")
        ET.SubElement(entry_el, f"{{{_ATOM_NS}}}id").text = (
            f"yt:video:{entry.video_id}"
        )
        ET.SubElement(entry_el, f"{{{_ATOM_NS}}}title").text = entry.title
        ET.SubElement(
            entry_el,
            f"{{{_ATOM_NS}}}link",
            {
                "rel": "alternate",
                "href": f"https://www.youtube.com/watch?v={entry.video_id}",
            },
        )
        published = published_by_id.get(entry.video_id)
        if published:
            ET.SubElement(entry_el, f"{{{_ATOM_NS}}}published").text = published
            ET.SubElement(entry_el, f"{{{_ATOM_NS}}}updated").text = published

    ET.indent(feed, space="  ")
    return ET.tostring(feed, encoding="utf-8", xml_declaration=True)


def fetch_playlist_feed(
    url: str,
    *,
    known_published: Mapping[str, str] | None = None,
    timeout_seconds: int = 20,
    run: CommandRunner | None = None,
) -> bytes:
    playlist_id = _playlist_id_from_url(url)
    if playlist_id is None:
        raise ValueError(f"Not a YouTube playlist URL: {url}")
    runner = run or _default_run
    playlist_url = f"https://www.youtube.com/playlist?list={playlist_id}"

    enumeration_args = [
        "yt-dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        playlist_url,
    ]
    try:
        raw_playlist = runner(enumeration_args, timeout_seconds=timeout_seconds)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Failed to enumerate YouTube playlist: {exc}") from exc

    playlist = _parse_playlist(raw_playlist, playlist_id)

    published_by_id: dict[str, str] = {}
    for video_id, published in (known_published or {}).items():
        if isinstance(published, str) and published.strip():
            published_by_id[video_id] = published

    missing_ids = [
        entry.video_id
        for entry in playlist.entries
        if entry.video_id not in published_by_id
    ]
    if missing_ids:
        with ThreadPoolExecutor(max_workers=_DATE_LOOKUP_WORKERS) as executor:
            futures = {
                video_id: executor.submit(
                    _lookup_published, video_id, runner, timeout_seconds
                )
                for video_id in missing_ids
            }
            for video_id, future in futures.items():
                published = future.result()
                if published:
                    published_by_id[video_id] = published

    return _render_feed(
        url=url,
        playlist=playlist,
        published_by_id=published_by_id,
    )
