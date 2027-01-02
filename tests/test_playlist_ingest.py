from __future__ import annotations

import sqlite3

from app.config import SourceConfig
from app.db import init_db
from app.jobs import pipeline, stages_ingest


PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLCHWqXZ-4dH0"


class DummyIssueClient:
    def create_issue(self, *_args, **_kwargs):
        return None

    def add_comment(self, *_args, **_kwargs):
        return None

    def close_issue(self, *_args, **_kwargs):
        return None


def _playlist_atom(count: int) -> bytes:
    entries = "\n".join(
        f"""  <entry>
    <id>yt:video:vid{i:02d}</id>
    <title>Video {i}</title>
    <link rel="alternate" href="https://www.youtube.com/watch?v=vid{i:02d}" />
    <published>2025-01-{i:02d}T00:00:00+00:00</published>
  </entry>"""
        for i in range(1, count + 1)
    )
    return f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <id>yt:playlist:PLCHWqXZ-4dH0</id>
  <title>Great AI Coding Talks</title>
  <updated>2025-01-{count:02d}T00:00:00+00:00</updated>
  <link rel="self" href="{PLAYLIST_URL}" />
{entries}
</feed>
""".encode("utf-8")


def test_ingest_stage_ingests_full_playlist_source(tmp_path, monkeypatch) -> None:
    conn = sqlite3.connect(tmp_path / "playlist.db")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    source = SourceConfig(
        source_id="great-ai-coding-talks",
        name="placeholder",
        feed_url=PLAYLIST_URL,
        default_category="ai-models",
        enabled=True,
    )
    conn.execute(
        "INSERT INTO sources (source_id, name, feed_url, default_category, enabled) VALUES (?, ?, ?, ?, 1)",
        (source.source_id, source.name, source.feed_url, source.default_category),
    )
    conn.execute(
        "INSERT INTO source_health (source_id) VALUES (?)",
        (source.source_id,),
    )
    conn.commit()

    calls: list[tuple[str, dict]] = []

    def fake_fetch_playlist_feed(url, *, known_published=None, timeout_seconds=20):
        calls.append((url, dict(known_published or {})))
        return _playlist_atom(18)

    monkeypatch.setattr(
        stages_ingest.youtube_playlist,
        "fetch_playlist_feed",
        fake_fetch_playlist_feed,
    )

    def fake_enrich(_url, _source_id, _title, body):
        return body, "rss", []

    metrics = stages_ingest.ingest_stage(
        conn,
        "run-1",
        [source],
        DummyIssueClient(),
        defuddle_enabled=False,
        source_fail_threshold=3,
        source_auto_disable_cooldown_hours=24,
        source_is_in_cooldown=lambda *_args: False,
        should_auto_disable_source=lambda *_args, **_kwargs: False,
        utc_now_iso=pipeline.utc_now_iso,
        iso=pipeline.iso,
        parse_date=pipeline.parse_date,
        parse_date_inferred=pipeline.parse_date_inferred,
        canonicalize_url=pipeline.canonicalize_url,
        normalize_text=pipeline.normalize_text,
        sha1_hexdigest=pipeline.sha1_hexdigest,
        simhash64=pipeline.simhash64,
        enrich_article_content=fake_enrich,
        get_source_timeout_seconds=lambda _source_id: 5,
        slow_source_latency_ms=60000,
    )

    assert metrics["inserted_articles"] == 18
    assert metrics["failed_sources"] == 0
    assert calls == [(PLAYLIST_URL, {})]

    article_count = conn.execute(
        "SELECT count(*) FROM articles WHERE source_id = ?",
        (source.source_id,),
    ).fetchone()[0]
    assert article_count == 18
    stored_published = conn.execute(
        "SELECT published_at FROM articles WHERE canonical_url = ?",
        ("https://www.youtube.com/watch?v=vid01",),
    ).fetchone()[0]
    assert stored_published == "2025-01-01T00:00:00+00:00"
    source_name = conn.execute(
        "SELECT name FROM sources WHERE source_id = ?",
        (source.source_id,),
    ).fetchone()[0]
    assert source_name == "Great AI Coding Talks"
    check = conn.execute(
        "SELECT status FROM source_checks WHERE source_id = ?",
        (source.source_id,),
    ).fetchone()
    assert check["status"] == "success"
    health = conn.execute(
        "SELECT last_http_status, consecutive_failures FROM source_health WHERE source_id = ?",
        (source.source_id,),
    ).fetchone()
    assert health["last_http_status"] == 200
    assert health["consecutive_failures"] == 0
    conn.close()
