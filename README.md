# downldr

downldr is a public/shareable web app that lets users paste a video URL (X, Facebook, YouTube, etc.) and download it via yt-dlp.

## Features

- **FastAPI backend** that accepts a video URL and prepares the file with `yt-dlp`.
- **Temporary links**: each download gets an unguessable token that expires after 15 minutes (configurable). Expired files are cleaned up automatically.
- **Safe yt-dlp invocation**: subprocess arguments are fixed, the URL is passed after `--`, no shell is used, playlists are limited to one item, and downloads have time/size/concurrency limits.
- **URL validation**: only public `http(s)` URLs are accepted; loopback, private, link-local and reserved addresses are rejected.
- **Minimal frontend**: paste a URL → get a download button, with clear error states and a pure **Black / White** theme switch (persisted in `localStorage`).

## Requirements

- Python 3.11+ (tested with Python 3.14)
- `ffmpeg` on `PATH` (recommended; required to merge high-quality video + audio streams)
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

Errors return `{ "detail": "message" }` with an appropriate status code (`400` invalid URL, `413` too large, `422` unsupported/unavailable, `502` site unreachable/blocked, `504` timeout).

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
| `DOWNLDR_MAX_FILESIZE_MB` | `250` | Maximum video size passed to yt-dlp |
| `DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS` | `180` | Hard timeout for each yt-dlp run |
| `DOWNLDR_MAX_CONCURRENT_DOWNLOADS` | `3` | Concurrent downloads allowed |
| `DOWNLDR_CLEANUP_INTERVAL_SECONDS` | `60` | How often expired downloads are swept |

## Production notes

- The token registry is intentionally in-memory for simplicity: run a **single worker** (`uvicorn app.main:app --host 0.0.0.0 --port 8000` without `--workers`). For multiple workers/instances, move tokens and files to shared storage (e.g. Redis + object storage / S3) and use a job queue.
- URL validation resolves the hostname before downloading, but cannot fully prevent redirects or DNS rebinding. For a public deployment, run `yt-dlp` in a container/sandbox with restricted egress, and add rate limiting/reverse-proxy protection.
- Keep yt-dlp fresh, as sites change often: `pip install -U yt-dlp`.
- Only download content you have the right to save, and respect each platform's terms of service.
