from __future__ import annotations

import json
import threading
import xml.etree.ElementTree as ET

import feedparser
import pytest

from app.jobs import youtube_playlist


PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLCHWqXZ-4dH0"
ATOM_NS = "{http://www.w3.org/2005/Atom}"


class FakeRunner:
    def __init__(self, payload, *, dates=None, fail_ids=()):
        self.payload = payload
        self.dates = dates or {}
        self.fail_ids = set(fail_ids)
        self.calls: list[tuple[list[str], int]] = []
        self._lock = threading.Lock()

    def __call__(self, args, *, timeout_seconds):
        args = list(args)
        with self._lock:
            self.calls.append((args, timeout_seconds))
        if "--flat-playlist" in args:
            return self.payload if isinstance(self.payload, str) else json.dumps(self.payload)
        video_id = args[-1].split("v=", 1)[1]
        if video_id in self.fail_ids:
            raise RuntimeError("date lookup failed")
        return f"{video_id}|{self.dates.get(video_id, 'NA')}"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=PLCHWqXZ-4dH0",
        "https://youtube.com/playlist?list=PLCHWqXZ-4dH0&si=abc",
        "https://www.youtube.com/feeds/videos.xml?playlist_id=PLCHWqXZ-4dH0",
        "https://www.youtube.com/watch?v=dYh7TQkuYFE&list=PLCHWqXZ-4dH0",
    ],
)
def test_is_playlist_url_recognizes_playlists(url: str) -> None:
    assert youtube_playlist.is_playlist_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/feeds/videos.xml?channel_id=UCLKPca3kwwd-B59HNr-_lvA",
        "https://www.youtube.com/watch?v=dYh7TQkuYFE",
        "https://www.youtube.com/@MattPocock",
        "https://www.youtube.com/playlist",
        "https://example.com/playlist?list=PLCHWqXZ-4dH0",
        "",
    ],
)
def test_is_playlist_url_rejects_non_playlists(url: str) -> None:
    assert youtube_playlist.is_playlist_url(url) is False


def test_fetch_playlist_feed_renders_every_entry_and_dates() -> None:
    payload = {
        "id": "PLCHWqXZ-4dH0",
        "title": "Great AI Coding Talks",
        "entries": [
            {
                "id": f"vid{i:02d}",
                "title": (
                    'Talk & <Review> "AI"'
                    if i == 21
                    else f"Video {i}"
                ),
            }
            for i in range(1, 22)
        ]
        + [{"id": "vid01", "title": "Duplicate"}],
    }
    runner = FakeRunner(
        payload,
        dates={f"vid{i:02d}": f"202501{i:02d}" for i in range(1, 22)},
    )

    feed_bytes = youtube_playlist.fetch_playlist_feed(
        PLAYLIST_URL,
        timeout_seconds=7,
        run=runner,
    )

    root = ET.fromstring(feed_bytes)
    assert root.find(f"{ATOM_NS}title").text == "Great AI Coding Talks"
    self_links = [
        link.attrib["href"]
        for link in root.findall(f"{ATOM_NS}link")
        if link.attrib.get("rel") == "self"
    ]
    assert self_links == [PLAYLIST_URL]

    feed = feedparser.parse(feed_bytes)
    assert len(feed.entries) == 21
    first = feed.entries[0]
    assert first.id == "yt:video:vid01"
    assert first.title == "Video 1"
    assert first.link == "https://www.youtube.com/watch?v=vid01"
    assert first.published == "2025-01-01T00:00:00+00:00"
    last = feed.entries[-1]
    assert last.id == "yt:video:vid21"
    assert last.title == 'Talk & <Review> "AI"'
    assert last.published == "2025-01-21T00:00:00+00:00"
    assert all(timeout == 7 for _args, timeout in runner.calls)


def test_fetch_playlist_feed_skips_known_dates_and_normalizes_legacy_url() -> None:
    payload = {
        "id": "PL123",
        "title": "Playlist",
        "entries": [
            {"id": "vid1", "title": "One"},
            {"id": "vid2", "title": "Two"},
            {"id": "vid3", "title": "Three"},
        ],
    }
    runner = FakeRunner(payload, dates={"vid2": "20220607"})
    legacy_url = "https://www.youtube.com/feeds/videos.xml?playlist_id=PL123"

    feed_bytes = youtube_playlist.fetch_playlist_feed(
        legacy_url,
        known_published={
            "vid1": "2024-03-01T12:34:56+00:00",
            "vid3": "2023-05-06T00:00:00+00:00",
        },
        run=runner,
    )

    enumeration_call = next(args for args, _timeout in runner.calls if "--flat-playlist" in args)
    assert enumeration_call[-1] == PLAYLIST_URL.replace("PLCHWqXZ-4dH0", "PL123")
    lookup_calls = [args for args, _timeout in runner.calls if "--skip-download" in args]
    assert len(lookup_calls) == 1
    assert lookup_calls[0][-1] == "https://www.youtube.com/watch?v=vid2"

    feed = feedparser.parse(feed_bytes)
    assert [entry.published for entry in feed.entries] == [
        "2024-03-01T12:34:56+00:00",
        "2022-06-07T00:00:00+00:00",
        "2023-05-06T00:00:00+00:00",
    ]


def test_fetch_playlist_feed_keeps_entries_when_one_date_lookup_fails() -> None:
    payload = {
        "id": "PL123",
        "title": "Playlist",
        "entries": [
            {"id": "vid1", "title": "One"},
            {"id": "vid2", "title": "Two"},
            {"id": "vid3", "title": "Three"},
        ],
    }
    runner = FakeRunner(
        payload,
        dates={"vid1": "20240101", "vid3": "20240103"},
        fail_ids={"vid2"},
    )

    feed = feedparser.parse(
        youtube_playlist.fetch_playlist_feed(PLAYLIST_URL, run=runner)
    )

    assert len(feed.entries) == 3
    assert feed.entries[0].published == "2024-01-01T00:00:00+00:00"
    assert feed.entries[1].get("published") is None
    assert feed.entries[2].published == "2024-01-03T00:00:00+00:00"


def test_fetch_playlist_feed_raises_on_enumeration_failure() -> None:
    def failing_runner(_args, *, timeout_seconds):
        raise RuntimeError("yt-dlp failed")

    with pytest.raises(RuntimeError):
        youtube_playlist.fetch_playlist_feed(PLAYLIST_URL, run=failing_runner)


@pytest.mark.parametrize(
    "raw_payload",
    [
        "not-json",
        "[]",
        '{"entries": "nope"}',
    ],
)
def test_fetch_playlist_feed_raises_on_malformed_json(raw_payload: str) -> None:
    runner = FakeRunner(raw_payload)
    with pytest.raises(RuntimeError):
        youtube_playlist.fetch_playlist_feed(PLAYLIST_URL, run=runner)
