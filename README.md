# downldr

downldr is a public/shareable web app that lets users paste a video URL (X, Facebook, YouTube, etc.) and download it via yt-dlp.

## Features

- **FastAPI backend + job polling**: `POST /api/downloads` creates a background job and returns `202`; the browser polls `GET /api/downloads/{job_id}` for preview, progress, and completion, and can cancel jobs that are still queued or fetching.
- **Temporary links**: each download gets an unguessable token that expires after 15 minutes (configurable). Expired files are cleaned up automatically.
- **Vercel-ready storage**: on Vercel, files and small job records are stored in a private Vercel Blob store and served through the function with stateless HMAC-signed links. Local development uses a disk + in-memory store by default.
- **Quality selector**: choose **1080p**, **720p** (default), **480p**, or **Audio (M4A)**. Options are capped by `DOWNLDR_MAX_HEIGHT`.
- **Preflight preview**: metadata is fetched with `yt-dlp --simulate --dump-single-json` before downloading, showing title, thumbnail, duration, uploader, site, and a size estimate; unsupported links and links estimated to exceed the size limit are rejected early.
- **Safe yt-dlp invocation**: subprocess arguments are fixed, the URL is passed after `--`, no shell is used, playlists are limited to one item, and downloads have time/size/concurrency limits. It prefers a combined MP4 at the requested height to avoid merging, falls back to merged MP4 video + M4A audio, and uses `--concurrent-fragments 4`.
- **URL validation**: only public `http(s)` URLs are accepted; loopback, private, link-local and reserved addresses are rejected.
- **Abuse protection**: per-IP sliding-window rate limit, request-size limit, bounded queue wait time, and a concurrency limit on downloads.
- **Minimal frontend**: a paste-link input, quality picker, live staged progress (“Fetching video…” → “Finishing up…”) with elapsed timer, preview card, cancel button, optional auto-download once ready while keeping the temporary link, clear error states, a collapsible supported-sites list in the footer, and a pure **Black / White** icon theme switch (persisted in `localStorage`).
- **SEO**: canonical URL, meta/Open Graph/Twitter tags, JSON-LD structured data, `robots.txt`, and `sitemap.xml`.

## Requirements

- Python 3.11+ (tested with Python 3.14 locally; Vercel uses Python 3.12 from `.python-version`)
- `ffmpeg`: bundled via `imageio-ffmpeg`; a system `ffmpeg` on `PATH` is used as a fallback
- A JavaScript runtime for YouTube's JS challenges: Deno is enabled by default by `yt-dlp`; the repo bundles a static QuickJS binary for Linux x86_64 (`bin/qjs-linux-x86_64`, from quickjs-ng v0.19.0, used on Vercel), and Node, Bun, or QuickJS on `PATH` are detected as fallbacks
- Network access from the server to the video sites

## Setup (local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000>. Interactive API docs are at <http://127.0.0.1:8000/docs>.

Local development uses the disk-backed store in `./data` unless Vercel Blob credentials are present (see below).

## Deploying to Vercel

The project is set up for Vercel's FastAPI framework preset: `app/main.py` exports `app`, dependencies live in `requirements.txt`, and `vercel.json` sets the function duration, bundle excludes, and cleanup cron.

1. Link the project and create a **private** Blob store (the access mode must be chosen at creation time):

   ```bash
   vercel link
   vercel blob create-store downldr-downloads --access private --yes
   ```

   `--yes` connects the store to the project in all environments and sets `BLOB_STORE_ID` / OIDC variables. Use `--access public` instead and set `DOWNLDR_BLOB_ACCESS=public` only if you deliberately want a public store.

2. Add the two server secrets in the Vercel project (Production, and Preview if you use it):

   ```bash
   openssl rand -hex 32   # use the output for each variable below
   vercel env add DOWNLDR_SIGNING_SECRET production
   vercel env add CRON_SECRET production
   ```

   - `DOWNLDR_SIGNING_SECRET` signs the temporary download links. It is required on Vercel so any instance can verify links created by another instance.
   - `CRON_SECRET` protects `GET /api/cron/cleanup`. Vercel automatically sends it as `Authorization: Bearer <CRON_SECRET>` when invoking the cron job.

3. Deploy:

   ```bash
   vercel --prod
   ```

   You can also import the Git repository in the Vercel dashboard; leave the Framework Preset on FastAPI (or let it auto-detect) and add the same environment variables.

### How the Vercel setup works

- The browser or `curl` submits a URL and quality to `POST /api/downloads`. The server stores a private job document at `downldr-jobs/<job_id>.json`, returns `202` with the job record, and keeps the worker alive after the response with Vercel's `wait_until` context.
- The worker queues for a concurrency slot, runs the preflight metadata check, downloads to a per-job directory under `/tmp/downldr`, then streams the file into Vercel Blob (`downldr/<expiry-timestamp>/<uuid>.<ext>`) and removes the local temp directory. Job progress, preview, result, and errors are written back to the job blob.
- The browser polls `GET /api/downloads/{job_id}` (with `Cache-Control: no-store`). Job blob reads use the metadata API plus an etag query parameter so polls do not receive stale CDN snapshots.
- `POST /api/downloads/{job_id}/cancel` writes a small private marker blob (`downldr-jobs/<job_id>.cancel`); queued or fetching workers notice it, stop the yt-dlp process group, and mark the job `cancelled`. Jobs in `finishing` or terminal states are no longer cancellable.
- The ready result contains a self-contained HMAC-signed `/api/files/<token>` link. Any function instance can verify it without shared state.
- `GET /api/files/<token>` streams the private blob through the function (required for private blobs and needed for files over Vercel's 4.5 MB buffered-response limit) with `Cache-Control: private, no-store`. Expired tokens return `404`; accessing an expired token also schedules a best-effort delete of the blob.
- `GET /api/cron/cleanup` deletes file blobs under `downldr/` past their embedded expiry plus a 5-minute grace period, and expired job/cancel blobs under `downldr-jobs/`. `vercel.json` schedules it daily at 04:00 UTC, which satisfies Hobby's once-per-day minimum; on Pro you can make the schedule more frequent.
- `vercel.json` sets `maxDuration: 300` for the FastAPI function (Hobby's maximum) to cover the 180-second download timeout plus upload time. The Python bundle is well under the 500 MB uncompressed limit.

### Testing Vercel Blob locally

With the project linked and the store created, pull the development environment and run with the Blob backend:

```bash
vercel env pull .env.local
set -a; source .env.local; set +a
export DOWNLDR_STORAGE_BACKEND=blob
export DOWNLDR_SIGNING_SECRET="$(openssl rand -hex 32)"
uvicorn app.main:app --reload
```

`DOWNLDR_STORAGE_BACKEND=auto` (the default) selects Blob when `VERCEL=1` or when Blob environment variables (`BLOB_STORE_ID`, `BLOB_READ_WRITE_TOKEN`, or `VERCEL_BLOB_READ_WRITE_TOKEN`) are present; otherwise it uses the local store. Force `local` or `blob` explicitly if needed.

## Project layout

```
downldr/
├── app/
│   ├── __init__.py
│   ├── blob_storage.py  # Vercel Blob upload/stream/cleanup backend
│   ├── config.py        # environment-driven settings
│   ├── main.py          # FastAPI app, routes, cleanup
│   ├── downloader.py    # safe yt-dlp wrapper, format selection, preflight, errors
│   ├── jobs.py          # job models + local/Blob job stores
│   ├── qualities.py     # quality options and defaults
│   ├── runner.py        # background job runner, progress persistence, upload
│   ├── security.py      # URL validation / SSRF guard
│   ├── store.py         # in-memory token registry + temp file lifecycle (local mode)
│   ├── tokens.py        # stateless HMAC-signed download tokens
│   ├── ratelimit.py     # per-IP sliding-window rate limiter
│   └── static/
│       ├── index.html
│       ├── styles.css
│       └── app.js
├── bin/
│   └── qjs-linux-x86_64 # bundled QuickJS for yt-dlp JS challenges
├── vercel.json
├── .vercelignore       # Keeps local venv/data out of deployment uploads
├── .python-version     # Python 3.12 on Vercel
├── requirements.txt
├── README.md
└── TODO.md
```

## API

### `POST /api/downloads`

Creates a download job and starts it in the background.

Request:

```json
{
  "url": "https://www.youtube.com/watch?v=jNQXAC9IVRw",
  "quality": "720p"
}
```

`quality` is optional and defaults to `720p`. Available values are `1080p`, `720p`, `480p`, and `audio` (labeled **Audio (M4A)**), filtered by `DOWNLDR_MAX_HEIGHT`.

Response (`202`, with `Location: /api/downloads/<job_id>` and `Cache-Control: no-store`):

```json
{
  "job_id": "1798547490-SKcCcpQhcW3nk-IhWX15u6GRrGCEU1DX",
  "status": "queued",
  "message": "Queued…",
  "quality": "720p",
  "created_at": 1798547490.12,
  "updated_at": 1798547490.12,
  "preview": null,
  "progress": null,
  "result": null,
  "error": null,
  "cancel_requested": false,
  "can_cancel": true
}
```

Immediate request errors return `{ "detail": "message" }` (`400` invalid URL/quality, `413` request body too large, `429` rate limited, `503` storage/scheduling unavailable). Rate-limited responses include a `Retry-After` header. Download-time failures are reported in the job record, not as the initial response.

### `GET /api/downloads/{job_id}`

Polls a job and returns its public record (`Cache-Control: no-store`). `status` moves through `queued`, `fetching`, `finishing`, and then one of `ready`, `error`, or `cancelled`.

- `preview` appears after the preflight metadata check: `title`, `thumbnail`, `duration_seconds`, `uploader`, `site`, `estimated_bytes`.
- `progress` contains `percent`, `downloaded_bytes`, `total_bytes`, `speed_bps`, and `eta_seconds` while downloading.
- `result` on `ready`:

```json
{
  "filename": "Me_at_the_zoo [jNQXAC9IVRw].mp4",
  "size_bytes": 533931,
  "media_type": "video/mp4",
  "download_url": "/api/files/<token>",
  "expires_in_seconds": 900,
  "expires_at": "2026-12-29T08:35:17+00:00"
}
```

- `error` on failure: `{ "status": 413, "detail": "message" }`, using the same status-code meanings as below (`413` too large, `422` unsupported/unavailable, `502` site unreachable/blocked, `503` server busy, `504` timeout).
- `can_cancel` is true only while the job is `queued` or `fetching` and cancellation has not been requested.
- Unknown, invalid, or expired job IDs return `404`. Non-terminal jobs older than the server's maximum runtime (queue timeout + download timeout + 90 seconds) are reported as a `504` error.

### `POST /api/downloads/{job_id}/cancel`

Requests cancellation of a queued or fetching job. Returns the updated job record; `cancel_requested` becomes `true` and `can_cancel` becomes `false`. Jobs that are already `finishing` or terminal are returned unchanged. Poll `GET /api/downloads/{job_id}` until `status` is `cancelled` (or `ready`/`error` if it finished first).

### `POST /api/download` (legacy alias)

Hidden backwards-compatible route that accepts the same body as `POST /api/downloads` and returns the same `202` job response. Clients should use `/api/downloads` and poll for completion.

Example:

```bash
curl -X POST http://127.0.0.1:8000/api/downloads \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://download.samplelib.com/mp4/sample-5s.mp4", "quality": "720p"}'

curl http://127.0.0.1:8000/api/downloads/<job_id>
curl -X POST http://127.0.0.1:8000/api/downloads/<job_id>/cancel
```

### `GET /api/files/{token}`

Serves the prepared file as an attachment. Returns `404` if the token is unknown or expired.

### `GET /api/cron/cleanup`

Deletes expired temporary downloads and expired job records. Requires `Authorization: Bearer <CRON_SECRET>`; returns `401` if `CRON_SECRET` is unset or does not match. Vercel Cron invokes this automatically with the bearer header. Returns `{"ok": true, "deleted": <n>, "jobs_deleted": <n>}` (local mode also reports `orphaned`).

### `GET /api/health`

Returns `{ "status": "ok" }`.

### SEO routes

`GET /robots.txt` and `GET /sitemap.xml` are generated from the configured site URL. `GET /` includes canonical, Open Graph/Twitter, and JSON-LD metadata.

## Configuration

All settings are optional environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `DOWNLDR_DATA_DIR` | `./data` (`/tmp/downldr` on Vercel) | Where per-job download directories are stored |
| `DOWNLDR_STORAGE_BACKEND` | `auto` | `auto`, `local`, or `blob`. `auto` picks Blob on Vercel or when Blob env vars are present |
| `DOWNLDR_BLOB_ACCESS` | `private` | Access mode of the Blob store: `private` or `public` |
| `DOWNLDR_SIGNING_SECRET` | unset | Secret used to sign download links in Blob mode; **required on Vercel** |
| `CRON_SECRET` | unset | Bearer secret for `/api/cron/cleanup`; Vercel Cron sends it automatically when set |
| `DOWNLDR_DOWNLOAD_TTL_SECONDS` | `900` | Lifetime of a temporary download link |
| `DOWNLDR_MAX_FILESIZE_MB` | `250` | Maximum video size passed to yt-dlp (also enforced after download) |
| `DOWNLDR_MAX_HEIGHT` | `1080` | Maximum selectable video height in pixels; larger quality options are hidden |
| `DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS` | `180` | Hard timeout for each download job (3 minutes; preflight counts toward it) |
| `DOWNLDR_MAX_CONCURRENT_DOWNLOADS` | `3` | Concurrent downloads allowed per process/instance |
| `DOWNLDR_QUEUE_TIMEOUT_SECONDS` | `15` | How long a background job waits for a free download slot before failing with `503` |
| `DOWNLDR_CLEANUP_INTERVAL_SECONDS` | `60` | How often expired local downloads and jobs are swept |
| `DOWNLDR_RATE_LIMIT_REQUESTS` | `10` | Download requests allowed per IP per window |
| `DOWNLDR_RATE_LIMIT_WINDOW_SECONDS` | `300` | Rate-limit window length |
| `DOWNLDR_TRUST_PROXY` | `false` | Trust proxy IP headers for rate limiting (automatic on Vercel) |
| `DOWNLDR_COOKIES_FILE` | unset | Optional Netscape-format cookies file passed to yt-dlp for sites that require sign-in |
| `DOWNLDR_SITE_URL` | unset | Public site URL used for canonical links, Open Graph, `robots.txt`, and `sitemap.xml` (falls back to `VERCEL_PROJECT_PRODUCTION_URL` or the request host) |

Job records are retained for `DOWNLDR_DOWNLOAD_TTL_SECONDS + DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS + 600` seconds (local cleanup/cron removes them). A non-terminal job is treated as stale after `DOWNLDR_QUEUE_TIMEOUT_SECONDS + DOWNLDR_DOWNLOAD_TIMEOUT_SECONDS + 90` seconds, which is also the default polling limit shown in the UI.

## Production notes

- **Vercel storage**: connect a private Vercel Blob store and set `DOWNLDR_SIGNING_SECRET` and `CRON_SECRET`. Without the signing secret, blob-mode job creation/polling/cancel and file downloads return `503`. On Hobby, the cleanup cron can only run once per day, so expired blobs and job records may remain in storage until the next daily sweep (already-expired links are still rejected and lazily deleted when accessed). On Pro you can tighten the schedule in `vercel.json`. Blob storage and transfer count against your Vercel plan's Blob allowance.
- **Serverless caveats**: Vercel functions have a 300-second maximum duration on Hobby (the 180-second download timeout plus upload time must fit), and small `/tmp` scratch space. Background job work relies on Vercel's `wait_until` context; if it cannot be scheduled, job creation returns `503`. Job state lives in Blob JSON documents plus cancel markers so any instance can serve polls/cancels; a job whose instance dies is reported as a `504` stale error after the maximum runtime. The Python bundle includes yt-dlp, imageio-ffmpeg, and the QuickJS binary; keep dependencies pinned so it stays under the 500 MB uncompressed limit. The in-memory rate limiter and download semaphore are per instance and best-effort in serverless; use Vercel Firewall/WAF or external shared storage if you need strict global limits. For local/self-hosted multi-worker deployments, move tokens/rate-limit counters, job records, and files to shared storage and use a real job queue.
- **Cookies**: `DOWNLDR_COOKIES_FILE` expects a file on disk; on Vercel the bundled filesystem is read-only, so a cookies file would need to be placed under `/tmp` at runtime or baked into the deployment (not recommended for secrets).
- URL validation resolves the hostname before downloading, but cannot fully prevent redirects or DNS rebinding. For a public deployment, run `yt-dlp` in a container/sandbox with restricted egress, put it behind a reverse proxy, and set `DOWNLDR_TRUST_PROXY=true` only when that proxy sets `X-Forwarded-For`.
- Keep yt-dlp fresh, as sites change often: `pip install -U yt-dlp`.
- Only download content you have the right to save, and respect each platform's terms of service.
