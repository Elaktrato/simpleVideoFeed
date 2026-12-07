# Subtitles Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Creator-uploaded Japanese, Mandarin and Lithuanian subtitles are fetched after each video downloads and can be switched on with a CC button in the player.

**Architecture:** The poll's existing metadata lookup records which wanted languages exist. A low-priority job fetches those `.vtt` files after the video is ready, with retries that never block downloads. Queue JSON carries the subtitle list, and the player attaches `<track>` children to the single `<video>`.

**Tech Stack:** FastAPI, SQLite, yt-dlp, vanilla JS, pytest, Playwright e2e (`scripts/e2e_player.mjs`).

**Spec:** `docs/superpowers/specs/2026-12-07-subtitles-design.md`

## Global Constraints

- **Manual subtitles only.** Read yt-dlp's `subtitles`, never `automatic_captions`.
- **Wanted languages and labels:**

  | Keys | Label |
  |---|---|
  | `ja` | `日本語` |
  | `lt` | `Lietuvių` |
  | `zh-Hans`, `zh-CN`, `zh-SG` | `中文 (简体)` |
  | `zh-Hant`, `zh-TW`, `zh-HK` | `中文 (繁體)` |
  | `zh` | `中文` |

  Keep one key per label, preferring the exact key `zh-Hans` / `zh-Hant`. Output order: ja, zh-simplified, zh-traditional, zh, lt.
- **A subtitle failure never blocks or delays a video download.** Subtitles are fetched only when `download_one` has nothing to do.
- **Retries:** 3 attempts, backoff 30 min, then 60, then give up silently.
- **Files** live in `/data/subs/{yid}.{key}.vtt` (`Settings.subs_dir`) and are deleted with their video: watched grace, expiry, channel delete or unfollow cleanup.
- **CC is off by default.** The chosen language is remembered per device in `localStorage` (`svf.subLang`, wrapped in try/catch). The CC button is hidden when the video has no subtitles.
- **No backfill.** The single `<video>` is never recreated. Nothing loads from YouTube while watching.
- **Existing databases upgrade in place** through `MIGRATIONS`.

## Review Focus

1. **A creator uploads only automatic captions, or only other languages:** the video gets no `subs_wanted` and no CC button. Tested in Task 1 (`test_pick_subtitle_langs_ignores_automatic_and_others`).
2. **The download loop is busy with a backlog of videos:** no subtitle fetch runs until `download_one` returns False. Tested in Task 2 (`test_download_loop_prefers_videos`, a unit test on the helper `jobs.work_once`).
3. **A video is cleaned up (watched grace or expiry) before or after its subtitles arrive:** the files are deleted, and the fetch job doesn't run for expired or file-less videos. Tested in Task 2.
4. **Switching from a video with subtitles to one without:** the old `<track>`s are removed and the CC button disappears. The remembered language stays saved for the next video that has it. Tested in Task 3 (e2e).
5. **A malicious or odd file name in `/subs/...`:** returns 404 and never escapes `subs_dir`. Tested in Task 2.

---

### Task 1: Discover wanted subtitle languages

**Files:** Modify `app/youtube.py`, `app/db.py`, `app/repo.py`, `app/jobs.py` (`poll_channel`) and `tests/fakeyt.py`. Test: `tests/test_subtitles.py` (new).

**Interfaces (produced):**
- `youtube.WANTED_SUBS`: the table from Global Constraints as an ordered structure.
- `youtube.pick_subtitle_langs(subtitles: dict | None) -> list[tuple[str, str]]` returns `(yt_key, label)` pairs, applying the dedupe and order rules.
- `VideoMeta` gains `subtitle_langs: list[str] = field(default_factory=list)`, the keys only. `fetch_meta` fills it from `info.get("subtitles")`.
- **Database:**
  - Columns `videos.subs_wanted TEXT` (comma-separated keys or NULL), `videos.subs_attempts INTEGER NOT NULL DEFAULT 0` and `videos.subs_next_at INTEGER NOT NULL DEFAULT 0`, all in `SCHEMA` and in `MIGRATIONS`.
  - Table `subtitles(video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE, lang TEXT NOT NULL, label TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY(video_id, lang))`.
- `repo.set_subs_wanted(conn, video_id: int, keys: list[str]) -> None` stores NULL when the list is empty.
- `poll_channel` calls `set_subs_wanted` for new videos whose metadata has `subtitle_langs`.
- `FakeYT.fetch_meta` returns `VideoMeta(600, "not_live", [])` by default.

- [ ] **Step 1: Write failing tests** in `tests/test_subtitles.py`:
  - `test_pick_subtitle_langs_basic`: `{"ja":[…], "lt":[…], "en":[…]}` gives `[("ja","日本語"), ("lt","Lietuvių")]`.
  - `test_pick_subtitle_langs_chinese_variants`: `{"zh-TW":[…], "zh-Hant":[…], "zh-CN":[…]}` gives `[("zh-CN","中文 (简体)"), ("zh-Hant","中文 (繁體)")]`.
  - `test_pick_subtitle_langs_ignores_automatic_and_others`: `None` and `{}` give `[]`, and `{"en":[…]}` gives `[]`.
  - `test_fetch_meta_returns_subtitle_langs`: monkeypatch `yt_dlp.YoutubeDL` as in `tests/test_youtube.py`, with info `{"duration": 60, "subtitles": {"ja": [{}]}, "automatic_captions": {"lt": [{}]}}`. Expect `subtitle_langs == ["ja"]`.
  - `test_poll_stores_subs_wanted`: FakeYT meta for a new video has `subtitle_langs=["ja","lt"]`. After a poll, `get_video_by_yid(...)["subs_wanted"] == "ja,lt"`. Another video without subtitles has `subs_wanted` None.
  - `test_init_db_migrates_subtitle_columns`: on the old videos schema (copy the v1.2.0 `CREATE TABLE videos`), `init_db` adds the 3 columns and the `subtitles` table.
- [ ] **Step 2: Run `.venv/bin/pytest tests/test_subtitles.py -q`.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `.venv/bin/pytest -q`.** Expected: all pass.
- [ ] **Step 5: Commit** with `feat(subtitles): discover creator subtitles in wanted languages`.

### Task 2: Fetch, store, serve and clean up subtitle files

**Files:** Modify `app/config.py` (`subs_dir`), `app/youtube.py`, `app/repo.py`, `app/jobs.py`, `app/main.py` and `tests/fakeyt.py`. Test: `tests/test_subtitles.py`.

**Interfaces (produced):**
- `Settings.subs_dir` → `data_dir / "subs"`. It is created at startup next to `videos_dir` and `thumbs_dir`, and in the tests' `settings` fixture.
- `youtube.download_subtitles(video_id: str, keys: list[str], subs_dir: Path, cookies_file: str | None) -> dict[str, Path]`:
  - Uses yt-dlp with `skip_download: True`, `writesubtitles: True`, `writeautomaticsub: False`, `subtitleslangs: keys`, `subtitlesformat: "vtt"`, `outtmpl: str(subs_dir / "%(id)s")` and `noplaylist: True`.
  - Returns the keys whose `{subs_dir}/{video_id}.{key}.vtt` exists.
  - Raises `YouTubeError` on a yt-dlp error.
- `FakeYT.download_subtitles` writes `WEBVTT\n\n00:00.000 --> 00:02.000\nこんにちは\n` files for the requested keys, unless `fake.subs_errors[video_id]` holds errors to raise in order.
- **Repo:**
  - `repo.claim_subtitle_job(conn, now) -> Row | None`: the oldest `published_at` video with `status='ready'`, `file_path` not null, `subs_wanted` not null, `subs_attempts < 3` and `subs_next_at <= now`.
  - `repo.add_subtitle(conn, video_id, lang, label, path) -> None`
  - `repo.finish_subtitles(conn, video_id) -> None` sets `subs_wanted` to NULL.
  - `repo.fail_subtitles(conn, video_id, now) -> int` increments the attempts and sets `subs_next_at = now + 1800 * 2 ** (attempts - 1)`, returning the attempts. At 3 attempts it also sets `subs_wanted` to NULL.
  - `repo.subtitles_for(conn, video_id) -> list[Row]` returns them ordered by the Global Constraints order. Simplest: order by position in `WANTED_SUBS`, done in Python.
- **Jobs:**
  - `jobs.fetch_subtitles_one(conn, settings, yt, now) -> bool` returns False when there's nothing to do. It catches every exception from `download_subtitles` as a failure.
  - `jobs.work_once(conn, settings, yt, now) -> bool` is `download_one(...) or fetch_subtitles_one(...)`. `main.download_loop` calls `work_once` instead of `download_one`.
  - **Cleanup:** the watched-grace path, the expiry path and `repo.delete_channel` must also remove the subtitle files. `delete_channel` returns subtitle paths too, and `jobs.cleanup` unlinks them and deletes the `subtitles` rows for grace and expiry.
- **Routes and JSON:**
  - `GET /subs/{yid}/{key}.vtt`: both parts must match `^[A-Za-z0-9_-]{1,32}$`, and a `subtitles` row must exist with its file on disk. Serve with `media_type="text/vtt"`. Anything else returns 404.
  - Queue JSON items gain `subs: [{"lang": key, "label": label, "src": "/subs/{yid}/{key}.vtt"}]`, empty when there are none.

- [ ] **Step 1: Write failing tests** in `tests/test_subtitles.py`:
  - `test_fetch_subtitles_job_success`: a ready video with `subs_wanted="ja,lt"` gives 2 `subtitles` rows, both files exist, `subs_wanted` is None, and the job returns True. A second call returns False.
  - `test_fetch_subtitles_only_after_ready`: a pending video with `subs_wanted` set makes the job return False.
  - `test_fetch_subtitles_backoff_then_gives_up`: 3 errors. After the 1st, `subs_next_at == now + 1800`, and the job returns False at `now + 60`. After the 2nd (at its next_at), `next_at += 3600`. After the 3rd, `subs_wanted` is None and there are no rows.
  - `test_download_loop_prefers_videos`: one pending video plus one ready video with `subs_wanted`. The 1st `work_once` downloads the pending video (FakeYT `downloads == [pending yid]`, no subtitle calls). The 2nd fetches subtitles.
  - `test_cleanup_removes_subtitle_files_grace_and_expiry`: one watched video past grace and one expired, each with a `.vtt` → both files are gone and both `subtitles` rows deleted.
  - `test_delete_channel_returns_subtitle_paths`
  - `test_subs_route_serves_vtt_and_rejects_bad_names`: 200 with `text/vtt` content type and the file body. `/subs/x/..%2Ffeed.vtt`, an unknown key and a missing file each return 404.
  - `test_queue_json_includes_subs`: `subs[0] == {"lang": "ja", "label": "日本語", "src": "/subs/<yid>/ja.vtt"}`, and a video without subtitles has `[]`.
- [ ] **Step 2: Run the tests.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run `.venv/bin/pytest -q`.** Expected: all pass.
- [ ] **Step 5: Commit** with `feat(subtitles): fetch after download, serve as WebVTT, clean up with videos`.

### Task 3: Player CC button and tracks

**Files:** Modify `app/templates/base.html`, `app/static/js/player.js`, `app/static/css/app.css`, `scripts/seed_demo.py` and `scripts/e2e_player.mjs`. Test: `tests/test_pages.py` and e2e.

**Interfaces:**
- **Markup:** a `<button type="button" class="cc" data-p="cc" aria-label="Subtitles" hidden>CC</button>` in the bar, between the queue and ⏯ buttons, and in `.sh-ctl`, before Done. Plus a small menu `<div class="ccmenu" role="menu" hidden>` inside `#player`, filled by JS with `Off` and one button per label (`data-p="cc-pick" data-lang`).
- **Player:**
  - On `load(item)`: remove all `<track>` children, then for each entry in `item.subs` append `<track kind="subtitles" srclang label src>`. Set every textTrack's `mode = "disabled"`, except the one matching the remembered `svf.subLang`, which is set to `"showing"` once loaded.
  - CC buttons are visible only when `current().subs.length > 0`. The `.on` class shows when a track is showing.
  - **Tap:** with one sub, toggle that language and remember it, or remember `"off"` when turning it off. With several, open `.ccmenu` next to the tapped button. Picking an entry sets that language, or Off, remembers it and closes the menu. Escape or an outside click closes the menu.
- `::cue` styling: `font-family: var(--font-ui)`, background `rgba(22,22,30,.78)`, colour `var(--fg)`.
- **Seed (`--clips`):** write `/data/subs/{yid}.ja.vtt` for clip `a`, insert its `subtitles` row (`ja`, `日本語`) and leave `b` and `c` without subtitles. The existing e2e checks must keep passing.

- [ ] **Step 1: Write failing tests.**
  - `tests/test_pages.py`: `test_player_has_cc_buttons`. `/` contains `data-p="cc"` twice and `class="ccmenu"`.
  - e2e (new step 21, fresh queue `[a, b]`, on the background page context):
    1. With a playing, the CC button is visible and no track is showing.
    2. Tapping CC gives a `textTracks[0].mode === "showing"` and `localStorage["svf.subLang"] === "ja"`.
    3. Skipping to b hides the CC button, `video.querySelectorAll("track").length === 0`, and the video element is the same one.
    4. `Player.playNow(a)` again shows the track as `"showing"` without a tap.
- [ ] **Step 2: Run them and see them fail.** Seed with `--clips`, serve, then run `DATA_DIR=<seed> NODE_PATH=$(npm root -g) node scripts/e2e_player.mjs <url>`.
- [ ] **Step 3: Implement.** Then screenshot the sheet with CC on, at 390px, and look at it.
- [ ] **Step 4: Run the full pytest and the full e2e.** Expected: all pass.
- [ ] **Step 5: Commit** with `feat(player): CC button with remembered subtitle language`.

### Task 4: Docs, review, release 1.3.0

- [ ] **Step 1:** README: add a feature bullet, "Subtitles (Japanese, Mandarin, Lithuanian — only ones the creator uploaded) via the CC button", and mention `/data/subs` in "How it works". CHANGELOG `[Unreleased]` → `### Added`. Commit with `docs: subtitles`.
- [ ] **Step 2:** Run the final whole-branch review and one fix pass, per the execution skill.
- [ ] **Step 3:** Git-flow:
  - Merge into `develop` and push, and wait for green CI.
  - Create `release/1.3.0`: bump the version and date the changelog.
  - Merge into `main` and `develop`, and push both.
  - The owner creates tag `v1.3.0` with `gh release create`.
