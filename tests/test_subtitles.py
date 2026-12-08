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


# ---------- Task 2: fetch, store, serve, clean up ----------

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect  # noqa: E402
from app.main import create_app  # noqa: E402
from app.youtube import YouTubeError  # noqa: E402


def ready_with_subs(conn, settings, cid, yid, now, keys=("ja", "lt"), published_at=None):
    v = make_video(conn, cid, yid, published_at or now - H, status="pending")
    f = settings.videos_dir / f"{yid}.mp4"
    f.write_bytes(b"x")
    repo.set_status(conn, v, "ready", file_path=str(f))
    repo.set_subs_wanted(conn, v, list(keys))
    return v


def subs_rows(conn, v):
    return [(r["lang"], r["label"]) for r in repo.subtitles_for(conn, v)]


def test_fetch_subtitles_job_success(conn, settings, now):
    yt = FakeYT()
    c = make_channel(conn, now)
    v = ready_with_subs(conn, settings, c, "s1", now)
    assert jobs.fetch_subtitles_one(conn, settings, yt, now) is True
    assert subs_rows(conn, v) == [("ja", "日本語"), ("lt", "Lietuvių")]
    for r in repo.subtitles_for(conn, v):
        assert (settings.subs_dir / f"s1.{r['lang']}.vtt").exists()
    assert repo.get_video(conn, v)["subs_wanted"] is None
    assert jobs.fetch_subtitles_one(conn, settings, yt, now) is False


def test_fetch_subtitles_only_after_ready(conn, settings, now):
    yt = FakeYT()
    c = make_channel(conn, now)
    v = make_video(conn, c, "p1", now - H, status="pending")
    repo.set_subs_wanted(conn, v, ["ja"])
    assert jobs.fetch_subtitles_one(conn, settings, yt, now) is False


def test_fetch_subtitles_backoff_then_gives_up(conn, settings, now):
    yt = FakeYT()
    c = make_channel(conn, now)
    v = ready_with_subs(conn, settings, c, "s1", now)
    yt.subs_errors["s1"] = [YouTubeError("429") for _ in range(3)]
    assert jobs.fetch_subtitles_one(conn, settings, yt, now) is True
    first = repo.get_video(conn, v)["subs_next_at"]
    assert first == now + 1800
    assert jobs.fetch_subtitles_one(conn, settings, yt, now + 60) is False
    jobs.fetch_subtitles_one(conn, settings, yt, first)
    second = repo.get_video(conn, v)["subs_next_at"]
    assert second == first + 3600
    jobs.fetch_subtitles_one(conn, settings, yt, second)
    row = repo.get_video(conn, v)
    assert row["subs_wanted"] is None and subs_rows(conn, v) == []
    assert jobs.fetch_subtitles_one(conn, settings, yt, second + 10**6) is False


def test_download_loop_prefers_videos(conn, settings, now):
    yt = FakeYT()
    c = make_channel(conn, now)
    make_video(conn, c, "pend", now - 2 * H, status="pending")
    v = ready_with_subs(conn, settings, c, "s1", now)
    assert jobs.work_once(conn, settings, yt, now) is True
    assert yt.downloads == ["pend"] and yt.subs_requests == []
    assert jobs.work_once(conn, settings, yt, now) is True
    assert yt.subs_requests == [("s1", ["ja", "lt"])]
    assert subs_rows(conn, v)


def test_cleanup_removes_subtitle_files_grace_and_expiry(conn, settings, now):
    yt = FakeYT()
    c = make_channel(conn, now)
    w = ready_with_subs(conn, settings, c, "w1", now, keys=["ja"])
    e = ready_with_subs(conn, settings, c, "e1", now, keys=["lt"], published_at=now - 15 * 86400)
    jobs.fetch_subtitles_one(conn, settings, yt, now)
    jobs.fetch_subtitles_one(conn, settings, yt, now)
    repo.mark_watched(conn, w, now - 25 * H)
    files = [settings.subs_dir / "w1.ja.vtt", settings.subs_dir / "e1.lt.vtt"]
    assert all(f.exists() for f in files)
    jobs.cleanup(conn, settings, now)
    assert not any(f.exists() for f in files)
    assert repo.subtitles_for(conn, w) == [] and repo.subtitles_for(conn, e) == []


def test_delete_channel_returns_subtitle_paths(conn, settings, now):
    yt = FakeYT()
    c = make_channel(conn, now)
    ready_with_subs(conn, settings, c, "s1", now, keys=["ja"])
    jobs.fetch_subtitles_one(conn, settings, yt, now)
    assert str(settings.subs_dir / "s1.ja.vtt") in repo.delete_channel(conn, c)


@pytest.fixture
def env(settings, now):
    yt = FakeYT()
    app = create_app(settings, yt=yt, start_background=False, clock=lambda: now)
    with TestClient(app) as client:
        db = connect(settings.db_path)
        yield client, db, yt
        db.close()


def test_subs_route_serves_vtt_and_rejects_bad_names(env, settings, now):
    client, db, yt = env
    c = make_channel(db, now)
    ready_with_subs(db, settings, c, "s1", now, keys=["ja"])
    jobs.fetch_subtitles_one(db, settings, yt, now)
    r = client.get("/subs/s1/ja.vtt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/vtt")
    assert "こんにちは" in r.text
    assert client.get("/subs/s1/lt.vtt").status_code == 404
    assert client.get("/subs/x/..%2Ffeed.vtt").status_code == 404
    (settings.subs_dir / "s1.ja.vtt").unlink()
    assert client.get("/subs/s1/ja.vtt").status_code == 404


def test_queue_json_includes_subs(env, settings, now):
    client, db, yt = env
    c = make_channel(db, now)
    a = ready_with_subs(db, settings, c, "s1", now, keys=["ja"])
    b = ready_with_subs(db, settings, c, "s2", now, keys=[])
    jobs.fetch_subtitles_one(db, settings, yt, now)
    repo.queue_add(db, [a, b])
    q = client.get("/api/queue").json()
    assert q[0]["subs"] == [{"lang": "ja", "group": "ja", "label": "日本語", "src": "/subs/s1/ja.vtt"}]
    assert q[1]["subs"] == []


# ---------- final review fixes ----------

def test_pick_subtitle_langs_named_tracks():
    got = youtube.pick_subtitle_langs({"ja-JSKu1lH1m2o": [{}], "zh-Hant-abc": [{}], "lt-x": [{}]})
    assert got == [("ja-JSKu1lH1m2o", "日本語"), ("zh-Hant-abc", "中文 (繁體)"), ("lt-x", "Lietuvių")]


def test_pick_subtitle_langs_exact_beats_named():
    assert youtube.pick_subtitle_langs({"ja-abc": [{}], "ja": [{}]}) == [("ja", "日本語")]


def test_subtitle_group_is_shared_across_variants():
    assert youtube.subtitle_group("zh-CN") == youtube.subtitle_group("zh-Hans") == "zh-Hans"
    assert youtube.subtitle_group("zh-TW") == youtube.subtitle_group("zh-Hant-abc") == "zh-Hant"
    assert youtube.subtitle_group("ja-xyz") == "ja"
    assert youtube.subtitle_group("en") is None


def test_queue_json_subs_have_group(env, settings, now):
    client, db, yt = env
    c = make_channel(db, now)
    a = ready_with_subs(db, settings, c, "s1", now, keys=["zh-CN"])
    jobs.fetch_subtitles_one(db, settings, yt, now)
    repo.queue_add(db, [a])
    s = client.get("/api/queue").json()[0]["subs"][0]
    assert s == {"lang": "zh-CN", "group": "zh-Hans", "label": "中文 (简体)", "src": "/subs/s1/zh-CN.vtt"}


def test_download_subtitles_ignores_missing_formats(ydl, tmp_path):  # noqa: F811
    ydl.info = {}
    youtube.download_subtitles("abc", ["ja"], tmp_path, None)
    assert ydl.last_opts["ignore_no_formats_error"] is True


# ---------- follow-ups (v1.3.1) ----------

def test_fetch_discards_files_if_video_was_cleaned_meanwhile(conn, settings, now):
    c = make_channel(conn, now)
    v = ready_with_subs(conn, settings, c, "s1", now, keys=["ja"])

    class YT(FakeYT):
        def download_subtitles(self, video_id, keys, subs_dir, cookies_file):
            out = super().download_subtitles(video_id, keys, subs_dir, cookies_file)
            repo.clear_file(conn, v)  # cleanup ran while yt-dlp was fetching
            return out

    assert jobs.fetch_subtitles_one(conn, settings, YT(), now) is True
    assert repo.subtitles_for(conn, v) == []
    assert list(settings.subs_dir.glob("s1.*")) == []


def test_failed_fetch_leaves_no_stray_files(conn, settings, now):
    c = make_channel(conn, now)
    ready_with_subs(conn, settings, c, "s1", now, keys=["ja", "lt"])

    class YT(FakeYT):
        def download_subtitles(self, video_id, keys, subs_dir, cookies_file):
            (subs_dir / f"{video_id}.ja.vtt").write_text("WEBVTT\n")  # first language written...
            raise YouTubeError("429")  # ...then the second one failed

    jobs.fetch_subtitles_one(conn, settings, YT(), now)
    assert list(settings.subs_dir.glob("s1.*")) == []


def test_successful_fetch_removes_non_vtt_leftovers(conn, settings, now):
    c = make_channel(conn, now)
    v = ready_with_subs(conn, settings, c, "s1", now, keys=["ja", "lt"])

    class YT(FakeYT):
        def download_subtitles(self, video_id, keys, subs_dir, cookies_file):
            out = super().download_subtitles(video_id, ["ja"], subs_dir, cookies_file)
            (subs_dir / f"{video_id}.lt.json3").write_text("{}")  # no vtt offered for lt
            return out

    jobs.fetch_subtitles_one(conn, settings, YT(), now)
    assert sorted(p.name for p in settings.subs_dir.glob("s1.*")) == ["s1.ja.vtt"]
    assert [r["lang"] for r in repo.subtitles_for(conn, v)] == ["ja"]


def test_claim_subtitle_job_is_exclusive(settings, now):
    from app.db import connect, init_db

    a = connect(settings.db_path)
    init_db(a)
    b = connect(settings.db_path)
    c = make_channel(a, now)
    ready_with_subs(a, settings, c, "s1", now, keys=["ja"])
    assert repo.claim_subtitle_job(a, now) is not None
    assert repo.claim_subtitle_job(b, now) is None
    a.close()
    b.close()


def test_no_subtitle_fetch_for_unfollowed_channels(conn, settings, now):
    c = make_channel(conn, now)
    ready_with_subs(conn, settings, c, "s1", now, keys=["ja"])
    repo.unfollow_channel(conn, c, None, now)
    assert jobs.fetch_subtitles_one(conn, settings, FakeYT(), now) is False
