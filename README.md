# KneeSync

KneeSync is a wearable knee-activity monitoring system built for physiotherapy and rehabilitation research. It pairs an ESP32 microcontroller (with an MPU-6050 IMU) worn on the knee with a FastAPI backend that classifies movement in real time. The system identifies four activity types — standing, walking, stairs up, and stairs down — using a lightweight centroid/radius model trained per wearer profile, then surfaces the results on a live web dashboard.

Data flows from the sensor at 50 Hz, is chunked and uploaded over Wi-Fi, and is stored either in memory (local testing) or Firestore (Cloud Run deployment). A physiotherapist summary view aggregates completed monitoring sessions by activity category for review.

**Classroom proof of concept only.** No patient identifiers or clinical decisions. This public demo has no API authentication; anyone with the URL can access or modify data and incur costs. Restrict access after the demo. Never commit hotspot credentials or service-account keys.

---

## Repository overview

### Structure

| Path | Purpose |
|------|---------|
| `main.py` | FastAPI application — all API routes, classifier, storage abstraction, timeout watchdog |
| `static/index.html` | Single-page dashboard (IMU lab, training, monitoring, physiotherapist summary) |
| `ESP32/KneeSyncESP32.ino` | Arduino firmware — polls for commands, captures IMU at 50 Hz, uploads chunks, persists backup to LittleFS |
| `tests/test_api.py` | End-to-end pipeline test using synthetic IMU signals and the in-memory backend |
| `requirements.txt` | Python dependencies: FastAPI, Uvicorn, Pydantic, google-cloud-firestore |
| `Dockerfile` | Cloud Run container — copies `main.py` and `static/` only; excludes firmware and tests |

### Storage abstraction

`STORAGE_MODE=memory` keeps all state in process-local dicts (`trials_mem`, `chunks_mem`, `controls_mem`, etc.) guarded by a single `RLock`. `STORAGE_MODE=firestore` swaps each read/write to a named Firestore database. The same code paths serve both modes; the `controls_cache` dict avoids a Firestore read on every ESP32 command poll (250 ms). One Cloud Run instance and one Uvicorn worker are required — the prototype does not use distributed locks.

### API endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Health check |
| `GET` | `/dashboard` or `/activity` | Serves the HTML dashboard |
| `POST` | `/api/trials` | Queue a calibration or monitor trial for a device |
| `GET` | `/api/device/command` | ESP32 polls this; returns `record` or `idle` |
| `GET` | `/api/device/command.txt` | Plain-text variant (`RECORD <id> <s>` / `IDLE`) for sketches without ArduinoJson |
| `POST` | `/api/trials/{id}/begin` | Firmware confirms it has started recording |
| `POST` | `/api/trials/{id}/chunks` | Upload a 50-sample IMU chunk (idempotent — safe to retry after Wi-Fi drop) |
| `POST` | `/api/trials/{id}/complete` | Finalize trial; validates sample count, runs classifier on monitor trials |
| `POST` | `/api/trials/{id}/fail` | Firmware reports an I2C or capture error |
| `POST` | `/api/trials/{id}/cancel` | Dashboard cancels an active trial |
| `GET` | `/api/trials/{id}/samples` | Returns all samples and live recognition result |
| `GET` | `/api/trials/{id}/csv` | Download raw IMU data as CSV |
| `POST` | `/api/activity/{device}/{profile}/train` | Fit a centroid/radius model from completed calibration trials |
| `GET` | `/api/activity/summaries` | Last N cloud-classified monitoring sessions |

### Key functions (`main.py`)

**`windows(rows)`** — slides a 100-sample (2 s) window over raw IMU rows with 50-sample (1 s) stride; rejects blocks with timing gaps or bad durations; yields `(t_ms, [accel_magnitude_sd, gyro_magnitude_mean, gyro_magnitude_sd, accel_vector_sd])`.

**`fit(groups)`** — takes per-label feature vectors, computes per-label medoid centroids and a shared scale vector, then sets each label's radius at 1.25× the 95th-percentile distance across its training windows.

**`prediction_details(model, vector)`** — ranks all label centroids by scaled Euclidean distance; returns `accepted` if the nearest is within its radius and not ambiguous with the rival class, otherwise `unknown`.

**`recognition(trial, rows)`** — applies `prediction_details` to each 1 s stride of a monitor trial; builds a per-second timeline and total duration counts; `stairs_up` and `stairs_down` are trained separately but reported as `stairs`.

**`check_timeout(record)`** — called on every trial read and by the 250 ms async watchdog; transitions overdue active trials to `failed` with `command_timeout`, `first_chunk_timeout`, or `upload_timeout` depending on the trial's current state.

**`serialized` decorator** — wraps state-mutating route handlers in the process-wide `RLock` to serialize transitions in the single-worker deployment.

---

## Local development

```sh
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt pytest httpx
STORAGE_MODE=memory PYTHONPATH=. python -m pytest -q
STORAGE_MODE=memory uvicorn main:app --port 8080 --workers 1
```

Open `http://localhost:8080/dashboard`. Memory mode is temporary and does not connect to Firestore. `/` is the health endpoint; `/docs` is Swagger.

Tests cover synthetic calibration and monitor data, historical summaries, replay, expiry, watchdog, cancellation, and recovery. They do not validate real-world recognition accuracy; physical ESP32 and live Firestore must be tested on your own hardware/project.

---

## Deploy to Cloud Run

Use the same project, service name, region, and Firestore database as any previous deployment. Replace the placeholders below (example region: Montréal).

Ensure:
- Firestore database exists in Native mode
- Billing is enabled
- Cloud Run / Cloud Build / Artifact Registry / Firestore APIs are enabled
- Cloud Run runtime service account has `roles/datastore.user`

```sh
gcloud config set project YOUR_PROJECT_ID
gcloud run deploy YOUR_SERVICE_NAME \
  --source . \
  --region northamerica-northeast1 \
  --update-env-vars 'STORAGE_MODE=firestore,FIRESTORE_DATABASE=YOUR_DATABASE_ID,TRIAL_TIMEOUT_S=3' \
  --allow-unauthenticated --ingress all --port 8080 \
  --max-instances 1 --min-instances 0 --cpu 1 --memory 512Mi --concurrency 20
```

Use `FIRESTORE_DATABASE=(default)` if your database uses the default name. The public access flag is for non-sensitive bench testing only.

Keep one instance and one Uvicorn worker — the prototype caches commands and serializes transitions in-process. Avoid simultaneous revisions during active captures. Reusing the same database preserves earlier raw recordings. The new classifier stores data in `activity_profiles` and `cloud_activity_summaries` separately from legacy device-submitted summaries.

Open the returned service URL with `/dashboard` (or `/activity`, an alias).

---

## ESP32 firmware

Open `ESP32/KneeSyncESP32/KneeSyncESP32.ino` in Arduino IDE. Set `WIFI_SSID`, `WIFI_PASSWORD`, and `API_BASE_URL` (service root, no trailing slash). Select your dual-core ESP32 board and upload. Open Serial Monitor at 115200 baud.

MPU-6050 wiring: 3.3 V → VCC, GND → GND + AD0, GPIO 21 → SDA, GPIO 22 → SCL.

The firmware uses 50 Hz sampling, 50-sample chunks, and a 44 Hz DLPF (potential aliasing to evaluate). LittleFS backup retries transient network failures with 3 s connection/read timeouts. After HTTP 410 or 404 the firmware stops retrying and discards its pending backup.

> **Note:** The supplied firmware skips TLS certificate verification. If replacing firmware during a pending trial, cancel that trial first or let it expire. Do not upload real credentials to Cloud Run. Docker copies only backend and dashboard files (see `Dockerfile`).

---

## Workflow

1. **IMU calibration lab** — choose one device ID and wearer profile; record three usable 10-second trials each of standing, walking, stairs up, and stairs down. Keep sensor placement consistent. Legacy recordings lack a profile; opt into legacy data only when all matching unprofiled recordings belong to the same wearer/placement.
2. **Train profile** — the saved centroid/radius model uses four features from 2-second windows with 1-second stride.
3. **Unlabeled monitoring** — select *Start unlabeled monitoring* to classify new data against the saved model. Graphs and recognition update as chunks arrive. The timeline counts the first second as unknown, then assigns each trailing 2-second window to its latest second (no double counting). Distances/radii are not confidence probabilities. Stairs up/down are trained separately and reported together. Review history, features, and CSV export in the same tab.
4. **Physiotherapist summary** — shows the last 30 completed cloud-classified monitoring sessions, duration by category, and review buttons. Incomplete trials and calibration labels are excluded. Legacy device-submitted summaries are in a separate expandable section and may contain synthetic records.

Cadence/steps, continuous monitoring, and clinical validation are not implemented.

---

## Three-second inactivity timeout

`TRIAL_TIMEOUT_S` defaults to `3`. The server starts a deadline when a trial is queued, resets it on `/begin`, and renews it when a valid chunk is stored. If no acknowledgement, first chunk, next chunk, or completion arrives within the deadline, the trial becomes `failed` with `command_timeout`, `first_chunk_timeout`, or `upload_timeout`. A device-reported `/fail` clears the command immediately; a user can also cancel an active trial manually.

Late writes to expired or cancelled trials return HTTP 410 and cannot revive the trial or clear another trial's command. Partial raw chunks are retained for troubleshooting and excluded from model training and completed summary totals.

The deadline is not a total trial duration limit. The server checks deadlines on relevant API requests and via a 250 ms watchdog. Cloud Run's default request-based CPU allocation can pause the watchdog between requests; persisted timestamps enforce expiry when the next relevant request arrives, including after restart. This is not a hard real-time guarantee.

If normal Wi-Fi/Firestore latency exceeds 3 seconds, use `TRIAL_TIMEOUT_S=5` or `10` and redeploy. Keep the ESP32 powered and connected before starting a trial.
