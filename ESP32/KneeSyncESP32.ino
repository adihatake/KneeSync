/*
  KneeSync 1-SECOND STREAMING FIRMWARE - RESTORED WORKING MPU6050 WIRE INIT
  Real MPU6050: same I2C scan, register setup and data reads as the known-working test sketch.

  ESP32 board package only: Wire, WiFi, WiFiClientSecure, HTTPClient, LittleFS.
  No Adafruit MPU6050, ArduinoJson, or other sensor library.
  Set WIFI_SSID / WIFI_PASSWORD / API_BASE_URL, then open Serial Monitor at 115200.
  REAL IMU only. Prints diagnostic milestones without printing every sample.
  Compatible with combined KneeSync v0.3 backend; exits expired/cancelled uploads.

  Flow: dashboard creates trial -> ESP32 polls every 250 ms -> POST /begin
       -> 50-Hz capture task -> main loop POSTs each 50-sample batch while
          capture continues -> POST /complete when all samples are stored.

  Real MPU6050 wiring: 3.3V->VCC, GND->GND+AD0, GPIO21->SDA, GPIO22->SCL.
  Only for non-identifiable classroom bench tests. This example uses
  TLS setInsecure() by default; use a verified server certificate before
  transmitting sensitive data. Public unauthenticated API is not clinical-safe.
*/

#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <LittleFS.h>
#include <time.h>
#include <cstring>

// ====== EDIT THESE THREE SETTINGS ======
const char WIFI_SSID[] = "YOUR_HOTSPOT_NAME";
const char WIFI_PASSWORD[] = "YOUR_HOTSPOT_PASSWORD";
const char API_BASE_URL[] = "https://YOUR-CLOUD-RUN-URL.run.app"; // no /dashboard or final slash

constexpr bool SIMULATE_IMU = false;
constexpr bool LAB_ONLY_SKIP_CERTIFICATE_VERIFICATION = true;
const char ROOT_CA_PEM[] = R"CERT(

)CERT";

constexpr char DEVICE_ID[] = "ESP32-KNEE-01"; // must match dashboard
constexpr uint32_t POLL_PERIOD_MS = 250;     // checks when idle only
constexpr uint32_t RETRY_DELAY_MS = 1200;
constexpr uint32_t SAMPLE_PERIOD_US = 20000; // 50 Hz
constexpr uint16_t MAX_SAMPLES = 1500;       // up to 30 s
constexpr uint16_t CHUNK_SIZE = 50;          // transmit ~once per second
constexpr float GRAVITY = 9.80665f;
constexpr uint8_t MPU_ADDR = 0x68;
constexpr int SDA_PIN = 21, SCL_PIN = 22;
constexpr float ACC_LSB = 4096.0f;          // MPU6050 accel +/-8 g
constexpr float GYRO_LSB = 32.8f;           // gyro +/-1000 deg/s
constexpr uint8_t DLPF_CONFIG = 0x03;       // same 44-Hz DLPF as working sketch
const char *FLASH_PATH = "/pending.bin";

struct Sample {
  uint32_t t_ms;
  float ax, ay, az; // m/s^2
  float gx, gy, gz; // degrees/s
};

// Fixed-size buffer. The sampler writes each slot ONCE; the uploader only
// reads slots whose indices have already been published through countMux.
Sample samples[MAX_SAMPLES];
portMUX_TYPE countMux = portMUX_INITIALIZER_UNLOCKED;
volatile uint16_t publishedCount = 0;
volatile bool sampleDone = false;
volatile bool sampleError = false;
volatile bool stopCapture = false;
bool serverAborted = false;
uint16_t targetSamples = 0;

String currentTrial;
uint16_t nextChunk = 0;
bool trialActive = false;
bool flashReady = false;
bool savedAfterCapture = false;
bool backupAttempted = false;
uint32_t lastPollMs = 0;
uint32_t lastRetryMs = 0;
uint32_t lastIdleLogMs = 0;
uint32_t lastNtpRequestMs = 0;
uint32_t lastTimeWarningMs = 0;
uint32_t uploadedBodyBytes = 0;
uint16_t uploadedSamples = 0;
bool captureFinishLogged = false;
bool captureFailureLogged = false;

struct CaptureState {uint16_t count; bool done; bool failed;};
CaptureState snapshot() {
  portENTER_CRITICAL(&countMux);
  CaptureState s = {publishedCount, sampleDone, sampleError};
  portEXIT_CRITICAL(&countMux);
  return s;
}

// ===== MPU6050: preserve the initialization that worked on this board =====
// These methods match the original standalone Wire.h test (including its
// WHO_AM_I acceptance logic, 100-kHz I2C, DLPF=0x03, and timing).
void writeReg(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(reg);
  Wire.write(val);
  const uint8_t error = Wire.endTransmission();
  if (error != 0) {
    Serial.printf("[IMU] WARNING: write register 0x%02X failed (I2C error %u)\n",
                  reg, (unsigned)error);
  }
}

uint8_t readReg(uint8_t reg) {
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(reg);
  Wire.endTransmission(false);
  Wire.requestFrom((uint8_t)MPU_ADDR, (uint8_t)1);
  return Wire.available() ? Wire.read() : 0xFF;
}

void scanBus() {
  Serial.println("[IMU] I2C scan:");
  int found = 0;
  for (uint8_t a = 0x08; a < 0x78; a++) {
    Wire.beginTransmission(a);
    if (Wire.endTransmission() == 0) {
      Serial.printf("[IMU]   Device found at 0x%02X\n", a);
      ++found;
    }
  }
  if (found == 0) {
    Serial.println("[IMU] Nothing found: check 3.3V, GND, GPIO21 SDA, GPIO22 SCL");
  }
}

bool startMpu() {
  const uint8_t who = readReg(0x75); // WHO_AM_I
  Serial.printf("[IMU] WHO_AM_I = 0x%02X\n", who);
  // IMPORTANT: the previous streaming sketch required exactly 0x68 AND
  // checked exact readback values. Your working test only rejected 0xFF.
  // Preserve the behavior of the working test; a successful sample read is
  // checked separately below. 0xFF alone is not a sensor identity proof.
  if (who == 0xFF) return false;

  writeReg(0x6B, 0x00); // wake up
  delay(100);
  writeReg(0x6B, 0x01); // use gyro clock
  writeReg(0x1A, 0x03); // DLPF ~44 Hz (original working setting)
  writeReg(0x19, 4);    // 200 Hz internal rate (sampled externally at 50 Hz)
  writeReg(0x1B, 0x10); // gyro +/-1000 dps
  writeReg(0x1C, 0x10); // accel +/-8 g
  delay(50);
  return true;
}

int16_t signed16(uint8_t hi, uint8_t lo) {
  return (int16_t)(((uint16_t)hi << 8) | (uint16_t)lo);
}

bool readSample(Sample &s) {
  // Same 14-byte register read and scale factors as the standalone sketch.
  Wire.beginTransmission(MPU_ADDR);
  Wire.write(0x3B); // ACCEL_XOUT_H
  if (Wire.endTransmission(false) != 0) {
    Serial.println("[IMU] ERROR: cannot set data register 0x3B");
    return false;
  }
  if (Wire.requestFrom((uint8_t)MPU_ADDR, (uint8_t)14) != 14) {
    Serial.println("[IMU] ERROR: incomplete 14-byte sensor read");
    return false;
  }
  uint8_t b[14];
  for (int i = 0; i < 14; ++i) b[i] = Wire.read();

  // Original sketch expressed acceleration in g. The Cloud API and graphs
  // expect m/s^2, so multiply by standard gravity after scaling.
  s.ax = (signed16(b[0], b[1]) / ACC_LSB) * GRAVITY;
  s.ay = (signed16(b[2], b[3]) / ACC_LSB) * GRAVITY;
  s.az = (signed16(b[4], b[5]) / ACC_LSB) * GRAVITY;
  s.gx = signed16(b[8], b[9]) / GYRO_LSB;
  s.gy = signed16(b[10], b[11]) / GYRO_LSB;
  s.gz = signed16(b[12], b[13]) / GYRO_LSB;
  return true;
}

// ===== ESP32 sampling task =====
// Network requests run in Arduino loop(), NOT here. Higher priority helps
// maintain 20 ms intervals even when an HTTPS request is in progress.
void captureTask(void *ignored) {
  const uint32_t startedUs = micros();
  for (uint16_t i = 0; i < targetSamples; ++i) {
    uint32_t dueUs = startedUs + (uint32_t)i * SAMPLE_PERIOD_US;
    int32_t waitUs;
    while ((waitUs = (int32_t)(dueUs - micros())) > 0) {
      if (waitUs > 2500) vTaskDelay(pdMS_TO_TICKS(1));
      else delayMicroseconds((uint32_t)(waitUs > 200 ? 200 : waitUs));
    }
    portENTER_CRITICAL(&countMux);
    const bool stop = stopCapture;
    portEXIT_CRITICAL(&countMux);
    if (stop) break;
    Sample s;
    s.t_ms = (micros() - startedUs) / 1000; // observed time, not assumed time
    if (!readSample(s)) {
      portENTER_CRITICAL(&countMux);
      sampleDone = true;
      sampleError = true;
      portEXIT_CRITICAL(&countMux);
      vTaskDelete(nullptr);
      return;
    }
    samples[i] = s;
    portENTER_CRITICAL(&countMux);
    publishedCount = i + 1; // publish only AFTER sample is fully written
    portEXIT_CRITICAL(&countMux);
  }
  portENTER_CRITICAL(&countMux);
  sampleDone = true;
  portEXIT_CRITICAL(&countMux);
  vTaskDelete(nullptr);
}

bool startCapture(uint16_t seconds) {
  targetSamples = seconds * 50;
  if (targetSamples > MAX_SAMPLES) return false;
  portENTER_CRITICAL(&countMux);
  publishedCount = 0;
  sampleDone = false;
  sampleError = false;
  stopCapture = false;
  portEXIT_CRITICAL(&countMux);
  BaseType_t result = xTaskCreatePinnedToCore(
    captureTask, "imu_50hz", 4096, nullptr, 3, nullptr, 1
  );
  return result == pdPASS;
}

// ===== Wi-Fi / time sync / HTTPS diagnostics =====
const char* wifiStatusName(wl_status_t status) {
  switch (status) {
    case WL_CONNECTED: return "CONNECTED";
    case WL_NO_SSID_AVAIL: return "SSID NOT FOUND";
    case WL_CONNECT_FAILED: return "CONNECTION FAILED (check password/security)";
    case WL_CONNECTION_LOST: return "CONNECTION LOST";
    case WL_DISCONNECTED: return "DISCONNECTED";
    case WL_IDLE_STATUS: return "IDLE";
    default: return "OTHER";
  }
}

void ensureWifi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("[WiFi] Connecting to hotspot SSID: %s\n", WIFI_SSID);
  Serial.println("[WiFi] Reminder: original ESP32 supports 2.4 GHz Wi-Fi, not 5-GHz-only hotspots.");
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false); // Keep Wi-Fi responsive during calibration
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  uint32_t started = millis();
  uint32_t lastDotMs = 0;
  while (WiFi.status() != WL_CONNECTED && millis() - started < 15000) {
    delay(150);
    if (millis() - lastDotMs >= 2500) {
      lastDotMs = millis();
      Serial.printf("[WiFi] Waiting ... %lu ms, status=%s (%d)\n",
                    (unsigned long)(millis() - started),
                    wifiStatusName(WiFi.status()), (int)WiFi.status());
    }
  }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("[WiFi] CONNECTED in %lu ms\n", (unsigned long)(millis()-started));
    Serial.printf("[WiFi] IP=%s | RSSI=%d dBm\n",
                  WiFi.localIP().toString().c_str(), WiFi.RSSI());
  } else {
    Serial.printf("[WiFi] FAILED after %lu ms: %s (%d)\n",
                  (unsigned long)(millis()-started),
                  wifiStatusName(WiFi.status()), (int)WiFi.status());
    Serial.println("[WiFi] Check SSID, password, 2.4 GHz band and WPA2 compatibility.");
  }
}

bool clockReady() { return time(nullptr) > 1700000000; }
void requestTimeSync() {
  if (WiFi.status() != WL_CONNECTED || clockReady()) return;
  if (lastNtpRequestMs != 0 && millis() - lastNtpRequestMs < 15000) return;
  lastNtpRequestMs = millis();
  Serial.println("[NTP] Requesting time synchronization...");
  configTime(0, 0, "pool.ntp.org", "time.google.com");
}

bool request(const String &path, const char *method, const String &body,
             String *response = nullptr) {
  ensureWifi();
  if (WiFi.status() != WL_CONNECTED) {
    Serial.printf("[HTTP] SKIPPED %s %s: Wi-Fi disconnected\n", method, path.c_str());
    return false;
  }
  if (!clockReady()) {
    requestTimeSync();
    if (millis() - lastTimeWarningMs >= 5000) {
      lastTimeWarningMs = millis();
      Serial.println("[HTTP] SKIPPED: waiting for NTP clock; Wi-Fi IS connected.");
    }
    return false;
  }
  WiFiClientSecure tls;
  if (LAB_ONLY_SKIP_CERTIFICATE_VERIFICATION) tls.setInsecure();
  else if (strstr(ROOT_CA_PEM, "BEGIN CERTIFICATE")) tls.setCACert(ROOT_CA_PEM);
  else { Serial.println("[HTTPS] Missing ROOT_CA_PEM"); return false; }

  HTTPClient http;
  String url = String(API_BASE_URL) + path;
  if (!http.begin(tls, url)) {
    Serial.printf("[HTTP] Could not initialize request to %s\n", url.c_str());
    return false;
  }
  http.setConnectTimeout(3000);
  http.setTimeout(3000);
  const uint32_t started = millis();
  int status;
  if (strcmp(method, "GET") == 0) status = http.GET();
  else {
    http.addHeader("Content-Type", "application/json");
    status = http.POST(body);
  }
  const bool ok = status >= 200 && status < 300;
  // 410 = expired/cancelled/failed, 404 = trial no longer exists.
  // Only abandon the CURRENT recording; normal polling is unaffected.
  if (trialActive && (status == 410 || status == 404) &&
      path.startsWith(String("/api/trials/") + currentTrial + "/")) {
    serverAborted = true;
    portENTER_CRITICAL(&countMux);
    stopCapture = true;
    portEXIT_CRITICAL(&countMux);
    Serial.printf("[TRIAL] Server discarded trial (HTTP %d). Returning to idle.\n", status);
  }
  if (ok && response) *response = http.getString();
  const unsigned long elapsed = (unsigned long)(millis() - started);
  if (strcmp(method, "GET") != 0 || !ok) {
    Serial.printf("[HTTP] %s %s -> %d (%s) in %lu ms | sent body=%u B\n",
                  method, path.c_str(), status, ok ? "OK" : "FAILED",
                  elapsed, (unsigned)body.length());
    if (status < 0) {
      Serial.printf("[HTTP] Transport error: %s\n", http.errorToString(status).c_str());
    }
  }
  http.end();
  return ok;
}
String deviceBody() { return String("{\"device\":\"") + DEVICE_ID + "\"}"; }

bool isTrialId(const String &id) {
  if (id.length()!=32) return false;
  for (int i=0; i<32; i++) {
    const char c = id[i];
    if (!((c>='0' && c<='9') || (c>='a' && c<='f'))) return false;
  }
  return true;
}

// ===== 1-second chunk upload =====
// Uses the SAME /chunks JSON schema as before: 50 samples max per request.
bool sendChunk(uint16_t chunkNumber) {
  const size_t start = (size_t)chunkNumber * CHUNK_SIZE;
  const size_t end = start + CHUNK_SIZE;
  String json;
  json.reserve(7200);
  json += "{\"device\":\""; json += DEVICE_ID;
  json += "\",\"chunk_index\":"; json += String(chunkNumber);
  json += ",\"samples\":[";
  for (size_t i = start; i < end; i++) {
    if (i != start) json += ',';
    const Sample &s = samples[i];
    json += "{\"t_ms\":"; json += String(s.t_ms);
    json += ",\"ax\":"; json += String(s.ax,5);
    json += ",\"ay\":"; json += String(s.ay,5);
    json += ",\"az\":"; json += String(s.az,5);
    json += ",\"gx\":"; json += String(s.gx,4);
    json += ",\"gy\":"; json += String(s.gy,4);
    json += ",\"gz\":"; json += String(s.gz,4);
    json += '}';
  }
  json += "]}";
  const bool ok = request("/api/trials/" + currentTrial + "/chunks", "POST", json);
  if (ok) {
    uploadedSamples += CHUNK_SIZE;
    uploadedBodyBytes += json.length();
    Serial.printf("[UPLOAD] Chunk %u/%u accepted: %u samples, %u payload bytes | total %u/%u samples (%lu B)\n",
                  (unsigned)(chunkNumber + 1), (unsigned)(targetSamples / CHUNK_SIZE),
                  (unsigned)CHUNK_SIZE, (unsigned)json.length(),
                  (unsigned)uploadedSamples, (unsigned)targetSamples,
                  (unsigned long)uploadedBodyBytes);
    const Sample &latest = samples[end - 1];
    Serial.printf("[IMU] Latest at %lu ms | accel g: %.3f %.3f %.3f | gyro dps: %.1f %.1f %.1f\n",
                  (unsigned long)latest.t_ms,
                  latest.ax / GRAVITY, latest.ay / GRAVITY, latest.az / GRAVITY,
                  latest.gx, latest.gy, latest.gz);
  } else {
    Serial.printf("[UPLOAD] Chunk %u failed; it will be retried.\n", (unsigned)chunkNumber);
  }
  return ok;
}

bool saveAfterCapture(uint16_t count) {
  if (!flashReady || !isTrialId(currentTrial)) return false;
  File f = LittleFS.open(FLASH_PATH, "w");
  if (!f) return false;
  f.println(currentTrial);
  f.println(count);
  size_t bytes = (size_t)count * sizeof(Sample);
  const size_t bytesWritten = f.write((const uint8_t*)samples, bytes);
  const bool ok = bytesWritten == bytes;
  const size_t fileBytes = f.size();
  f.close();
  Serial.printf("[FLASH] Backup %s: %u/%u sample-data bytes written; file=%u bytes\n",
                ok ? "OK" : "FAILED", (unsigned)bytesWritten,
                (unsigned)bytes, (unsigned)fileBytes);
  return ok;
}
bool restorePending() {
  if (!flashReady || !LittleFS.exists(FLASH_PATH)) return false;
  File f = LittleFS.open(FLASH_PATH,"r");
  if (!f) return false;
  String id = f.readStringUntil('\n'); id.trim();
  int count = f.readStringUntil('\n').toInt();
  bool ok = isTrialId(id) && count>0 && count<=MAX_SAMPLES && count%CHUNK_SIZE==0;
  if (ok) ok = f.readBytes((char*)samples, (size_t)count*sizeof(Sample)) == (size_t)count*sizeof(Sample);
  f.close();
  if (!ok) {Serial.println("Pending flash file invalid"); return false;}
  currentTrial = id;
  targetSamples = (uint16_t)count;
  nextChunk = 0; // safe replay: server uses deterministic chunk document IDs
  trialActive = true;
  uploadedSamples = 0;
  uploadedBodyBytes = 0;
  captureFinishLogged = false;
  captureFailureLogged = false;
  savedAfterCapture = true;
  backupAttempted = true;
  portENTER_CRITICAL(&countMux);
  publishedCount = (uint16_t)count;
  sampleDone = true;
  sampleError = false;
  portEXIT_CRITICAL(&countMux);
  Serial.printf("Restoring trial %s (%d samples)\n",id.c_str(),count);
  return true;
}

void reportFailure(const char *reason) {
  const String payload = String("{\"device\":\"") + DEVICE_ID +
    "\",\"reason\":\"" + reason + "\"}";
  if (request("/api/trials/" + currentTrial + "/fail", "POST", payload)) {
    Serial.println("Trial marked FAILED");
    currentTrial = "";
    trialActive = false;
  } else {
    Serial.println("Failure report will retry");
  }
}

// Called frequently, even while the sampling task runs.
// Upload each chunk as soon as its 50 samples exist. Slow HTTP cannot pause
// the capture task, but uploads can lag behind and finish after capture ends.
void serviceActiveTrial() {
  if (!trialActive) return;
  CaptureState state = snapshot();
  if (serverAborted) {
    // Wait for sampler to stop before allowing another capture to reuse RAM.
    if (!state.done) return;
    if (flashReady) LittleFS.remove(FLASH_PATH);
    currentTrial = "";
    trialActive = false;
    serverAborted = false;
    Serial.println("[READY] Expired/cancelled upload cleared; waiting for new recording.");
    return;
  }
  if (state.failed) {
    if (!captureFailureLogged) {
      captureFailureLogged = true;
      Serial.printf("[IMU] READ FAILED after %u/%u samples. Reporting trial failure.\n",
                    (unsigned)state.count, (unsigned)targetSamples);
    }
    if (millis() - lastRetryMs >= RETRY_DELAY_MS) {
      reportFailure("imu_read_error"); lastRetryMs = millis();
    }
    return;
  }
  if (state.done && !captureFinishLogged) {
    captureFinishLogged = true;
    const uint32_t lastSampleTime = state.count ? samples[state.count-1].t_ms : 0;
    Serial.printf("[CAPTURE] FINISHED: %u/%u samples | last sample t=%lu ms\n",
                  (unsigned)state.count, (unsigned)targetSamples,
                  (unsigned long)lastSampleTime);
  }
  if (state.done && !backupAttempted) {
    backupAttempted = true;
    savedAfterCapture = saveAfterCapture(state.count);
    if (!savedAfterCapture) Serial.println("WARNING: no flash backup; keep power connected");
  }
  if (millis() - lastRetryMs < RETRY_DELAY_MS) return;

  const uint16_t completeChunks = state.count / CHUNK_SIZE;
  if (nextChunk < completeChunks) {
    if (sendChunk(nextChunk)) ++nextChunk;
    else lastRetryMs = millis();
    return;
  }
  if (state.done && nextChunk == (targetSamples / CHUNK_SIZE)) {
    const String body = String("{\"device\":\"") + DEVICE_ID +
      "\",\"sample_count\":" + String(targetSamples) + "}";
    if (request("/api/trials/" + currentTrial + "/complete", "POST", body)) {
      Serial.printf("[TRIAL] COMPLETED: %u samples acknowledged in %u chunks (%lu total JSON body bytes)\n",
                    (unsigned)uploadedSamples, (unsigned)nextChunk,
                    (unsigned long)uploadedBodyBytes);
      if (flashReady) LittleFS.remove(FLASH_PATH);
      currentTrial = "";
      trialActive = false;
    } else lastRetryMs = millis();
  }
}

void checkCommands() {
  String command;
  if (!request(String("/api/device/command.txt?device=") + DEVICE_ID,
               "GET", "", &command)) return;
  command.trim();
  if (command == "IDLE") {
    if (lastIdleLogMs == 0 || millis() - lastIdleLogMs >= 10000) {
      lastIdleLogMs = millis();
      Serial.printf("[CMD] Polling OK: no trial queued | Wi-Fi RSSI=%d dBm | heap=%u B\n",
                    WiFi.RSSI(), (unsigned)ESP.getFreeHeap());
    }
    return;
  }
  Serial.printf("[CMD] Dashboard command RECEIVED: %s\n", command.c_str());
  char rawId[33] = {};
  unsigned duration = 0;
  if (sscanf(command.c_str(), "RECORD %32s %u", rawId, &duration) != 2) {
    Serial.println("[CMD] Unrecognized command format");
    return;
  }
  String id(rawId);
  if (!isTrialId(id) || duration < 2 || duration > 30) {
    Serial.println("[CMD] Invalid trial ID or duration (must be 2-30 seconds)");
    return;
  }
  Serial.printf("[CMD] Acknowledging trial %s, duration=%u s...\n", id.c_str(), duration);
  if (!request("/api/trials/" + id + "/begin", "POST", deviceBody())) {
    Serial.println("[CMD] Could not acknowledge trial; will retry on next poll");
    return;
  }

  currentTrial = id;
  serverAborted = false;
  nextChunk = 0;
  uploadedSamples = 0;
  uploadedBodyBytes = 0;
  captureFinishLogged = false;
  captureFailureLogged = false;
  trialActive = true;
  savedAfterCapture = false;
  backupAttempted = false;
  lastRetryMs = millis() - RETRY_DELAY_MS;
  Serial.printf("[CAPTURE] START: %u seconds at 50 Hz = %u samples. Uploads run concurrently.\n",
                duration, (unsigned)(duration * 50));
  if (!startCapture((uint16_t)duration)) {
    portENTER_CRITICAL(&countMux);
    sampleDone = true;
    sampleError = true;
    portEXIT_CRITICAL(&countMux);
    Serial.println("[CAPTURE] Could not create FreeRTOS sampler task");
    reportFailure("task_create_failed");
  }
}

void setup() {
  Serial.begin(115200);
  delay(1000); // same start delay as working standalone sketch
  Serial.println();
  Serial.println("====================================================");
  Serial.println(" KneeSync | REAL MPU6050 | Working Wire.h Init");
  Serial.println("====================================================");
  Serial.printf("[BOOT] Device=%s | Free heap=%u B | URL=%s\n",
                DEVICE_ID, (unsigned)ESP.getFreeHeap(), API_BASE_URL);

  // Bring up the sensor BEFORE Wi-Fi, matching the sketch you verified.
  Wire.begin(SDA_PIN, SCL_PIN);
  Wire.setClock(100000);
  scanBus();
  if (!startMpu()) {
    Serial.println("[IMU] ERROR: WHO_AM_I returned 0xFF; cannot read sensor.");
    Serial.println("[IMU] No recording will start. Verify IMU power, wiring and AD0=GND.");
    while (true) delay(2000);
  }
  Serial.println("[IMU] Initialized using original register sequence.");

  // Test a real 14-byte read before attempting to record any cloud trials.
  Sample test = {};
  if (readSample(test)) {
    Serial.printf("[IMU] TEST READ OK | accel g: %.3f %.3f %.3f | gyro dps: %.1f %.1f %.1f\n",
                  test.ax / GRAVITY, test.ay / GRAVITY, test.az / GRAVITY,
                  test.gx, test.gy, test.gz);
    Serial.println("[IMU] READY: 50 Hz capture, DLPF ~44 Hz, +/-8 g, +/-1000 dps");
  } else {
    Serial.println("[IMU] WARNING: initialization succeeded, but test sample read failed.");
    Serial.println("[IMU] Review I2C scan and wiring before running a trial.");
  }

  Serial.println("[WiFi] Starting hotspot connection...");
  ensureWifi();
  if (WiFi.status() == WL_CONNECTED) {
    requestTimeSync();
    uint32_t started = millis();
    while (!clockReady() && millis() - started < 12000) delay(250);
    Serial.println(clockReady() ? "[NTP] Clock synchronized" :
                                  "[NTP] Clock NOT synchronized; API calls will wait");
  }

  if (LAB_ONLY_SKIP_CERTIFICATE_VERIFICATION)
    Serial.println("[HTTPS] WARNING: TLS certificate verification disabled for lab only");
  flashReady = LittleFS.begin(false);
  Serial.println(flashReady ? "[FLASH] LittleFS mounted" :
                              "[FLASH] Mount failed; no flash backup");
  restorePending();
  lastPollMs = millis() - POLL_PERIOD_MS;
  lastRetryMs = millis() - RETRY_DELAY_MS;
  Serial.println(trialActive ? "[READY] Resuming unsent recording" :
                               "[READY] Waiting for dashboard Start Recording...");
}

void loop() {
  if (WiFi.status() == WL_CONNECTED && !clockReady()) requestTimeSync();
  if (trialActive) {
    serviceActiveTrial();
  } else if (millis() - lastPollMs >= POLL_PERIOD_MS) {
    checkCommands();
    lastPollMs = millis();
  }
  delay(15);
}
