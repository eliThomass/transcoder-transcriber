import logging
import re
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path, PurePath
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.datastructures import UploadFile

from api import db, rds_job_summaries
from api.auth import CurrentUser
from api.config import API_PUBLIC_URL, MAX_UPLOAD_BYTES, RETENTION_DAYS, STORAGE_DIR
from api.schemas import CreateJobRequest, CreateUploadRequest, DownloadLink, Job, TranscodeSettings, UploadTicket
from worker.Ffmpeg_script import InvalidInput, probeVideo, runFfmpeg
from worker.faster_whisper_script import run_faster_whisper

log = logging.getLogger(__name__)
router = APIRouter(tags=["jobs"])
Db = Annotated[sqlite3.Connection, Depends(db.get_db)]

# One job at a time so FFmpeg and Whisper don't compete for the CPU.
_executor = ThreadPoolExecutor(max_workers=1)

# Frontend setting keys -> FFmpeg values; only these can reach FFmpeg.
HEIGHTS = {"1080p": "1080", "720p": "720", "480p": "480"}
VIDEO_ENCODERS = {"h264": "libx264"}
AUDIO_ENCODERS = {"mp3": "libmp3lame"}
AUDIO_BITRATE = "128k"  # not a user option

DownloadFile = Literal["video", "transcript", "srt"]


# Converts a jobs table row into the API's Job response.
def _job_from_row(row: sqlite3.Row, summary: dict | None = None) -> Job:
    settings = summary.get("settings") if summary else None
    return Job(
        id=row["id"], status=row["status"],
        file_name=summary.get("videoName", row["file_name"]) if summary else row["file_name"],
        settings=(TranscodeSettings.model_validate(settings) if settings else
                  TranscodeSettings.model_validate_json(row["settings"])),
        transcribe=summary.get("transcribe", bool(row["transcribe"])) if summary else bool(row["transcribe"]),
        created_at=row["created_at"], updated_at=row["updated_at"], expires_at=row["expires_at"],
        output_size_bytes=row["output_size_bytes"], has_transcript=row["transcript_key"] is not None,
        error=row["error"],
    )


# Any job by ID, for the background worker only. Routes use _user_job instead.
def _job_row(conn: sqlite3.Connection, job_id: UUID | str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id),)).fetchone()
    if not row:
        raise HTTPException(404, "Job not found.")
    return row


# A job owned by this user. Other users' jobs return 404, so their existence isn't revealed.
def _user_job(conn: sqlite3.Connection, job_id: UUID | str, user: sqlite3.Row) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM jobs WHERE id = ? AND user_id = ?", (str(job_id), user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "Job not found.")
    return row


# Records a job's final status and output files.
def _finish(conn: sqlite3.Connection, job_id: str, status: str, error: str | None = None,
            output_key: str | None = None, transcript_key: str | None = None, size: int | None = None) -> None:
    with conn:
        conn.execute(
            """UPDATE jobs SET status = ?, error = ?, output_key = ?, transcript_key = ?,
                   output_size_bytes = ?, updated_at = ? WHERE id = ?""",
            (status, error, output_key, transcript_key, size, db.to_db(db.utcnow()), job_id),
        )


# Runs on the background thread. On AWS this is the EC2 worker's job, fed by SQS.
def process_job(job_id: str) -> None:
    conn = db.connect()
    try:
        row = _job_row(conn, job_id)
        with conn:
            conn.execute("UPDATE jobs SET status = 'processing', updated_at = ? WHERE id = ?",
                         (db.to_db(db.utcnow()), job_id))
        settings = TranscodeSettings.model_validate_json(row["settings"])
        src = STORAGE_DIR / row["input_key"]
        output_key = f"outputs/{job_id}/video_{settings.resolution}.mp4"
        out = STORAGE_DIR / output_key
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            has_audio = probeVideo(src)  # rejects anything that isn't a real MP4 video
            runFfmpeg(
                str(src), None, HEIGHTS[settings.resolution],
                None if settings.frame_rate == "original" else settings.frame_rate,
                VIDEO_ENCODERS[settings.video_codec], settings.encoding_speed, settings.quality,
                AUDIO_ENCODERS[settings.audio_codec], AUDIO_BITRATE, outputFile=out, brightness=settings.brightness,
            )
            transcript_key = None
            if row["transcribe"] and has_audio:
                # Transcribes our own output, not the raw upload; writes video_<res>_transcript.json/.srt beside it.
                json_file, _ = run_faster_whisper(str(out))
                if json_file:
                    transcript_key = Path(json_file).relative_to(STORAGE_DIR).as_posix()
            _finish(conn, job_id, "ready", output_key=output_key, transcript_key=transcript_key,
                    size=out.stat().st_size)
        except Exception as e:
            shutil.rmtree(out.parent, ignore_errors=True)  # don't keep partial outputs
            if isinstance(e, InvalidInput):
                _finish(conn, job_id, "failed", "This file couldn't be read as an MP4 video.")
            else:
                log.exception("job %s failed", job_id)
                _finish(conn, job_id, "failed", "Encoding failed. Try again later.")
    finally:
        conn.close()


# Step 1 of encoding: reserve an upload. On AWS this returns a presigned S3 POST instead.
@router.post("/uploads", status_code=201)
def create_upload(body: CreateUploadRequest, conn: Db, user: CurrentUser) -> UploadTicket:
    if body.size_bytes > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"Videos can be at most {MAX_UPLOAD_BYTES // 1024**2} MB.")
    upload_id = uuid4()
    key = f"uploads/{upload_id}.mp4"  # server-generated; the user's filename is display-only
    with conn:
        conn.execute("INSERT INTO uploads (id, user_id, file_name, key) VALUES (?, ?, ?, ?)",
                     (str(upload_id), user["id"], body.file_name, key))
    return UploadTicket(
        upload_id=upload_id, url=f"{API_PUBLIC_URL}/uploads/{upload_id}/file", fields={},
        max_size_bytes=MAX_UPLOAD_BYTES, expires_at=db.utcnow() + timedelta(minutes=15),
    )


# Step 2: the browser sends the file here (stand-in for uploading straight to S3).
# No session check, like a presigned S3 POST: the random upload ID only its owner knows is the permission.
@router.post("/uploads/{upload_id}/file", status_code=204)
async def receive_upload(upload_id: UUID, request: Request, conn: Db) -> None:
    # Reject oversized bodies before reading them (S3 enforces this with the POST policy).
    length = request.headers.get("content-length", "")
    if not length.isdigit() or int(length) > MAX_UPLOAD_BYTES + 64 * 1024:  # small allowance for form headers
        raise HTTPException(413, "This file is larger than the upload limit.")
    row = conn.execute("SELECT key FROM uploads WHERE id = ? AND received = 0", (str(upload_id),)).fetchone()
    if not row:
        raise HTTPException(404, "Upload not found or already received.")
    dest = STORAGE_DIR / row["key"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    async with request.form(max_files=1) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(400, "Missing file.")
        size = 0
        try:
            with dest.open("wb") as out:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:  # don't trust the declared size either
                        raise HTTPException(413, "This file is larger than the upload limit.")
                    out.write(chunk)
        except HTTPException:
            dest.unlink(missing_ok=True)
            raise
    with conn:
        conn.execute("UPDATE uploads SET received = 1 WHERE id = ?", (str(upload_id),))


# Step 3: record the job and start it in the background.
@router.post("/jobs", status_code=202)
def create_job(body: CreateJobRequest, conn: Db, user: CurrentUser) -> Job:
    upload = conn.execute("SELECT * FROM uploads WHERE id = ? AND user_id = ?",
                          (str(body.upload_id), user["id"])).fetchone()
    if not upload:
        raise HTTPException(404, "Upload not found.")
    if not upload["received"]:
        raise HTTPException(409, "The video hasn't finished uploading.")
    job_id, now = str(uuid4()), db.utcnow()
    try:
        with conn:
            conn.execute(
                """INSERT INTO jobs (id, user_id, upload_id, status, file_name, settings, transcribe, input_key,
                       created_at, updated_at, expires_at)
                   VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)""",
                (job_id, user["id"], upload["id"], upload["file_name"], body.settings.model_dump_json(by_alias=True),
                 body.transcribe, upload["key"], db.to_db(now), db.to_db(now),
                 db.to_db(now + timedelta(days=RETENTION_DAYS))),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "This upload already has a job.")
    try:
        rds_job_summaries.save_summary(
            job_id=job_id,
            user_id=user["id"],
            requested_at=db.to_db(now),
            summary={
                "videoName": upload["file_name"],
                "settings": body.settings.model_dump(by_alias=True),
                "transcribe": body.transcribe,
            },
        )
    except Exception as exc:
        log.exception("could not save job request summary to RDS for job %s", job_id)
        with conn:
            conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        raise HTTPException(503, "Job history is temporarily unavailable. Try again.") from exc
    _executor.submit(process_job, job_id)
    return _job_from_row(_job_row(conn, job_id))


# The user's own jobs, newest first.
@router.get("/jobs")
def list_jobs(conn: Db, user: CurrentUser) -> list[Job]:
    rows = conn.execute("SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC", (user["id"],))
    try:
        summaries = rds_job_summaries.list_summaries_for_user(user["id"])
    except Exception as exc:
        log.exception("could not read job request summaries from RDS for user %s", user["id"])
        raise HTTPException(503, "Job history is temporarily unavailable. Try again.") from exc
    return [_job_from_row(row, summaries.get(row["id"])) for row in rows]


# A download link for one of the user's jobs. On AWS this returns a short-lived presigned S3 GET URL instead.
@router.get("/jobs/{job_id}/download")
def get_download_link(job_id: UUID, file: DownloadFile, conn: Db, user: CurrentUser) -> DownloadLink:
    _user_job(conn, job_id, user)  # ownership check before handing out a link
    return DownloadLink(
        url=f"{API_PUBLIC_URL}/jobs/{job_id}/files/{file}",
        expires_at=db.utcnow() + timedelta(minutes=5),  # not enforced locally
    )


# Serves one of the user's output files as an attachment (stand-in for S3).
@router.get("/jobs/{job_id}/files/{file}")
def download_file(job_id: UUID, file: DownloadFile, conn: Db, user: CurrentUser) -> FileResponse:
    row = _user_job(conn, job_id, user)
    key = row["output_key"] if file == "video" else row["transcript_key"]
    if key and file == "srt":
        key = PurePath(key).with_suffix(".srt").as_posix()  # the worker writes it beside the JSON
    # Jobs from before SRT support have no .srt on disk.
    if row["status"] != "ready" or not key or not (STORAGE_DIR / key).is_file():
        raise HTTPException(404, "File not available.")
    stem = re.sub(r"[^A-Za-z0-9._ -]", "_", PurePath(row["file_name"]).stem)[:100] or "video"  # safe filename
    resolution = TranscodeSettings.model_validate_json(row["settings"]).resolution
    filename = {"video": f"{stem}_{resolution}.mp4", "transcript": f"{stem}_transcript.json",
                "srt": f"{stem}_{resolution}.srt"}[file]
    return FileResponse(STORAGE_DIR / key, filename=filename, content_disposition_type="attachment")
