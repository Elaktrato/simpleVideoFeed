# Subtitles: short design

*Date: 2026-12-07. Target release: v1.3.0.*

**Intent.** The owner wants to watch with subtitles in the languages they care about. Only creator-uploaded subtitles are used; YouTube's automatic captions are never used.

**Requirements (owner).**
- Only **creator-uploaded** subtitles. YouTube's automatic captions are never fetched.
- Only **Japanese, Mandarin and Lithuanian**. A video gets whichever of those exist. Most videos will have none.
- A **CC button** in the player (bar and full-screen) appears only when the playing video has subtitles. If more than one language exists, tapping it offers a choice: Off plus each language.
- **Off by default.** Once the owner picks a language, it is remembered and switched on automatically for later videos that have it.
- A subtitle failure **never** blocks or delays a video download.
- Subtitle files are deleted together with their video.
- **No backfill.** Only videos discovered after the update get subtitles.

**Approach (owner picked B).**
- **B. Chosen.** Record which wanted languages exist when a video is discovered: the metadata lookup the poll already does lists the creator's subtitles, so it costs no extra request. After the video downloads, fetch just those files in a separate, retryable step.
- **A. Rejected.** Fetching subtitles in the same yt-dlp run as the video risks a subtitle refusal failing the whole download.
- **On-demand fetch at watch time. Rejected.** It would load from YouTube while watching.

**Design.**
- **Language matching.** Use yt-dlp's manual `subtitles` keys only, never `automatic_captions`:

  | yt-dlp keys | Label |
  |---|---|
  | `ja` | 日本語 |
  | `lt` | Lietuvių |
  | `zh-Hans`, `zh-CN`, `zh-SG` | 中文 (简体) |
  | `zh-Hant`, `zh-TW`, `zh-HK` | 中文 (繁體) |
  | bare `zh` | 中文 |

  Keep at most one key per label, preferring the exact key `zh-Hans` / `zh-Hant`. The matching lives in one pure function in `app/youtube.py` that takes the subtitles dict and returns `[(key, label)]`, so the language list is easy to change later.
- **Discovery.** `youtube.fetch_meta` returns the wanted languages as a new `VideoMeta.subtitle_langs: list[str]` field. `poll_channel` stores them on the video.
- **Data.**
  - A new table `subtitles(video_id, lang, label, path, PRIMARY KEY(video_id, lang))` holds the files that were fetched.
  - `videos.subs_wanted TEXT` holds the languages still to fetch, comma-separated, or NULL.
  - `videos.subs_attempts INTEGER DEFAULT 0` and `videos.subs_next_at INTEGER DEFAULT 0` control retries.
  - Columns are added through the existing `MIGRATIONS` list; the table through `CREATE TABLE IF NOT EXISTS`.
- **Fetching.**
  - A new job, `fetch_subtitles_one(conn, settings, yt, now) -> bool`, picks the oldest *ready* video with `subs_wanted` set, `subs_attempts < 3` and `subs_next_at <= now`.
  - It calls `youtube.download_subtitles(video_id, keys, subs_dir, cookies) -> dict[key, Path]`, which uses yt-dlp with `skip_download`, `writesubtitles`, exact `subtitleslangs` and `subtitlesformat: vtt`.
  - It records each file and clears `subs_wanted`. On failure, the attempts count goes up and the next try is scheduled 30 min later, doubling each time. After 3 failures it gives up silently.
  - The download loop runs this job only when `download_one` has nothing to do, so videos always come first.
- **Storage.** Files go in `/data/subs/{yid}.{key}.vtt`, a separate directory, so the video directory's partial-file cleanup can never touch them. Cleanup deletes them in all three cases: watched grace period, retention expiry, and channel delete or unfollow.
- **Serving.** `GET /subs/{yid}/{key}.vtt` serves the file as `text/vtt` and validates the names, like `/media`. Queue JSON items gain `subs: [{lang, label, src}]`.
- **Player.**
  - On loading a video, the player adds `<track kind="subtitles">` children to the single `<video>`, removing old tracks first. It never recreates the video element.
  - CC buttons appear in the bar and the sheet only when `subs` is non-empty. One language means the button toggles it on and off; several open a small menu with Off and each label.
  - The chosen language is remembered per device in `localStorage` (try/catch). On load, if the current video has that language it is shown; otherwise subtitles are off.
  - Chrome's own CC menu in the native controls also works. Cue text is styled readably with `::cue`.

**Tests.**
- pytest:
  - language matching: manual vs automatic, Chinese variants, dedupe
  - `fetch_meta` returns the languages
  - poll stores `subs_wanted`
  - the fetch job: success, failure → backoff → gives up after 3, and it only runs after the video is ready
  - cleanup deletes the subtitle files
  - the `/subs` route, including bad names
  - queue JSON includes `subs`
  - migration on a v1.2.0 database
- e2e: seed a clip with a Japanese `.vtt`. The CC button is visible, and turning it on gives a track with `mode === "showing"`. The language choice persists to the next video that has it. A video without subtitles shows no CC button.

**Non-goals.** No automatic captions. No translation. No subtitle backfill for existing videos. No styling settings.
