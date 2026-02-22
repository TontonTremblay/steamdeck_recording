#!/usr/bin/env python3
"""Local web UI server for managing Steam Deck recordings."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

import convert_valve_video
from stitch_cairn_recordings import (
    Recording,
    USERDATA_ROOT,
    concat_final,
    discover_recording_dirs,
    human_size,
    load_game_names,
    build_recording,
)

DEFAULT_OUTPUT_PATH = Path.home() / "Videos" / "steamdeck_compilation.mp4"
PREVIEW_CACHE_DIR = Path.home() / ".cache" / "steamdeck_web_previews"
PREVIEW_CACHE_DIR.mkdir(parents=True, exist_ok=True)
THUMBNAIL_SUFFIX = ".jpg"

app = Flask(__name__, static_folder="web", static_url_path="")
CORS(app)
app.config["JSON_SORT_KEYS"] = False


@dataclass
class Job:
    id: str
    type: str
    status: str = "pending"
    logs: List[Dict[str, str]] = field(default_factory=list)
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class JobManager:
    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.Lock()

    def create(self, job_type: str) -> Job:
        job = Job(id=str(uuid.uuid4()), type=job_type)
        with self._lock:
            self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> List[Job]:
        with self._lock:
            return list(self._jobs.values())

    def add_log(self, job_id: str, message: str) -> None:
        entry = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "message": message,
        }
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.logs.append(entry)

    def set_status(
        self,
        job_id: str,
        status: str,
        *,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.status = status
            if result is not None:
                job.result = result
            if error is not None:
                job.error = error


job_manager = JobManager()
_preview_locks: Dict[str, threading.Lock] = {}
_preview_global_lock = threading.Lock()


def _preview_cache_paths(rec_path: Path) -> tuple[str, Path, Path]:
    key = hashlib.sha1(str(rec_path).encode("utf-8")).hexdigest()
    video_path = PREVIEW_CACHE_DIR / f"{key}.mp4"
    thumb_path = PREVIEW_CACHE_DIR / f"{key}{THUMBNAIL_SUFFIX}"
    return key, video_path, thumb_path


def serialize_recording(rec: Recording) -> Dict[str, Any]:
    return {
        "path": str(rec.path),
        "folderName": rec.path.name,
        "appId": rec.app_id,
        "gameName": rec.game_name,
        "recordingType": rec.rec_type,
        "startTime": rec.start_time.isoformat(),
        "durationSeconds": rec.duration_seconds,
        "durationLabel": rec.duration_str(),
        "sizeBytes": rec.size_bytes,
        "sizeLabel": human_size(rec.size_bytes),
        "chunkCount": rec.chunk_count,
        "chunkDuration": rec.chunk_duration,
    }


def _get_preview_lock(key: str) -> threading.Lock:
    with _preview_global_lock:
        lock = _preview_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _preview_locks[key] = lock
        return lock


def trim_segment(input_path: Path, output_path: Path, start_offset: float, end_offset: Optional[float]) -> None:
    cmd = ["ffmpeg", "-y", "-i", str(input_path)]
    if start_offset > 0:
        cmd += ["-ss", f"{start_offset:.3f}"]
    if end_offset is not None:
        duration = max(end_offset - start_offset, 0.0)
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-c", "copy", str(output_path)]
    subprocess.run(cmd, check=True)


def ensure_ffmpeg() -> None:
    from shutil import which

    if which("ffmpeg"):
        return
    raise RuntimeError("ffmpeg is required but was not found on PATH")


def _ensure_thumbnail(preview_path: Path, thumbnail_path: Path) -> Optional[Path]:
    if thumbnail_path.exists():
        return thumbnail_path
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(preview_path),
        "-vf",
        "scale='min(640,iw)':-2",
        "-frames:v",
        "1",
        str(thumbnail_path),
    ]
    try:
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError as err:
        print(f"[preview] Failed to build thumbnail for {preview_path}: {err}")
        if thumbnail_path.exists():
            thumbnail_path.unlink(missing_ok=True)
        return None
    return thumbnail_path if thumbnail_path.exists() else None


def ensure_preview_video(
    rec_path: Path,
    duration_limit: float = 30.0,
    *,
    include_thumbnail: bool = False,
) -> tuple[Path, Optional[Path]]:
    if not rec_path.exists() or not rec_path.is_dir():
        raise FileNotFoundError(f"Recording folder not found: {rec_path}")
    ensure_ffmpeg()
    key, preview_path, thumbnail_path = _preview_cache_paths(rec_path)
    lock = _get_preview_lock(key)
    with lock:
        if preview_path.exists():
            thumb = _ensure_thumbnail(preview_path, thumbnail_path) if include_thumbnail else None
            return preview_path, thumb
        temp_dir = Path(tempfile.mkdtemp(prefix="preview_gen_"))
        raw_mp4 = temp_dir / "raw.mp4"
        thumb: Optional[Path] = None
        try:
            convert_valve_video.decode_video(str(rec_path), str(raw_mp4))
            target = raw_mp4
            if duration_limit and duration_limit > 0:
                trimmed = temp_dir / "trimmed.mp4"
                trim_segment(raw_mp4, trimmed, 0.0, duration_limit)
                target = trimmed
            shutil.move(str(target), preview_path)
            if include_thumbnail:
                thumb = _ensure_thumbnail(preview_path, thumbnail_path)
            return preview_path, thumb
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _is_within_path(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def clear_preview_cache(rec_path: Path) -> None:
    _, preview_path, thumbnail_path = _preview_cache_paths(rec_path)
    preview_path.unlink(missing_ok=True)
    thumbnail_path.unlink(missing_ok=True)


def process_recordings_job(job_id: str, payload: Dict[str, Any]) -> None:
    job_manager.set_status(job_id, "running")
    try:
        ensure_ffmpeg()
    except Exception as exc:  # pylint: disable=broad-except
        job_manager.set_status(job_id, "failed", error=str(exc))
        return
    recordings_payload = payload.get("recordings") or []
    if not recordings_payload:
        job_manager.set_status(job_id, "failed", error="No recordings were provided")
        return
    output_path = Path(payload.get("outputPath") or DEFAULT_OUTPUT_PATH).expanduser()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="steamdeck_web_"))
    segments: List[Path] = []
    try:
        total = len(recordings_payload)
        for index, rec in enumerate(recordings_payload, start=1):
            rec_path = Path(rec["path"]).expanduser()
            if not rec_path.exists():
                raise FileNotFoundError(f"Recording folder not found: {rec_path}")
            start_offset = float(rec.get("startOffset", 0) or 0)
            end_offset = rec.get("endOffset")
            end_offset = float(end_offset) if end_offset is not None else None
            if end_offset is not None and end_offset <= start_offset:
                raise ValueError(
                    f"End offset must be greater than start offset for {rec_path.name}"
                )
            job_manager.add_log(
                job_id,
                f"[{index}/{total}] Decoding DASH segments from {rec_path}",
            )
            raw_mp4 = temp_dir / f"{rec_path.name}.mp4"
            convert_valve_video.decode_video(str(rec_path), str(raw_mp4))
            trimmed_target = raw_mp4
            if start_offset > 0 or end_offset is not None:
                trimmed_target = temp_dir / f"{rec_path.name}_trimmed.mp4"
                job_manager.add_log(
                    job_id,
                    f"Trimming {rec_path.name}: start={start_offset}s end={end_offset if end_offset is not None else 'end'}",
                )
                trim_segment(raw_mp4, trimmed_target, start_offset, end_offset)
            segments.append(trimmed_target)
            if trimmed_target != raw_mp4 and raw_mp4.exists():
                raw_mp4.unlink()
        job_manager.add_log(job_id, "Concatenating segments with ffmpeg")
        concat_final(segments, output_path)
        job_manager.add_log(job_id, f"Created video at {output_path}")
        job_manager.set_status(job_id, "completed", result={"outputPath": str(output_path)})
    except Exception as exc:  # pylint: disable=broad-except
        job_manager.add_log(job_id, f"Error: {exc}")
        job_manager.set_status(job_id, "failed", error=str(exc))
    finally:
        if payload.get("keepTemporary"):
            job_manager.add_log(job_id, f"Temporary files kept in {temp_dir}")
        else:
            shutil.rmtree(temp_dir, ignore_errors=True)



@app.route("/api/recordings")
def api_recordings() -> Any:
    include_clips_requested = request.args.get("includeClips", "false").lower() == "true"
    game_query = request.args.get("gameName", "").strip()
    app_ids = request.args.getlist("appId") or None
    userdata_root = Path(request.args.get("userdata", USERDATA_ROOT)).expanduser()

    directories = discover_recording_dirs(userdata_root, include_clips=include_clips_requested)
    include_clips_effective = include_clips_requested
    if not directories and not include_clips_requested:
        directories = discover_recording_dirs(userdata_root, include_clips=True)
        include_clips_effective = True

    game_names = load_game_names()
    recordings: List[Recording] = []
    for folder in directories:
        rec = build_recording(folder, game_names)
        if rec:
            recordings.append(rec)
    if game_query:
        lowered = game_query.lower()
        recordings = [rec for rec in recordings if lowered in rec.game_name.lower()]
    if app_ids:
        app_set = set(app_ids)
        recordings = [rec for rec in recordings if rec.app_id in app_set]
    recordings.sort(key=lambda r: r.start_time)
    total_duration = sum(rec.duration_seconds for rec in recordings)
    return jsonify(
        {
            "count": len(recordings),
            "totalDuration": total_duration,
            "recordings": [serialize_recording(rec) for rec in recordings],
            "includeClips": include_clips_effective,
            "userdata": str(userdata_root),
        }
    )


@app.route("/api/preview", methods=["POST"])
def api_preview() -> Any:
    payload = request.get_json(force=True)
    rec_path_value = payload.get("path")
    if not rec_path_value:
        return jsonify({"error": "Recording path is required"}), 400
    rec_path = Path(rec_path_value).expanduser()
    duration = float(payload.get("duration", 30) or 30)
    duration = max(1.0, min(duration, 120.0))
    try:
        preview_path, thumbnail_path = ensure_preview_video(rec_path, duration, include_thumbnail=True)
    except FileNotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:  # pylint: disable=broad-except
        return jsonify({"error": str(exc)}), 500
    payload = {
        "url": f"/previews/{preview_path.name}",
        "path": str(preview_path),
    }
    if thumbnail_path and thumbnail_path.exists():
        payload["thumbnailUrl"] = f"/previews/{thumbnail_path.name}"
    return jsonify(payload)


@app.route("/api/process", methods=["POST"])
def api_process() -> Any:
    payload = request.get_json(force=True)
    job = job_manager.create("process")
    thread = threading.Thread(target=process_recordings_job, args=(job.id, payload), daemon=True)
    thread.start()
    return jsonify({"jobId": job.id})


@app.route("/api/delete", methods=["POST"])
def api_delete() -> Any:
    payload = request.get_json(force=True)
    raw_paths = payload.get("paths")
    if not raw_paths:
        single = payload.get("path")
        raw_paths = [single] if single else []
    if not raw_paths:
        return jsonify({"error": "No recording paths provided"}), 400
    userdata_root = Path(payload.get("userdata", USERDATA_ROOT)).expanduser().resolve()
    results = {"deleted": [], "failed": []}
    for raw in raw_paths:
        if not raw:
            continue
        rec_path = Path(raw).expanduser()
        try:
            rec_real = rec_path.resolve()
        except FileNotFoundError:
            results["failed"].append({"path": raw, "error": "Path not found"})
            continue
        if not _is_within_path(rec_real, userdata_root):
            results["failed"].append({"path": raw, "error": "Path is outside the userdata root"})
            continue
        if not rec_real.exists() or not rec_real.is_dir():
            results["failed"].append({"path": raw, "error": "Recording folder not found"})
            continue
        if not (rec_real / "session.mpd").exists():
            results["failed"].append({"path": raw, "error": "Folder does not appear to be a Valve recording"})
            continue
        try:
            shutil.rmtree(rec_real)
            clear_preview_cache(rec_real)
            results["deleted"].append(str(rec_real))
        except Exception as exc:  # pylint: disable=broad-except
            results["failed"].append({"path": raw, "error": str(exc)})
    status_code = 200 if not results["failed"] else 207
    return jsonify(results), status_code


@app.route("/api/jobs/<job_id>")
def api_job(job_id: str) -> Any:
    job = job_manager.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    return jsonify(
        {
            "id": job.id,
            "type": job.type,
            "status": job.status,
            "logs": job.logs,
            "result": job.result,
            "error": job.error,
        }
    )


@app.route("/api/jobs")
def api_jobs() -> Any:
    jobs = [
        {
            "id": job.id,
            "type": job.type,
            "status": job.status,
            "result": job.result,
            "error": job.error,
            "logs": job.logs,
        }
        for job in job_manager.list_jobs()
    ]
    return jsonify({"jobs": jobs})


@app.route("/api/config")
def api_config() -> Any:
    return jsonify(
        {
            "defaultOutputPath": str(DEFAULT_OUTPUT_PATH),
            "defaultUserdata": str(USERDATA_ROOT),
        }
    )


@app.route("/previews/<path:filename>")
def preview_file(filename: str):  # type: ignore[override]
    return send_from_directory(PREVIEW_CACHE_DIR, filename, conditional=True)


@app.route("/")
def index() -> Any:
    return app.send_static_file("index.html")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000, debug=True)
