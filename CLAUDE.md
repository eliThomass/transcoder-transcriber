# CLAUDE.md

This file guides Claude Code (claude.ai/code) when it works in this repository.

## Project

A web app for cloud video transcoding and transcription, built as a group project for CPSC 454 (Cloud Security) at CSUF. Users upload videos through a React frontend. A FastAPI service works with AWS to run the jobs: FFmpeg does the transcoding and faster-whisper does the transcription on EC2 workers. Results are kept in S3 for a limited time so users can view or download them.

**This is a cloud security course.** Security choices (IAM, least privilege, private buckets, input handling) are part of what is graded, not an afterthought. When you add AWS or upload code, prefer the secure option and say why.

## Current state (Cognito, S3, SQS, and the worker on EC2; API and frontend run locally)

Cognito login, S3 for files and SQS for jobs: the browser uploads straight to S3 with a presigned POST, `POST /jobs` puts a `WorkerJobMessage` on the job queue, the worker (`worker/main.py`, a Docker image in ECR running on one EC2 instance) encodes and transcribes and writes the results to S3, then reports back on a results queue that the API applies. Downloads are presigned GET links. Job and user data stay in the API's local SQLite (RDS was cut on 2026-11-29: the API runs on developers' laptops, and only the workers move to EC2). AWS resources (bucket, queues, user pool), team IAM limits and their settings are in `docs/aws-resources.md`. A fuller version (auth, signed URLs, SQS-style queue and separate worker process, tests) is saved on the `feat/full-local-backend` branch. Check the code before assuming a piece exists.

- `api/`: FastAPI app. Every route except `/health` and the login redirects needs a session, and users only see their own uploads and jobs (other users' jobs return 404).
  - `auth.py`: Cognito managed login as a confidential OAuth client (code flow + PKCE, `state`, `nonce`, client secret). `/auth/callback` verifies the ID token (JWKS signature, `iss`, `aud`, `exp`, `token_use`, `nonce`, `email_verified`), then creates a server-side session: random ID in an httpOnly, Secure, `SameSite=Lax` cookie, only its SHA-256 stored, 8 h expiry. Cognito tokens are discarded. `current_user` / `CurrentUser` is the dependency routes use.
  - `config.py`: env-driven settings (`DATA_DIR`, `S3_BUCKET`, `AWS_REGION`, `SQS_QUEUE_URL`, `SQS_RESULTS_URL`, `MAX_UPLOAD_BYTES`, `CORS_ORIGINS`, `COGNITO_*`, `FRONTEND_URL`, `COOKIE_SECURE`, ...). Loads the gitignored root `.env` (template: `.env.example`); the Cognito client secret lives only there.
  - `storage.py`: every S3 call (boto3 default credential chain, SigV4). `upload_form` (presigned POST: exact key, `video/mp4`, 1 byte to `MAX_UPLOAD_BYTES`, 10 min), `download_url` (presigned GET, `attachment`, 5 min), `exists` (HEAD).
  - `queues.py`: `send_job` (job queue) and `consume_reports`, a background thread started in `main.py`'s lifespan that long-polls the results queue. `apply_report` only moves jobs forward (queued → processing → ready/failed), so duplicate or out-of-order reports are harmless; it rejects result keys outside `output_prefix(userId, jobId)` and maps worker error codes to user text (`USER_ERRORS`). Malformed reports are dropped.
  - `db.py`: SQLite (`local_data/app.sqlite3`) with `users` (id = Cognito `sub`), `sessions`, `uploads` and `jobs` (both with `user_id`). `init_db` adds `user_id` to older databases; old ownerless rows stay hidden.
  - `schemas.py`: Pydantic mirror of the parts of `frontend/src/api/types.ts` in use. Keep the two in sync.
  - `jobs.py`: `POST /uploads` (presigned POST), `POST /jobs` (409 until the object is in S3; enqueues the job, and deletes it again with a 503 if SQS fails), `GET /jobs` (first marks the user's jobs older than `STALE_JOB_HOURS` that never finished as failed) and `GET /jobs/{id}/download?file=video|transcript|srt` (presigned GET after the ownership, `ready`, `expiresAt` and object-exists checks).
  - Per-user limits (`MAX_ACTIVE_JOBS`, `MAX_UPLOADS_PER_DAY` in `config.py`): `POST /uploads` checks both and `POST /jobs` checks active jobs, inside `BEGIN IMMEDIATE` so parallel requests can't slip past; 429 with a user-facing message.
  - S3 keys: `uploads/<userId>/<uploadId>.mp4`, `outputs/<userId>/<jobId>/video_<res>.mp4`, `…/video_<res>_transcript.json` and `.srt`. Lifecycle rules delete uploads after 1 day and outputs after 7. The DB stores only the JSON key; the SRT path is derived from it.
- `worker/`: the worker process plus teammates' scripts. Keep the scripts' names and signatures; teammates own them.
  - `main.py`: `uv run python -m worker.main`. Long-polls the job queue one job at a time, validates the message (`WorkerJobMessage`), reports `started`, downloads the upload to a temp dir, runs `probeVideo`, `runFfmpeg` and `run_faster_whisper`, uploads the results, reports the result, then deletes the message. A heartbeat thread extends the message's visibility every 10 min. Errors become a `failed` report with a code (`invalid_input` / `encode_failed`); only a crash leaves the message for redelivery. Malformed messages are left for the DLQ. Bucket and queue URLs come from env vars (root `.env` when run locally; `ec2/user-data.sh` on EC2). It maps setting keys to FFmpeg values (`HEIGHTS`, `VIDEO_ENCODERS`, ...) and never touches the database. It imports only `api.schemas` from the API.
  - `Ffmpeg_script.py` (Grmnca): `runFfmpeg(...)` takes raw FFmpeg values; `outputFile=None` falls back to the `videos_un/` → `videos_pro/` test folders. Also `probeVideo()` (ffprobe check: duration, frame size, audio). The command forces `-f mp4 -protocol_whitelist file`, caps output with `-t`, and strips metadata. The test call at the bottom runs only under `__main__`.
  - `faster_whisper_script.py` (Brian): `run_faster_whisper(video)` writes `<video>_transcript.json` (full text, timestamped segments, word count, speech rate) and `<video>_transcript.srt` (subtitles), and returns `(json_path, srt_path)`; both are `None` if there's no audio. `transcribe()` returns a one-shot generator, so it's turned into a list before both writers use it. The model (`WHISPER_MODEL`, default `medium.en`) is loaded once.
  - `Dockerfile` (repo root) builds the worker image: locked deps, FFmpeg, the Whisper model baked in (`HF_HUB_OFFLINE=1`), non-root, only the worker code plus `api/schemas.py` (`.dockerignore` is an allow-list). `ec2/user-data.sh` is the launch template's boot script: installs Docker, logs in to ECR with the instance role, logs out again, and runs a pinned image tag read-only with no capabilities. Settings and deploy steps are in `docs/aws-resources.md`.
  - `converter.py`: an unfinished JSON → SRT converter, now superseded by `create_srt()` in `faster_whisper_script.py`. `videos_un/`, `videos_pro/` and `worker/*.mp4` are teammates' committed test files.
- Not implemented yet: `GET /jobs/{id}`, `DELETE /jobs/{id}`, expiry cleanup and tests.
- `frontend/`: React 19 + Vite + TypeScript. `App.tsx` renders a top bar (`components/TopBar.tsx`) with **Encode** and **Library** tabs and Log in / Sign up buttons, which navigate to the API's `/auth/login` / `/auth/signup` (Cognito's pages; the app never shows a password field). Tabs use the URL hash (`#/encode`, `#/library`; see `config/navigation.ts`), not a router library. The logged-in `user` state lives in `App.tsx`.
  - `src/pages/UploadPage.tsx` (Encode tab): MP4 file picker, Low/Medium/High/Custom preset, and dropdowns for each FFmpeg option. Submit calls `startEncode()` (see below). The file picker is a 16:9 "monitor" drop zone (click or drag-and-drop) with SMPTE color bars.
  - `src/pages/LibraryPage.tsx` (Library tab): when logged out, a prompt to log in. When logged in, the user's jobs with status (queued / processing / ready / failed; re-fetched every 5 s while any job is queued or processing, paused while the tab is hidden), expiry, and buttons to download the video, the transcript (JSON) and subtitles (SRT).
  - Styling is plain CSS with BEM-style class names (`upload-form__section`, `field__label`, ...). `src/styles/global.css` holds the design tokens (CSS variables), base styles, and the shared `.page`, `.button` and `.field` styles. Each page or component imports its own stylesheet next to it (e.g. `UploadPage.css`). The look: cool grey "paper", graphite ink, a single blue accent (`--accent`) and the Archivo variable font from Google Fonts, which uses `font-stretch` for width. Avoid generic template looks (cards with shadows, gradients, all-caps labels).
  - `src/config/transcodeOptions.ts` defines every dropdown's options, the `TranscodeSettings` type and the preset values. Option values are short keys (`'h264'`, `'720p'`), not FFmpeg flags. The API must map them to arguments from its own whitelist.
  - `src/components/SelectField.tsx` is the reusable labelled `<select>`.
  - `src/dev/FfmpegCommandPreview.tsx` shows the FFmpeg command for the current settings, rendered only when `import.meta.env.DEV` is true (it is stripped from production builds). Keep dev-only tools in `src/dev/`. Its key → flag mapping is for display only; the backend owns the real one.
- There are no tests, no Python linter config and no infrastructure-as-code yet.

### Connecting the frontend to the API

All backend calls go through a small layer, so pages and components never call `fetch` directly:

- `src/config/api.ts`:
  - `API_BASE_URL` comes from `VITE_API_BASE_URL` (see `frontend/.env.example`) and defaults to `http://localhost:8000`.
  - `API_ROUTES` lists every endpoint path the frontend expects, with its method and response shape in comments.
  - `API_CONNECTED` holds one flag per feature (`auth`, `jobs`; `jobs` also covers `/uploads`).
- `src/api/types.ts`: **the API contract.** Every request and response type, plus the worker message types. The Pydantic models must mirror it; the conventions are at the top of the file.
- `src/api/client.ts`: `apiFetch()` sends JSON with `credentials: 'include'` and turns FastAPI `{ "detail": ... }` errors into `ApiError`.
- `src/api/health.ts`: `checkHealth`.
- `src/auth/authApi.ts`: `logIn` and `signUp` (page navigations to the API), `logOut` (POST, then visits the returned Cognito logout URL, `https:` only) and `getCurrentUser`.
- `src/jobs/jobsApi.ts`: `createUpload`, `uploadToS3`, `createJob`, `startEncode` (runs those three in order), `listJobs`, `getJob`, `deleteJob` and `getDownloadLink`. `getDownloadLink` rejects any URL that isn't `https:` before the page navigates to it.

While a flag in `API_CONNECTED` is false, its functions return mock data from `src/dev/mockApi.ts` in `npm run dev` and a "not available yet" error in production builds. To connect a feature:

1. Build the FastAPI endpoints to match `API_ROUTES` and the TypeScript types.
2. Flip the flag to `true`.

Backend contract notes:

- **Sessions:** use an **httpOnly, Secure, SameSite cookie** set by the API. Never store tokens in `localStorage`.
- **CORS:** FastAPI needs CORS with `allow_credentials=True` and an explicit origin list (e.g. `http://localhost:5173`), not `*`.
- **JSON field names:** return camelCase JSON (e.g. Pydantic `alias_generator=to_camel`) so it matches `src/api/types.ts`.
- **Downloads:** the API returns a short-lived presigned S3 GET URL (`{ "url": ... }`) with `Content-Disposition: attachment`. It must check that the video belongs to the logged-in user before signing.
- **Expiry:** `expiresAt` should match the S3 lifecycle rule, so the UI's "Expires in N days" is accurate.

### API contract

Types are in `frontend/src/api/types.ts`; paths are in `frontend/src/config/api.ts`. Every endpoint except `/health`, `/auth/login`, `/auth/signup` and `/auth/callback` requires the session cookie and acts only on the logged-in user's own data. The user id always comes from the session, never from the request.

| Method | Path | Request | Response |
|---|---|---|---|
| GET | `/health` | | `HealthResponse` |
| GET | `/auth/login` | page visit | 303 to Cognito managed login |
| GET | `/auth/signup` | page visit | 303 to Cognito sign-up |
| GET | `/auth/callback` | `code`, `state` from Cognito | 303 to the frontend's `#/library` + session cookie |
| POST | `/auth/logout` | | `LogoutResponse` (Cognito logout URL), clears cookie |
| GET | `/auth/me` | | `User`, or 401 |
| POST | `/uploads` | `CreateUploadRequest` | `UploadTicket` (201): presigned S3 POST |
| POST | `/jobs` | `CreateJobRequest` | `Job` (202) |
| GET | `/jobs` | | `Job[]`, newest first |
| GET | `/jobs/{jobId}` | | `Job` |
| DELETE | `/jobs/{jobId}` | | 204; deletes the job's S3 files early |
| GET | `/jobs/{jobId}/download?file=video\|transcript\|srt` | | `DownloadLink` |

The encode flow:

1. `POST /uploads` returns a presigned S3 POST, whose policy enforces the size limit and the `video/mp4` content type.
2. The browser uploads the file straight to S3.
3. `POST /jobs` validates the settings (Literal types), records the job, and enqueues a `WorkerJobMessage` on SQS. For now one always-on EC2 worker picks it up; scaling isn't built.

**Workers are only ever started as a side effect of `POST /jobs`.** There is no public "start worker" endpoint, so users never control infrastructure directly.

Worker messages:

- **`WorkerJobMessage`** (API → SQS → worker) carries everything a worker needs: `jobId`, `userId`, `inputKey`, `outputPrefix`, `settings`, `transcribe`, and `schemaVersion` for future changes.
- **The bucket and queue names come from the worker's environment, not the message**, so a forged message can't point a worker at another bucket.
- **`WorkerJobStarted` and `WorkerJobResult`** (tagged by `type`) are what a worker reports back on the results queue (`transcoding-titans-results`). Workers never get database access, so a compromised worker can only touch S3 and SQS.

## Commands

Python backend (run from the repo root; uses **uv**):

```bash
uv sync                                   # install deps into .venv
uv run uvicorn api.main:app --reload --reload-dir api   # dev server at http://localhost:8000
WHISPER_MODEL=base uv run python -m worker.main          # local worker, only to test worker changes (competes with EC2)
uv add <pkg>                              # add a dependency (updates pyproject.toml + uv.lock)
uv export --format requirements-txt > requirements.txt   # regenerate after dep changes
```

`--reload-dir api` keeps reloads to our code (`fastapi dev` also watches `.venv/`). Jobs run on the EC2 worker, so API restarts don't interrupt them. The API (and a local worker) need a current `aws login`. `WHISPER_MODEL=base` makes local transcription faster (the default `medium.en` is ~1.5 GB and slow on CPU).

`requirements.txt` is generated by `uv export`. Do not edit it by hand. Regenerate it whenever `pyproject.toml` changes so that pip users stay in sync.

Frontend (run from `frontend/`):

```bash
npm install
npm run dev       # http://localhost:5173
npm run build     # tsc -b && vite build (type-checks first)
npm run lint      # eslint
```

The root `.gitignore` is the Python template, and its `lib/` rule also ignores `frontend/src/lib/`. Don't put frontend source in a folder named `lib`.

The frontend uses the React Compiler (`babel-plugin-react-compiler` via `@rolldown/plugin-babel` in `vite.config.ts`), so manual `useMemo` and `useCallback` are usually unnecessary. `tsconfig.app.json` enables `noUnusedLocals`, `noUnusedParameters`, `verbatimModuleSyntax` (use `import type` for type-only imports) and `erasableSyntaxOnly` (no `enum` and no parameter properties).

System dependency: **FFmpeg** must be installed on the machine (`brew install ffmpeg` / `apt install ffmpeg`). It is not a pip package. The repo pins Python **3.12** (`.python-version`, `requires-python >=3.12`).

## Planned architecture

```
React (upload UI)
  → FastAPI: auth, validate request, issue presigned S3 PUT URL
  → browser uploads directly to S3  (uploads/<jobId>/<file>)
  → FastAPI sends job message to SQS
  → EC2 worker(s) long-poll SQS, download input from S3
  → run FFmpeg (transcode renditions / thumbnail) and faster-whisper (transcript)
  → upload outputs to S3 (outputs/<jobId>/...), delete SQS message
  → FastAPI reports job status; frontend fetches results via presigned GET URLs
```

Example SQS job message:

```json
{ "jobId": "abc123", "inputKey": "uploads/video123.mp4", "outputs": ["1080p", "720p", "480p"] }
```

Job and user metadata stay in SQLite on the machine running the API (decided 2026-11-29; RDS was cut). Only the EC2 workers run on AWS compute, and they never touch the database.

### AWS conventions and security rules

- **Never commit AWS credentials** or `.env` files (`.env` is already gitignored). Developers use their own IAM user in the team account (`850870347029`) via `aws login --profile <name>` (temporary credentials; see the README). Code should rely on the default boto3 credential chain and never hard-code keys.
- **Workers use an IAM role (EC2 instance profile)**, never access keys. Each role follows least privilege and is scoped to specific ARNs and prefixes. For example, a worker may `s3:GetObject` on `uploads/*`, `s3:PutObject` on `outputs/*`, and receive/delete messages on one queue only.
- **S3 stays private.** Block Public Access stays on. Users reach objects only through **short-lived presigned URLs** generated by the API. Do not use public object URLs or `public-read` ACLs.
- **Retention** ("store for some time") should use S3 lifecycle expiration rules, not cron cleanup code.
- **SQS**: standard queues deliver at least once, so workers must be **idempotent**, meaning reprocessing the same `jobId` must be safe. The visibility timeout must exceed the worst-case job duration, or the worker must extend it while running. Configure a **dead-letter queue**. Workers should use long polling (`WaitTimeSeconds=20`).
- **Uploads are untrusted input.** Enforce size limits (for example with presigned POST conditions), validate the container and codec with `ffprobe` before processing, and generate object keys server-side (`uploads/<uuid>/...`) instead of trusting user filenames.

### FFmpeg usage

- Invoke FFmpeg with `subprocess.run([...])` and an **argument list**. Never use `shell=True` or string-interpolated commands, because filenames and options come from users and would allow command injection. Whitelist allowed resolutions, codecs and presets rather than passing user values through.
- **Supported codecs for now: H.264 video (`libx264`) and MP3 audio (`libmp3lame`) in MP4.** Don't add other codecs unless asked. Audio bitrate is not a user option; the AWS worker chooses it.
  - Known limitation: Apple's players (QuickTime, Finder Quick Look, Safari, iOS) can't decode MP3 inside MP4, so they play our outputs silently. Chrome, Firefox and VLC are fine. Switching to AAC (FFmpeg's built-in `aac`) would fix it, but that's a team decision that hasn't been made. If it happens, the schema must keep accepting `"mp3"` so existing jobs still load.
- Baseline rendition command (30 fps, CRF 23, `medium` preset):

  ```bash
  ffmpeg -i input.mp4 -vf "scale=-2:720" -r 30 -c:v libx264 -preset medium -crf 23 -c:a libmp3lame output_720p.mp4
  ```

  Renditions: 1080p, 720p, 480p. `scale=-2:<height>` keeps the aspect ratio (and an even width), so vertical videos are not stretched. Fixed `scale=1280:720` would distort them.
- Brightness adjustment uses `-vf "eq=brightness=0.1"`. Thumbnails can be produced with a single-frame extract such as `-ss <t> -frames:v 1 thumb.jpg`.
- Codec tradeoffs: H.264 is the most compatible and cheapest to encode. H.265/HEVC gives about 50% better compression but costs more to encode. AV1 compresses best but is the slowest and least supported. For audio, AAC is the default for MP4.

### Transcription

- Use `faster-whisper` (CTranslate2 backend; pulls in `av`, so it does not need the FFmpeg binary to decode audio). Model size and `compute_type` (for example `int8` on CPU instances) drive EC2 instance sizing and cost.

## Open design questions

Ask rather than assume on these:

- Which input containers are accepted: MP4 only, or MKV, MOV and others?
- How vertical and odd-aspect videos should be handled in renditions.
- Whether to scale workers on queue depth (an Auto Scaling group) or keep the single always-on instance.
- Optional features: thumbnails (first frame, random frame, or preview clip) and output format conversion.
