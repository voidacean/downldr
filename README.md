# downldr

downldr is a public/shareable web app that lets users paste a video URL (X, Facebook, YouTube, etc.) and download it via yt-dlp.

## Features

- **FastAPI backend** that accepts a video URL and prepares the file with `yt-dlp`.
- **Temporary links**: each download gets an unguessable token that expires after 15 minutes (configurable). Expired files are cleaned up automatically.
- **Safe yt-dlp invocation**: subprocess arguments are fixed, the URL is passed after `--`, no shell is used, playlists are limited to one item, and downloads have time/size/concurrency limits. Video is capped at 720p by default and prefers MP4/M4A so downloads stay fast and reasonably sized.
- **URL validation**: only public `http(s)` URLs are accepted; loopback, private, link-local and reserved addresses are rejected.
- **Abuse protection**: per-IP sliding-window rate limit, request-size limit, bounded queue wait time, and a concurrency limit on downloads.
- **Minimal frontend**: an instruction, a paste-link input, clear error states, and a pure **Black / White** icon theme switch (persisted in `localStorage`).

## Requirements

- Python 3.11+ (tested with Python 3.14)
- `ffmpeg` on `PATH` (recommended; required to merge video + audio streams)
- A JavaScript runtime for YouTube's JS challenges: Deno is enabled by default by `yt-dlp`; Node, Bun, or QuickJS are auto-detected as fallbacks
- Network access from the server to the video sites

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000>. Interactive API docs are at <http://127.0.0.1:8000/docs>.

## Project layout

```
downldr/
├── app/
│   ├── __init__.py
│   ├── config.py        # environment-driven settings
│   ├── main.py          # FastAPI app, routes, background cleanup
│   ├── downloader.py    # safe yt-dlp subprocess wrapper + error mapping
│   ├── security.py      # URL validation / SSRF guard
│   ├── store.py         # in-memory token registry + temp file lifecycle
│   └── static/
│       ├── index.html
│       ├── styles.css
│       └── app.js
├── requirements.txt
├── README.md
└── TODO.md
```

## API

### `POST /api/download`

Request:

```json
{ "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw" }
```

Response (`200`):

```json
{
  "filename": "Me_at_the_zoo [jNQXAC9IVRw].mp4",
  "size_bytes": 533931,
  "download_url": "/api/files/<token>",
  "expires_in_seconds": 900,
  "expires_at": "2026-12-29T08:35:17+00:00"
}
```

Errors return `{ "detail": "message" }` with an appropriate status code (`400` invalid URL, `413` too large, `422` unsupported/unavailable, `429` rate limited, `502` site unreachable/blocked, `503` server busy, `504` timeout). Rate-limited responses include a `Retry-After` header.

Example:

```bash
curl -X POST http://127.0.0.1:8000/api/download \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://download.samplelib.com/mp4/sample-5s.mp4"}'
```

### `GET /api/files/{token}`

Serves the prepared file as an attachment. Returns `404` if the token is unknown or expired.

### `GET /api/health`

Returns `{ "status": "ok" }`.

## Configuration

All settings are optional environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `DOWNLDR_DATA_DIR` | `./data` | Where per-job download directories are stored |
| `DOWNLDR_DOWNLOAD_TTL_SECONDS` | `900` | Lifetime of a temporary download link |
| `DOWNLDR_MAX_FILESIZE_MB` | `250` | Maximum video size passed to yt-dlp (also enforced after download) |
| `DOWNLDR_MAX_HEIGHT` | `720` | Preferred maximum video height in pixels |
| `DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS` | `180` | Hard timeout for each yt-dlp run (3 minutes) |
| `DOWNLDR_MAX_CONCURRENT_DOWNLOADS` | `3` | Concurrent downloads allowed |
| `DOWNLDR_QUEUE_TIMEOUT_SECONDS` | `15` | How long a request waits for a free download slot before `503` |
| `DOWNLDR_CLEANUP_INTERVAL_SECONDS` | `60` | How often expired downloads are swept |
| `DOWNLDR_RATE_LIMIT_REQUESTS` | `10` | Download requests allowed per IP per window |
| `DOWNLDR_RATE_LIMIT_WINDOW_SECONDS` | `300` | Rate-limit window length |
| `DOWNLDR_TRUST_PROXY` | `false` | Trust the first `X-Forwarded-For` IP for rate limiting (enable only behind your own proxy) |
| `DOWNLDR_COOKIES_FILE` | unset | Optional Netscape-format cookies file passed to yt-dlp for sites that require sign-in |

## Production notes

- The token registry and rate limiter are intentionally in-memory for simplicity: run a **single worker** (`uvicorn app.main:app --host 0.0.0.0 --port 8000` without `--workers`). For multiple workers/instances, move tokens/rate-limit counters and files to shared storage (e.g. Redis + object storage / S3) and use a job queue.
- URL validation resolves the hostname before downloading, but cannot fully prevent redirects or DNS rebinding. For a public deployment, run `yt-dlp` in a container/sandbox with restricted egress, put it behind a reverse proxy, and set `DOWNLDR_TRUST_PROXY=true` only when that proxy sets `X-Forwarded-For`.
- Keep yt-dlp fresh, as sites change often: `pip install -U yt-dlp`.
- Only download content you have the right to save, and respect each platform's terms of service.
