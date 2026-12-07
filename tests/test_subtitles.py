import sqlite3

from app import jobs, repo, youtube
from app.db import init_db
from app.feeds import feed_url
from app.youtube import VideoMeta
from tests.fakeyt import FakeYT, channel_info, feed_xml
from tests.helpers import H, make_channel, make_video
from tests.test_youtube import FakeYDL, ydl  # noqa: F401  (fixture)


# ---------- Task 1: discovery ----------

def test_pick_subtitle_langs_basic():
    assert youtube.pick_subtitle_langs({"ja": [{}], "lt": [{}], "en": [{}]}) == [("ja", "日本語"), ("lt", "Lietuvių")]


def test_pick_subtitle_langs_chinese_variants():
    got = youtube.pick_subtitle_langs({"zh-TW": [{}], "zh-Hant": [{}], "zh-CN": [{}]})
    assert got == [("zh-CN", "中文 (简体)"), ("zh-Hant", "中文 (繁體)")]


def test_pick_subtitle_langs_bare_zh_and_order():
    got = youtube.pick_subtitle_langs({"lt": [{}], "zh": [{}], "zh-Hans": [{}], "ja": [{}]})
    assert got == [("ja", "日本語"), ("zh-Hans", "中文 (简体)"), ("zh", "中文"), ("lt", "Lietuvių")]


def test_pick_subtitle_langs_ignores_automatic_and_others():
    assert youtube.pick_subtitle_langs(None) == []
    assert youtube.pick_subtitle_langs({}) == []
    assert youtube.pick_subtitle_langs({"en": [{}], "ja-orig": [{}]}) == []


def test_fetch_meta_returns_subtitle_langs(ydl):  # noqa: F811
    ydl.info = {"duration": 60, "subtitles": {"ja": [{}]}, "automatic_captions": {"lt": [{}]}}
    assert youtube.fetch_meta("abc", None).subtitle_langs == ["ja"]


def test_poll_stores_subs_wanted(conn, settings, now):
    yt = FakeYT()
    cid = repo.add_channel(conn, channel_info("UCaaa"), None, now)
    yt.feeds[feed_url("UCaaa", True)] = feed_xml([("withsubs", now - H, None), ("nosubs", now - H, None)])
    yt.meta["withsubs"] = VideoMeta(600, "not_live", ["ja", "lt"])
    jobs.poll_channel(conn, settings, repo.get_channel(conn, cid), yt, now)
    assert repo.get_video_by_yid(conn, "withsubs")["subs_wanted"] == "ja,lt"
    assert repo.get_video_by_yid(conn, "nosubs")["subs_wanted"] is None


def test_init_db_migrates_subtitle_columns():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY, youtube_video_id TEXT NOT NULL UNIQUE, channel_id INTEGER NOT NULL,
            title TEXT NOT NULL, published_at INTEGER NOT NULL, duration_s INTEGER, thumbnail_url TEXT,
            thumbnail_path TEXT, file_path TEXT, status TEXT NOT NULL DEFAULT 'pending', error TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at INTEGER NOT NULL DEFAULT 0,
            watched_at INTEGER, position_s REAL NOT NULL DEFAULT 0);
        INSERT INTO videos (youtube_video_id, channel_id, title, published_at) VALUES ('v', 1, 't', 1);
        """
    )
    init_db(c)
    cols = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
    assert {"subs_wanted", "subs_attempts", "subs_next_at"} <= cols
    tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "subtitles" in tables
    assert c.execute("SELECT subs_attempts FROM videos").fetchone()[0] == 0


def test_waiting_video_gets_subs_when_it_airs(conn, settings, now):
    yt = FakeYT()
    cid = repo.add_channel(conn, channel_info("UCaaa"), None, now)
    yt.feeds[feed_url("UCaaa", True)] = feed_xml([("prem", now - H, None)])
    yt.meta["prem"] = VideoMeta(None, "is_upcoming")
    jobs.poll_channel(conn, settings, repo.get_channel(conn, cid), yt, now)
    yt.meta["prem"] = VideoMeta(900, "not_live", ["ja"])
    jobs.poll_channel(conn, settings, repo.get_channel(conn, cid), yt, now)
    assert repo.get_video_by_yid(conn, "prem")["subs_wanted"] == "ja"
