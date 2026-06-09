"""
YouTube Video Editor API
=========================
Features: Download, Trim, Resolution Change, Auto Subtitle, Upload to Google Drive
Deploy on: Render.com (Free Tier)
"""

import os
import uuid
import asyncio
import subprocess
import json
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import yt_dlp
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ─── App Setup ────────────────────────────────────────────────
app = FastAPI(title="YouTube Video Editor API", version="1.0.0")

WORK_DIR = Path("/tmp/videos")
WORK_DIR.mkdir(exist_ok=True)

# ─── Request Models ───────────────────────────────────────────
class EditRequest(BaseModel):
    youtube_url: str
    trim_start: Optional[float] = None     # seconds, e.g. 5.0
    trim_end: Optional[float] = None       # seconds, e.g. 60.0
    resolution: Optional[str] = "720p"    # "480p", "720p", "1080p"
    auto_subtitle: Optional[bool] = False
    drive_folder_id: Optional[str] = None  # Google Drive folder ID

# ─── In-Memory Job Store ──────────────────────────────────────
jobs: dict[str, dict] = {}

# ─── Resolution Map ───────────────────────────────────────────
RESOLUTION_MAP = {
    "480p":  "854:480",
    "720p":  "1280:720",
    "1080p": "1920:1080",
}

# ─── YouTube URL Validator ────────────────────────────────────
def is_youtube_url(url: str) -> bool:
    return any(d in url for d in [
        "youtube.com/watch",
        "youtu.be/",
        "youtube.com/shorts",
        "m.youtube.com",
    ])

# ══════════════════════════════════════════════════════════════
#  STEP 1 — Download YouTube Video
# ══════════════════════════════════════════════════════════════
def download_youtube(url: str, output_path: Path) -> Path:
    """Download YouTube video using yt-dlp."""
    ydl_opts = {
        "outtmpl": str(output_path / "%(id)s.%(ext)s"),
        # Best quality MP4, max 1080p to save disk/time
        "format": "bestvideo[ext=mp4][height<=1080]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        # Bypass age-gate where possible
        "age_limit": 99,
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filename = ydl.prepare_filename(info)
        # yt-dlp may change extension after merge
        p = Path(filename)
        if not p.exists():
            # Look for any mp4 in dir
            candidates = list(output_path.glob("*.mp4"))
            if candidates:
                return candidates[0]
        return p

# ══════════════════════════════════════════════════════════════
#  STEP 2 — Trim Video
# ══════════════════════════════════════════════════════════════
def trim_video(input_path: Path, output_path: Path,
               start: float, end: float) -> Path:
    duration = end - start
    cmd = [
        "ffmpeg", "-y",
        "-ss", str(start),
        "-i", str(input_path),
        "-t", str(duration),
        "-c", "copy",
        str(output_path)
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"FFmpeg trim: {r.stderr[-300:]}")
    return output_path

# ══════════════════════════════════════════════════════════════
#  STEP 3 — Change Resolution
# ══════════════════════════════════════════════════════════════
def change_resolution(input_path: Path, output_path: Path,
                       resolution: str) -> Path:
    scale = RESOLUTION_MAP.get(resolution, "1280:720")
    cmd = [
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-vf", f"scale={scale}:force_original_aspect_ratio=decrease,"
               f"pad={scale}:(ow-iw)/2:(oh-ih)/2",
        "-c:a", "copy",
        str(output_path)
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"FFmpeg resolution: {r.stderr[-300:]}")
    return output_path

# ══════════════════════════════════════════════════════════════
#  STEP 4 — Auto Subtitle (Whisper)
# ══════════════════════════════════════════════════════════════
def add_subtitles(input_path: Path, output_path: Path,
                  job_dir: Path) -> Path:
    whisper_cmd = [
        "whisper", str(input_path),
        "--model", "base",
        "--output_format", "srt",
        "--output_dir", str(job_dir),
        "--language", "auto",
        "--task", "transcribe",
    ]
    r = subprocess.run(whisper_cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"Whisper: {r.stderr[-300:]}")

    srt_files = list(job_dir.glob("*.srt"))
    if not srt_files:
        raise RuntimeError("Whisper SRT file မတွေ့ပါ")
    srt_path = srt_files[0]

    cmd = [
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-vf", f"subtitles={str(srt_path)}:force_style="
               "'FontSize=18,FontName=Arial,PrimaryColour=&Hffffff,"
               "OutlineColour=&H000000,Outline=2,Bold=1'",
        "-c:a", "copy",
        str(output_path)
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"FFmpeg subtitle burn: {r.stderr[-300:]}")
    return output_path

# ══════════════════════════════════════════════════════════════
#  STEP 5 — Upload to Google Drive
# ══════════════════════════════════════════════════════════════
def upload_to_drive(file_path: Path, folder_id: Optional[str] = None) -> str:
    creds_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not creds_json:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON env var မရှိပါ")

    creds = service_account.Credentials.from_service_account_info(
        json.loads(creds_json),
        scopes=["https://www.googleapis.com/auth/drive.file"]
    )
    service = build("drive", "v3", credentials=creds)

    meta = {"name": file_path.name}
    if folder_id:
        meta["parents"] = [folder_id]

    media = MediaFileUpload(str(file_path), mimetype="video/mp4", resumable=True)
    uploaded = service.files().create(
        body=meta, media_body=media, fields="id,webViewLink"
    ).execute()

    service.permissions().create(
        fileId=uploaded["id"],
        body={"type": "anyone", "role": "reader"},
    ).execute()

    return uploaded.get(
        "webViewLink",
        f"https://drive.google.com/file/d/{uploaded['id']}/view"
    )

# ══════════════════════════════════════════════════════════════
#  MAIN PIPELINE
# ══════════════════════════════════════════════════════════════
async def process_video(job_id: str, req: EditRequest):
    job_dir = WORK_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    def update(status, message, drive_url=None):
        jobs[job_id] = {
            "job_id": job_id,
            "status": status,
            "message": message,
            "drive_url": drive_url,
        }

    try:
        # 1. Download
        update("processing", "⬇️  YouTube Video ဒေါင်းနေပါတယ်...")
        video_path = await asyncio.to_thread(
            download_youtube, req.youtube_url, job_dir
        )
        current = video_path

        # 2. Trim
        if req.trim_start is not None and req.trim_end is not None:
            update("processing", "✂️  Video ဖြတ်နေပါတယ်...")
            trimmed = job_dir / "trimmed.mp4"
            current = await asyncio.to_thread(
                trim_video, current, trimmed, req.trim_start, req.trim_end
            )

        # 3. Resolution
        if req.resolution:
            update("processing", f"📐 {req.resolution} Resolution ချိန်းနေပါတယ်...")
            resized = job_dir / "resized.mp4"
            current = await asyncio.to_thread(
                change_resolution, current, resized, req.resolution
            )

        # 4. Auto Subtitle
        if req.auto_subtitle:
            update("processing", "💬 Subtitle ထည့်နေပါတယ် (1-3 မိနစ်ကြာနိုင်)...")
            subtitled = job_dir / "subtitled.mp4"
            current = await asyncio.to_thread(
                add_subtitles, current, subtitled, job_dir
            )

        # 5. Upload
        update("processing", "☁️  Google Drive သို့ Upload လုပ်နေပါတယ်...")
        drive_url = await asyncio.to_thread(
            upload_to_drive, current, req.drive_folder_id
        )

        update("done", "✅ အပြီးသတ်ပြီ!", drive_url)

    except Exception as e:
        update("error", f"❌ Error: {str(e)}")

    finally:
        import shutil
        shutil.rmtree(job_dir, ignore_errors=True)

# ══════════════════════════════════════════════════════════════
#  API ENDPOINTS
# ══════════════════════════════════════════════════════════════

@app.get("/")
def health_check():
    return {"status": "running", "service": "YouTube Video Editor API"}


@app.post("/edit")
async def start_edit(req: EditRequest, background_tasks: BackgroundTasks):
    """
    Submit a YouTube video editing job.

    Example payload:
    {
        "youtube_url": "https://www.youtube.com/watch?v=xxxx",
        "trim_start": 10,
        "trim_end": 60,
        "resolution": "720p",
        "auto_subtitle": true,
        "drive_folder_id": "your_folder_id"
    }
    """
    if not is_youtube_url(req.youtube_url):
        raise HTTPException(
            status_code=400,
            detail="YouTube URL မဟုတ်ပါ။ youtube.com သို့မဟုတ် youtu.be link ပေးပါ"
        )

    job_id = str(uuid.uuid4())[:8]
    jobs[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "message": "Job စဉ်းစားနေပါတယ်...",
        "drive_url": None,
    }
    background_tasks.add_task(process_video, job_id, req)
    return {
        "job_id": job_id,
        "message": "Job စတင်ပြီ!",
        "check_status": f"/status/{job_id}"
    }


@app.get("/status/{job_id}")
def get_status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job မတွေ့ပါ")
    return jobs[job_id]


@app.get("/jobs")
def list_jobs():
    return {"total": len(jobs), "recent": list(jobs.values())[-20:]}
