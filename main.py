"""KneeSync prototype API.

Storage: memory (local demo) or Firestore (Cloud Run). This is a teaching
prototype, not a clinical-grade or medically validated activity classifier.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone, timedelta
from functools import wraps
from contextlib import asynccontextmanager
import asyncio
import logging
from io import StringIO
import math
import os
from pathlib import Path
import re
from statistics import mean, median, pstdev
from typing import Literal
from threading import RLock
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field, field_validator, model_validator

TRIAL_TIMEOUT_S = float(os.getenv("TRIAL_TIMEOUT_S", "3"))
if not math.isfinite(TRIAL_TIMEOUT_S) or TRIAL_TIMEOUT_S <= 0:
    raise RuntimeError("TRIAL_TIMEOUT_S must be positive and finite")

@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(timeout_watchdog())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

app = FastAPI(title="KneeSync Activity Monitor", version="0.3", lifespan=lifespan)

STORAGE_MODE = os.getenv("STORAGE_MODE", "memory").lower()
if STORAGE_MODE not in {"memory", "firestore"}:
    raise RuntimeError("STORAGE_MODE must be 'memory' or 'firestore'")

lock = RLock()
messages_mem: list[dict] = []
summaries_mem: dict[str, dict] = {}
cloud_summaries_mem: dict[str, dict] = {}
trials_mem: dict[str, dict] = {}
chunks_mem: dict[str, dict[int, dict]] = {}
controls_mem: dict[str, dict] = {}
# Local, per-process command cache for rapid command checks during bench tests.
# In Firestore mode, deploy ONE Cloud Run instance and ONE Uvicorn worker: the
# dashboard and ESP32 must see the same cache to avoid Firestore reads per poll.
controls_cache: dict[str, dict] = {}
active_deadlines: dict[str, datetime] = {}
ACTIVE_STATES = {"queued", "recording", "uploading"}

if STORAGE_MODE == "firestore":
    from google.cloud import firestore

    # A named database must be selected explicitly; omitting the setting
    # targets Firestore's conventional (default) database.
    db = firestore.Client(database=os.getenv("FIRESTORE_DATABASE", "(default)"))
else:
    db = None

DEVICE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SEQUENCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,90}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def valid_device(device: str) -> str:
    if not DEVICE_PATTERN.fullmatch(device):
        raise HTTPException(status_code=422, detail="Device must be 1-40 letters/numbers/_/-")
    return device


class DeviceMessage(BaseModel):
    device: str
    message: str = Field(min_length=1, max_length=2000)

    @field_validator("device")
    @classmethod
    def check_device(cls, value):
        return valid_device(value)


class TrialStart(BaseModel):
    profile: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,40}$")
    mode: Literal["calibration", "monitor"] = "calibration"
    device: str
    label: str
    duration_s: int = Field(default=10, ge=2, le=30)

    @field_validator("device")
    @classmethod
    def check_device(cls, value):
        return valid_device(value)

    @field_validator("label")
    @classmethod
    def check_label(cls, value):
        allowed = {"standing", "walking", "stairs_up", "stairs_down", "other"}
        if value not in allowed:
            raise ValueError(f"label must be one of {', '.join(sorted(allowed))}")
        return value


class ImuSample(BaseModel):
    t_ms: int = Field(ge=0, le=30000)
    ax: float
    ay: float
    az: float
    gx: float
    gy: float
    gz: float

    @model_validator(mode="after")
    def finite_values(self):
        for key in ("ax", "ay", "az", "gx", "gy", "gz"):
            if not math.isfinite(getattr(self, key)):
                raise ValueError("IMU values must be finite")
        return self


class ChunkUpload(BaseModel):
    device: str
    chunk_index: int = Field(ge=0, le=60)
    samples: list[ImuSample] = Field(min_length=1, max_length=50)

    @field_validator("device")
    @classmethod
    def check_device(cls, value):
        return valid_device(value)

    @model_validator(mode="after")
    def timestamps_increasing(self):
        times = [s.t_ms for s in self.samples]
        if times != sorted(set(times)):
            raise ValueError("t_ms must increase strictly within a chunk")
        return self


class TrialDeviceAction(BaseModel):
    device: str

    @field_validator("device")
    @classmethod
    def check_device(cls, value):
        return valid_device(value)


class TrialCompleted(TrialDeviceAction):
    sample_count: int = Field(ge=0, le=1500)


class TrialFailure(TrialDeviceAction):
    reason: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


class ActivitySummary(BaseModel):
    device: str
    sequence_id: str
    activity: str
    started_at: datetime
    duration_s: float = Field(gt=0, le=3600)
    cadence_spm: float | None = Field(default=None, ge=0, le=300)

    @field_validator("device")
    @classmethod
    def check_device(cls, value):
        return valid_device(value)

    @field_validator("sequence_id")
    @classmethod
    def check_sequence(cls, value):
        if not SEQUENCE_PATTERN.fullmatch(value):
            raise ValueError("sequence_id must use letters/numbers/_/-")
        return value

    @field_validator("activity")
    @classmethod
    def check_activity(cls, value):
        if value not in {"standing", "walking", "stairs", "unknown"}:
            raise ValueError("activity must be standing, walking, stairs, or unknown")
        return value

    @field_validator("started_at")
    @classmethod
    def check_timestamp(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("started_at must include a timezone offset")
        return value


def trial_ref(trial_id: str):
    return db.collection("calibration_trials").document(trial_id)


def read_trial(trial_id: str) -> dict:
    if db is not None:
        snap = trial_ref(trial_id).get()
        record = snap.to_dict() if snap.exists else None
    else:
        with lock:
            record = trials_mem.get(trial_id)
            record = dict(record) if record else None
    if record is None:
        raise HTTPException(status_code=404, detail="Trial not found")
    return record


def save_trial(trial_id: str, changes: dict):
    if db is not None:
        trial_ref(trial_id).update(changes)
    else:
        with lock:
            trials_mem[trial_id].update(changes)


def get_control(device: str) -> dict:
    if db is not None:
        # The ESP32 may check several times a second. Do not turn every
        # check into a billed Firestore document read. Cache is populated on
        # the first check and updated whenever this API writes a command.
        # This prototype assumes a single Cloud Run instance / worker.
        with lock:
            if device in controls_cache:
                return dict(controls_cache[device])
        snap = db.collection("devices").document(device).get()
        result = snap.to_dict() if snap.exists else {}
        with lock:
            # Another thread may have written a new command while the first
            # Firestore read was in flight. Do not overwrite it with stale data.
            if device not in controls_cache:
                controls_cache[device] = dict(result)
            return dict(controls_cache[device])
    with lock:
        return dict(controls_mem.get(device, {}))


def set_control(device: str, control: dict):
    if db is not None:
        db.collection("devices").document(device).set(control)
        with lock:
            controls_cache[device] = dict(control)
    else:
        with lock:
            controls_mem[device] = dict(control)


def clear_control_if_matches(device: str, trial_id: str):
    # Ignore stale completions from older trials. This avoids wiping a new command.
    control = get_control(device)
    if control.get("trial_id") == trial_id:
        set_control(device, {"action": "idle", "updated_at": utcnow()})


def serialized(fn):
    # All state transitions use the same reentrant lock in this one-worker demo.
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with lock:
            return fn(*args, **kwargs)
    return wrapped


def check_timeout(record: dict) -> dict:
    """Expire at the next request or watchdog tick; retain partial data for review."""
    tid = record["id"]
    if record["status"] not in ACTIVE_STATES:
        active_deadlines.pop(tid, None)
        return record
    last = record.get("last_progress_at") or record.get("started_at") or record.get("created_at")
    if last is None:
        last = utcnow()
        save_trial(tid, {"last_progress_at": last})
    deadline = last + timedelta(seconds=TRIAL_TIMEOUT_S)
    active_deadlines[tid] = deadline
    if utcnow() < deadline:
        return record
    reason = {"queued": "command_timeout", "recording": "first_chunk_timeout", "uploading": "upload_timeout"}[record["status"]]
    changes = {"status": "failed", "failure_reason": reason, "failed_at": utcnow()}
    save_trial(tid, changes)
    active_deadlines.pop(tid, None)
    clear_control_if_matches(record["device"], tid)
    return {**record, **changes}


@serialized
def fetch_trial(trial_id: str) -> dict:
    return check_timeout(read_trial(trial_id))


def check_device_trial(trial_id: str, device: str) -> dict:
    trial = read_trial(trial_id)
    if trial["device"] != device:
        raise HTTPException(403, "Device mismatch")
    trial = check_timeout(trial)
    if trial["status"] in {"failed", "cancelled"}:
        # Explicit terminal response lets firmware discard a stale local upload.
        clear_control_if_matches(device, trial_id)
        raise HTTPException(410, trial.get("failure_reason", trial["status"]))
    return trial


def mark_progress(tid: str, changes: dict):
    now = utcnow()
    save_trial(tid, {**changes, "last_progress_at": now})
    active_deadlines[tid] = now + timedelta(seconds=TRIAL_TIMEOUT_S)


@serialized
def sweep_due_trials():
    now = utcnow()
    for tid, deadline in list(active_deadlines.items()):
        if deadline <= now:
            try:
                fetch_trial(tid)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                active_deadlines.pop(tid, None)


async def timeout_watchdog():
    while True:
        await asyncio.sleep(0.25)
        try:
            await asyncio.to_thread(sweep_due_trials)
        except Exception:
            logging.exception("KneeSync timeout watchdog failed; will retry")


def serializable_trial(record: dict) -> dict:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in record.items()}


@app.get("/")
def health():
    return {"status": "online", "service": "KneeSync API", "trial_timeout_s": TRIAL_TIMEOUT_S}


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard():
    path = Path(__file__).resolve().parent / "static" / "index.html"
    return HTMLResponse(path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.post("/api/test")
def receive_legacy_message(data: DeviceMessage):
    received_at = utcnow()
    record = {"device": data.device, "message": data.message, "received_at": received_at}
    if db is not None:
        db.collection("device_messages").add(record)
    else:
        with lock:
            messages_mem.insert(0, record)
            del messages_mem[200:]
    return {"status": "success", "received": data.model_dump(), "timestamp": received_at.isoformat()}


@app.get("/api/messages")
def get_messages(
    limit: int = Query(default=50, ge=1, le=100),
    after: datetime | None = Query(default=None),
):
    if after is not None and after.tzinfo is None:
        raise HTTPException(status_code=422, detail="after must include timezone")
    if db is not None:
        query = db.collection("device_messages")
        if after:
            from google.cloud.firestore_v1.base_query import FieldFilter
            query = query.where(filter=FieldFilter("received_at", ">", after))
        docs = query.order_by("received_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
        records = [doc.to_dict() for doc in docs]
    else:
        with lock:
            records = [r for r in messages_mem if after is None or r["received_at"] > after][:limit]
    return {"messages": [{**r, "received_at": r["received_at"].isoformat()} for r in records]}


@app.post("/api/summaries")
def post_summary(summary: ActivitySummary):
    """Send ON-DEVICE predictions only; calibration labels go into trials."""
    record = {**summary.model_dump(), "received_at": utcnow()}
    record_id = f"{summary.device}__{summary.sequence_id}"  # Idempotent Wi-Fi retry.
    if db is not None:
        db.collection("activity_summaries").document(record_id).set(record)
    else:
        with lock:
            summaries_mem[record_id] = record
    return {"status": "saved", "id": record_id}


@app.get("/api/summaries")
def get_summaries(
    limit: int = Query(default=30, ge=1, le=100),
    after: datetime | None = Query(default=None),
):
    if after is not None and after.tzinfo is None:
        raise HTTPException(status_code=422, detail="after must include timezone")
    if db is not None:
        query = db.collection("activity_summaries")
        if after:
            from google.cloud.firestore_v1.base_query import FieldFilter
            query = query.where(filter=FieldFilter("received_at", ">", after))
        docs = query.order_by("received_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
        records = [doc.to_dict() for doc in docs]
    else:
        with lock:
            records = sorted(
                (r for r in summaries_mem.values() if after is None or r["received_at"] > after),
                key=lambda r: r["received_at"], reverse=True
            )[:limit]
    return {"summaries": [serializable_trial(r) for r in records]}


@app.post("/api/trials")
def start_trial(payload: TrialStart):
    """Queue recording. The ESP32 starts the REAL timer when it acknowledges."""
    with lock:  # For production, use a Firestore transaction for cross-instance atomicity.
        previous = get_control(payload.device)
        if previous.get("action") == "record":
            prior_id = previous.get("trial_id")
            if prior_id:
                try:
                    prior = fetch_trial(prior_id)
                except HTTPException as exc:
                    if exc.status_code != 404:
                        raise
                    prior = {"status": "failed"}
                    clear_control_if_matches(payload.device, prior_id)
                if prior["status"] in {"queued", "recording", "uploading"}:
                    raise HTTPException(status_code=409, detail="Device already has an active trial")
        model = None
        if payload.mode == "monitor":
            if not payload.profile or payload.label != "other":
                raise HTTPException(422, "Monitoring requires a profile and an unlabeled trial.")
            model = get_model(payload.device, payload.profile)
            if not model:
                raise HTTPException(409, "Train this profile first.")
        trial_id = uuid4().hex
        record = {
            "id": trial_id,
            "profile": payload.profile, "mode": payload.mode, "model": model,
            "device": payload.device,
            "label": payload.label,
            "duration_s": payload.duration_s,
            "sample_rate_hz": 50,
            "status": "queued",
            "created_at": utcnow(),
            "last_progress_at": utcnow(),
            "started_at": None,
            "completed_at": None,
            "sample_count": 0,
        }
        if db is not None:
            trial_ref(trial_id).set(record)
        else:
            trials_mem[trial_id] = record
            chunks_mem[trial_id] = {}
        set_control(payload.device, {
            "action": "record", "trial_id": trial_id,
            "label": payload.label, "duration_s": payload.duration_s,
            "updated_at": utcnow(),
        })
        active_deadlines[trial_id] = record["last_progress_at"] + timedelta(seconds=TRIAL_TIMEOUT_S)
    return serializable_trial(record)


@app.get("/api/device/command")
@serialized
def device_command(device: str):
    valid_device(device)
    cmd = get_control(device)
    if cmd.get("action") != "record":
        return {"action": "idle"}
    try:
        trial = fetch_trial(cmd["trial_id"])
    except HTTPException:
        clear_control_if_matches(device, cmd["trial_id"])
        return {"action": "idle"}
    if trial["status"] not in ACTIVE_STATES:
        clear_control_if_matches(device, trial["id"])
    if trial["status"] != "queued":
        return {"action": "idle"}
    return {
        "action": "record", "trial_id": trial["id"], "label": trial["label"],
        "duration_s": trial["duration_s"], "sample_rate_hz": 50,
    }


@app.get("/api/device/command.txt", response_class=PlainTextResponse,)
def device_command_text(device: str):
    """Minimal plaintext command for ESP32 Wire-only sketches (no ArduinoJson).

    Examples: IDLE\n, RECORD <32-char-id> 10\n.
    Device ID and trial values are validated/constructed by the server.
    """
    command = device_command(device)
    if command["action"] != "record":
        return "IDLE\n"
    return f"RECORD {command['trial_id']} {command['duration_s']}\n"


@app.post("/api/trials/{trial_id}/begin")
@serialized
def device_begin_trial(trial_id: str, body: TrialDeviceAction):
    trial = check_device_trial(trial_id, body.device)
    if trial["status"] not in {"queued", "recording"}:
        raise HTTPException(status_code=409, detail="Trial is not pending")
    if trial["status"] == "queued":
        mark_progress(trial_id, {"status": "recording", "started_at": utcnow()})
    return {"status": "recording"}


@app.post("/api/trials/{trial_id}/chunks")
@serialized
def upload_chunk(trial_id: str, payload: ChunkUpload):
    trial = check_device_trial(trial_id, payload.device)
    if trial["status"] not in {"recording", "uploading", "completed"}:
        raise HTTPException(status_code=409, detail="Trial is not accepting samples")
    if payload.samples[-1].t_ms > trial["duration_s"] * 1000 + 250:
        raise HTTPException(status_code=422, detail="Sample exceeds trial duration")
    record = {
        "chunk_index": payload.chunk_index,
        "samples": [s.model_dump() for s in payload.samples],
    }
    if trial["status"] == "completed":
        if db is not None:
            existing = trial_ref(trial_id).collection("chunks").document(f"{payload.chunk_index:04d}").get().to_dict()
        else:
            with lock:
                existing = chunks_mem.get(trial_id, {}).get(payload.chunk_index)
        if existing != record:
            raise HTTPException(409, "Completed trial cannot be modified")
        return {"status": "saved", "chunk_index": payload.chunk_index}

    # Deterministic chunk ID makes replay after Wi-Fi failure idempotent.
    if db is not None:
        trial_ref(trial_id).collection("chunks").document(f"{payload.chunk_index:04d}").set(record)
    else:
        with lock:
            chunks_mem[trial_id][payload.chunk_index] = record
    mark_progress(trial_id, {"status": "uploading"})
    return {"status": "saved", "chunk_index": payload.chunk_index}


@app.post("/api/trials/{trial_id}/complete")
@serialized
def device_complete_trial(trial_id: str, payload: TrialCompleted):
    trial = check_device_trial(trial_id, payload.device)
    if trial["status"] not in {"recording", "uploading", "completed"}:
        raise HTTPException(status_code=409, detail="Trial never started")
    # Verify actual stored sample count rather than trusting client count.
    rows = load_samples(trial_id)
    expected = trial["duration_s"] * trial["sample_rate_hz"]
    if len(rows) != payload.sample_count or len(rows) != expected:
        raise HTTPException(
            status_code=409,
            detail=f"Uploaded {len(rows)} samples; client reported {payload.sample_count}; expected {expected}",
        )
    if any(rows[i]["t_ms"] >= rows[i + 1]["t_ms"] for i in range(len(rows) - 1)):
        raise HTTPException(status_code=409, detail="Sample times are missing, duplicated, or out of order")
    with lock:
        if trial["status"] not in {"recording", "uploading", "completed"}:
            raise HTTPException(409, "Trial is no longer active")
        if trial["status"] != "completed" or (trial.get("mode") == "monitor" and not trial.get("recognition")):
            completed_at = trial.get("completed_at") or utcnow()
            changes = {"status": "completed", "completed_at": completed_at, "sample_count": len(rows)}
            if trial.get("mode") == "monitor" and trial.get("model"):
                result = recognition(trial, rows)
                changes["recognition"] = result
                summary = {"id": trial_id, "device": trial["device"], "profile": trial["profile"],
                           "started_at": trial.get("started_at"), "received_at": completed_at,
                           "duration_s": trial["duration_s"], "durations": result["durations"],
                           "last_activity": result["activity"], "source": "cloud_classifier"}
                if db is not None:
                    batch = db.batch()
                    batch.update(trial_ref(trial_id), changes)
                    batch.set(db.collection("cloud_activity_summaries").document(trial_id), summary)
                    batch.commit()
                else:
                    trials_mem[trial_id].update(changes)
                    cloud_summaries_mem[trial_id] = summary
            else:
                save_trial(trial_id, changes)
        active_deadlines.pop(trial_id, None)
        clear_control_if_matches(payload.device, trial_id)
    return {"status": "completed", "sample_count": len(rows)}


@app.post("/api/trials/{trial_id}/fail")
@serialized
def device_fail_trial(trial_id: str, payload: TrialFailure):
    """Mark an I2C/capture failure so a broken trial doesn't look successful."""
    trial = read_trial(trial_id)
    if trial["device"] != payload.device:
        raise HTTPException(403, "Device mismatch")
    trial = check_timeout(trial)
    if trial["status"] in {"completed", "cancelled"}:
        raise HTTPException(410, "Trial already finalized")
    if trial["status"] != "failed":
        save_trial(trial_id, {"status": "failed", "failure_reason": payload.reason,
                              "failed_at": utcnow()})
    active_deadlines.pop(trial_id, None)
    clear_control_if_matches(payload.device, trial_id)
    return {"status": "failed", "reason": trial.get("failure_reason", payload.reason)}


@app.post("/api/trials/{trial_id}/cancel")
@serialized
def cancel_trial(trial_id: str):
    trial = fetch_trial(trial_id)
    if trial["status"] == "completed":
        raise HTTPException(status_code=409, detail="Completed trial cannot be cancelled")
    if trial["status"] == "failed":
        return {"status": "failed"}
    save_trial(trial_id, {"status": "cancelled"})
    active_deadlines.pop(trial_id, None)
    clear_control_if_matches(trial["device"], trial_id)
    return {"status": "cancelled"}


@app.get("/api/trials")
@serialized
def get_trials(limit: int = Query(default=25, ge=1, le=100)):
    if db is not None:
        docs = db.collection("calibration_trials").order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
        records = [doc.to_dict() for doc in docs]
    else:
        with lock:
            records = sorted(trials_mem.values(), key=lambda r: r["created_at"], reverse=True)[:limit]
    return {"trials": [serializable_trial(check_timeout(r)) for r in records]}


@app.get("/api/trials/{trial_id}")
def get_trial(trial_id: str):
    return serializable_trial(fetch_trial(trial_id))


def load_samples(trial_id: str) -> list[dict]:
    if db is not None:
        docs = trial_ref(trial_id).collection("chunks").order_by("chunk_index").stream()
        chunks = [d.to_dict() for d in docs]
    else:
        with lock:
            chunks = [chunks_mem.get(trial_id, {}).get(k) for k in sorted(chunks_mem.get(trial_id, {}))]
    rows = [sample for chunk in chunks for sample in chunk["samples"]]
    return rows


@app.get("/api/trials/{trial_id}/samples")
@serialized
def trial_samples(trial_id: str):
    trial = fetch_trial(trial_id)
    rows = load_samples(trial_id)
    result = trial.get("recognition")
    if result is None and trial.get("mode") == "monitor" and trial.get("model"):
        result = recognition(trial, rows)
    return {"trial": serializable_trial(trial), "samples": rows, "recognition": result}


@app.get("/api/trials/{trial_id}/csv")
def export_trial_csv(trial_id: str):
    trial = fetch_trial(trial_id)
    stream = StringIO()
    fields = ["trial_id", "label", "device", "t_ms", "ax", "ay", "az", "gx", "gy", "gz"]
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    for sample in load_samples(trial_id):
        writer.writerow({"trial_id": trial_id, "label": trial["label"], "device": trial["device"], **sample})
    return Response(content=stream.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="kneesync_{trial_id}.csv"'
    })


# Each stairs direction has its own reference pattern. Both display as "stairs".
CAL_LABELS = ("standing", "walking", "stairs_up", "stairs_down")
models_mem = {}


def windows(rows):
    """100 readings, advanced by 50. Reject gaps, duplicate times and bad timing."""
    for start in range(0, len(rows) - 99, 50):
        block = rows[start:start + 100]
        times = [r["t_ms"] for r in block]
        if not (1900 <= times[-1] - times[0] <= 2060):
            continue
        if any(not 0 < b - a <= 60 for a, b in zip(times, times[1:])):
            continue
        accel = [math.hypot(r["ax"], r["ay"], r["az"]) for r in block]
        gyro = [math.hypot(r["gx"], r["gy"], r["gz"]) for r in block]
        # The mean acceleration vector changes as the sleeve tilts through a stride.
        # Per-axis variation also captures rotation when total acceleration is steady.
        vector_sd = math.hypot(*(pstdev(r[k] for r in block) for k in ("ax", "ay", "az")))
        yield times[-1], [pstdev(accel), mean(gyro), pstdev(gyro), vector_sd]


def distance(a, b, scale):
    return math.sqrt(mean(((x - y) / s) ** 2 for x, y, s in zip(a, b, scale)))


def fit(groups):
    centers = {k: list(map(median, zip(*vectors))) for k, vectors in groups.items()}
    # Equal class weighting. Floors keep nearly constant features numerically stable.
    scales = [max(floor, pstdev(c[i] for c in centers.values()),
                  median(pstdev(v[i] for v in vs) for vs in groups.values()))
              for i, floor in enumerate((0.05, 1.0, 1.0, 0.05))]
    radii = {}
    for k, vectors in groups.items():
        d = sorted(distance(v, centers[k], scales) for v in vectors)
        radii[k] = max(0.05, 1.25 * d[math.ceil(0.95 * len(d)) - 1])
    return {"centers": centers, "scales": scales, "radii": radii}


FEATURE_NAMES = ("accel_magnitude_sd", "gyro_magnitude_mean", "gyro_magnitude_sd", "accel_vector_sd")
ACTIVITIES = ("standing", "walking", "stairs", "unknown")


def prediction_details(model, vector):
    ranked = sorted((distance(vector, c, model["scales"]), k)
                    for k, c in model["centers"].items())
    best, label = ranked[0]
    activity = "stairs" if label.startswith("stairs_") else label
    rival = min(d for d, k in ranked if ("stairs" if k.startswith("stairs_") else k) != activity)
    radius = model["radii"][label]
    reason = "outside_radius" if best > radius else "ambiguous" if best >= 0.90 * rival else "accepted"
    return {"activity": activity if reason == "accepted" else "unknown",
            "nearest_class": label, "distance": best, "radius": radius,
            "rival_distance": rival, "reason": reason,
            "features": dict(zip(FEATURE_NAMES, vector))}


def predict(model, vector):
    return prediction_details(model, vector)["activity"]


def recognition(trial, rows):
    # Each trailing 2-s window votes for only its latest nominal second.
    # First second is unknown; invalid windows are unknown rather than omitted.
    model = trial["model"]
    n = min(len(rows) // 50, trial["duration_s"])
    timeline = []
    totals = dict.fromkeys(ACTIVITIES, 0)
    for second in range(n):
        item = {"start_s": second, "end_s": second + 1, "activity": "unknown",
                "reason": "warmup" if second == 0 else "invalid_timing"}
        if second:
            block = rows[(second - 1) * 50:(second + 1) * 50]
            window = next(windows(block), None)
            if window and abs(block[0]["t_ms"] - (second - 1) * 1000) <= 100:
                item.update(prediction_details(model, window[1]))
        totals[item["activity"]] += 1
        timeline.append(item)
    latest = timeline[-1] if n >= 2 else None
    return {"activity": latest["activity"] if latest else None,
            "latest": latest, "timeline": timeline, "durations": totals,
            "covered_s": n, "window_s": 2, "stride_s": 1}


def model_key(device, profile):
    valid_device(device)
    valid_device(profile)
    return f"{len(device)}_{device}_{profile}"


def get_model(device, profile):
    key = model_key(device, profile)
    if db is not None:
        return db.collection("activity_profiles").document(key).get().to_dict()
    with lock:
        return models_mem.get(key)


@app.post("/api/activity/{device}/{profile}/train")
def train_activity(device: str, profile: str, include_legacy: bool = False):
    key = model_key(device, profile)
    if db is not None:
        from google.cloud.firestore_v1.base_query import FieldFilter
        trials = [doc.to_dict() for doc in db.collection("calibration_trials")
                  .where(filter=FieldFilter("device", "==", device)).stream()]
    else:
        with lock:
            trials = [dict(r) for r in trials_mem.values()]
    groups = {label: [] for label in CAL_LABELS}
    counts = dict.fromkeys(CAL_LABELS, 0)
    for t in trials:
        profile_match = t.get("profile") == profile or (include_legacy and not t.get("profile"))
        if (not profile_match or t["device"] != device or t.get("mode", "calibration") != "calibration"
                or t["status"] != "completed" or t["label"] not in groups):
            continue
        # Exclude first and last second while the wearer starts and stops.
        rows = load_samples(t["id"])
        vectors = [v for _, v in windows(rows[50:-50])]
        if vectors:
            groups[t["label"]].extend(vectors)
            counts[t["label"]] += 1
    if min(counts.values()) < 3:
        raise HTTPException(409, "Need 3 completed usable trials per movement. Current counts: " +
                            ", ".join(f"{k}={n}" for k, n in counts.items()))
    model = {**fit(groups), "counts": counts, "include_legacy": include_legacy, "trained_at": utcnow().isoformat()}
    if db is not None:
        db.collection("activity_profiles").document(key).set(model)
    else:
        with lock:
            models_mem[key] = model
    return model


@app.get("/api/activity/{device}/{profile}/model")
def profile_model(device: str, profile: str):
    return {"model": get_model(device, profile)}


@app.get("/api/activity/summaries")
def get_cloud_summaries(limit: int = Query(default=30, ge=1, le=100)):
    if db is not None:
        docs = db.collection("cloud_activity_summaries").order_by("received_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
        records = [doc.to_dict() for doc in docs]
    else:
        with lock:
            records = sorted(cloud_summaries_mem.values(), key=lambda r: r["received_at"], reverse=True)[:limit]
    return {"summaries": [serializable_trial(r) for r in records]}


@app.get("/api/activity/trial/{trial_id}/latest")
@serialized
def latest_activity(trial_id: str):
    t = fetch_trial(trial_id)
    result = {"status": t["status"], "mode": t.get("mode"), "activity": None, "t_ms": None}
    if t.get("mode") == "monitor" and t.get("model") and t["status"] in {"uploading", "completed"}:
        r = t.get("recognition") or recognition(t, load_samples(trial_id))
        result.update(activity=r["activity"], t_ms=r["latest"]["end_s"] * 1000 if r["latest"] else None)
    return result


@app.get("/activity", response_class=HTMLResponse)
def activity_panel():
    return dashboard()
