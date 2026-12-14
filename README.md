# YouTube Downloader (FastAPI + yt-dlp + FFmpeg)

A small web app that downloads single YouTube videos, whole playlists, or hand-picked videos from a playlist, at up to 1080p (MP4) or as audio only (MP3/M4A). No paid APIs: just `yt-dlp` and `FFmpeg`.

## Features

- **Preview first.** Paste a link and see title, thumbnail, duration and uploader. For playlists you get the full list with checkboxes and **Select all / Deselect all**, so you can drop intros or off-topic items before anything heavy runs.
- **Resolution cap with safe fallback.** Choose 1080p, 720p, 480p or 360p. If a video has no stream at that height, the best stream *below* it is used, so the job doesn't fail.
- **MP4 or audio.** MP4 (video + audio, merged with FFmpeg), MP3 (192 kbps) or M4A.
- **Background jobs with live progress.** Downloads run in a queue; the page polls once a second and shows per-video and overall progress, including the merge/convert step.
- **Per-video fault tolerance.** A private, deleted or region-locked video is marked failed with a plain-language reason, and the rest carry on. Failures are also listed in `_failed.txt` inside the ZIP.
- **Ordered filenames.** Playlist items are named `01 - Title.mp4`, using the video's position in the playlist (so deselecting item 2 leaves `01` and `03`, keeping the creator's order).
- **Delivery.** One video is served directly; several are bundled into a ZIP.
- **Automatic cleanup.** Files are deleted 45 minutes after a job finishes, or a few minutes after you download them, whichever comes first. Leftovers are wiped at startup and shutdown.
- **Cancel** a running job at any time.

## Requirements

- Python 3.10+
- FFmpeg (needed to merge 1080p video+audio and to make MP3/M4A)

### Install FFmpeg

| OS | Command |
|----|---------|
| Windows | `winget install Gyan.FFmpeg` (then reopen the terminal) |
| macOS | `brew install ffmpeg` |
| Ubuntu / Debian | `sudo apt install ffmpeg` |
| Fedora | `sudo dnf install ffmpeg` |

Check with `ffmpeg -version`. If it isn't on your `PATH`, set `FFMPEG_LOCATION` (see below). The page shows a banner when FFmpeg is missing.

## Setup and run

```bash
cd yt-downloader

python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt

uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

Open <http://127.0.0.1:8000>.

> **Run a single worker.** Job state is kept in memory, so don't use `--workers N` with N > 1.

### Keep yt-dlp up to date

YouTube changes often and old yt-dlp versions stop working. If downloads start failing everywhere, run:

```bash
pip install -U "yt-dlp[default]"
```

Recent yt-dlp releases may also want a JavaScript runtime (Deno is the recommended one) to extract some YouTube formats. If you see "no formats" or signature errors on an up-to-date install, see yt-dlp's documentation for current requirements.

## Configuration (environment variables)

| Variable | Default | Meaning |
|----------|---------|---------|
| `DOWNLOAD_DIR` | `<system temp>/ytdl_web` | Where jobs write files. Keep it outside the project when using `--reload`. |
| `FILE_TTL_MINUTES` | `45` | How long a finished job's files stay available. |
| `POST_DOWNLOAD_GRACE_SECONDS` | `300` | Remaining lifetime after the file has been fetched (kept non-zero so retries and resumed transfers work). |
| `CLEANUP_INTERVAL_SECONDS` | `60` | How often the cleanup task runs. |
| `MAX_CONCURRENT_JOBS` | `2` | Jobs processed at once; others wait in the queue. |
| `MAX_ITEMS_PER_JOB` | `200` | Maximum videos in one request. |
| `MAX_PLAYLIST_ITEMS` | `500` | Maximum playlist entries listed in the preview. |
| `MIN_FREE_DISK_MB` | `500` | New jobs are refused below this much free space. |
| `YTDLP_COOKIES_FILE` | unset | Path to a Netscape-format `cookies.txt` (see troubleshooting). |
| `FFMPEG_LOCATION` | unset | Path to the FFmpeg binary or its folder, if not on `PATH`. |

Example: `FILE_TTL_MINUTES=30 MAX_CONCURRENT_JOBS=1 uvicorn main:app`

## Project structure

```
main.py                 FastAPI app: routes, validation, cleanup scheduler
services/
  config.py             Environment-based settings
  downloader.py         yt-dlp layer: URL validation, metadata, format selection,
                        download + progress hooks, error translation
  jobs.py               Job queue, per-item state, ZIP packaging, TTL cleanup
templates/index.html    Page markup
static/styles.css       Styles (plain CSS)
static/app.js           UI logic (plain JavaScript)
requirements.txt
```

`services/downloader.py` is the only module that imports yt-dlp, so format selection, playlist parsing and error messages are all in one place.

## API

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/api/health` | FFmpeg present?, yt-dlp version, TTL |
| `POST` | `/api/info` | `{url, single_only}` → metadata and playlist entries (no download) |
| `POST` | `/api/jobs` | `{items:[{id,index,title}], quality, mode, label, is_playlist, playlist_size}` → `{job_id}` |
| `GET` | `/api/jobs/{id}` | Status, overall progress, per-item progress and errors |
| `GET` | `/api/jobs/{id}/file` | The MP4/MP3/M4A (single) or ZIP (multiple) |
| `DELETE` | `/api/jobs/{id}` | Cancel a running job, or discard a finished one now |

`quality` is one of `1080, 720, 480, 360`; `mode` is `video`, `mp3` or `m4a`. Interactive docs are at `/docs`.

## How quality selection works

For video the format expression is `bv*[height<=N]+ba/b[height<=N]/w`, sorted by resolution first, then H.264/AAC. yt-dlp picks the best video and audio streams at or below `N`, FFmpeg merges them into MP4, and anything not already MP4 is remuxed. A video that tops out at 720p simply downloads at 720p when you ask for 1080p.

## Troubleshooting

- **"Sign in to confirm you're not a bot" / age-restricted videos.** YouTube sometimes demands a signed-in session, especially from server IPs. Export your browser cookies to a `cookies.txt` (Netscape format) and set `YTDLP_COOKIES_FILE=/path/to/cookies.txt`. Use a throwaway account; heavy automated use can get accounts flagged.
- **Everything fails with extraction or signature errors.** Update yt-dlp (above).
- **"FFmpeg isn't installed".** Install it and restart the server, or set `FFMPEG_LOCATION`.
- **A video is "blocked in the server's region" or "private".** It's logged as failed and the rest of the playlist continues.
- **Link has both a video and a playlist.** A checkbox appears under the link box to download just that one video.
- **Windows: a file can't be deleted immediately.** Cleanup retries on its next pass, and leftovers are removed at startup.

## Security notes if you expose it beyond localhost

- Only `youtube.com` / `youtu.be` links are accepted, and the server downloads by video ID, never by arbitrary client-supplied URLs.
- There is **no authentication or rate limiting**. Put it behind a reverse proxy with auth and limits before making it public.
- Downloads use real bandwidth and disk. Tune `MAX_CONCURRENT_JOBS`, `MAX_ITEMS_PER_JOB` and `MIN_FREE_DISK_MB` for your machine.

## Legal

Downloading may violate YouTube's Terms of Service and copyright law depending on the content and where you live. Use this only for videos you own, have permission to download, or that are licensed for it (for example Creative Commons).
