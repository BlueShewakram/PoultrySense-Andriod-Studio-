"""
PoultrySense AI Vision Server
Real-time Chicken Detection, Multi-Object Tracking, Behavior Recognition,
and Health Telemetry Engine powered by YOLOv8 trained weights.

Health Classification grounded in:
  - Kestin et al. (1992) Bristol Gait Score
  - Dawkins et al. (2009) Optical-flow calibration
  - Zhuang & Zhang (2019) Lethargy markers
  - Febrer et al. (2006) Spatial isolation
  - Aydin (2017) 3-tier activity classification
"""

import cv2
import time
import json
import os
import threading
import numpy as np
import sys
import socket
import queue
import base64
import hmac
import logging
import re
import shutil
import subprocess

# Silence per-frame HTTP GET /frame.jpg access logs to prevent console I/O blocking
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# AMD Ryzen 5 & Radeon GPU hardware optimization settings
os.environ.setdefault("ULTRALYTICS_SKIP_REQUIREMENTS_CHECKS", "1")
os.environ.setdefault("YOLO_AUTOINSTALL", "False")
# Conservative threading: DirectML + OpenCV multithreading can segfault
# (0xC0000005) on Windows. Keep OMP/MKL modest and OpenCV single-threaded.
os.environ.setdefault("OMP_NUM_THREADS", "4")
os.environ.setdefault("MKL_NUM_THREADS", "4")
cv2.setNumThreads(1)
try:
    cv2.ocl.setUseOpenCL(False)
except Exception:
    pass

# Suppress Windows modal driver/hardware popup dialogs and disable QuickEdit console freeze
if sys.platform.startswith('win'):
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # SEM_FAILCRITICALERRORS (0x0001) | SEM_NOOPENFILEERRORBOX (0x8000)
        kernel32.SetErrorMode(0x0001 | 0x8000)
        # Disable QuickEdit Mode (0x0040) so clicking the console never pauses the server
        STD_INPUT_HANDLE = -10
        ENABLE_QUICK_EDIT_MODE = 0x0040
        ENABLE_EXTENDED_FLAGS = 0x0080
        h_stdin = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
            new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
            kernel32.SetConsoleMode(h_stdin, new_mode)
    except Exception:
        pass

from collections import defaultdict, deque, Counter

# --- 1. Import Requests & Google Gemini ---
try:
    import requests
except ImportError:
    requests = None

try:
    from pydantic import BaseModel, Field
    from typing import Literal
    HAS_PYDANTIC = True
except ImportError:
    HAS_PYDANTIC = False

try:
    from google import genai
    from google.genai import types
    HAS_GEMINI = True
except ImportError:
    HAS_GEMINI = False

# --- Pydantic Schema for Enforced Gemini Output ---
if HAS_PYDANTIC:
    class ChickenDiagnosticVerdict(BaseModel):
        severity: Literal["Low", "Medium", "High", "Critical"] = Field(
            description="Diagnostic severity rating: 'Low' (healthy, alert, normal resting/standing, no signs of disease or stress), 'Medium' (mild watch/mild environmental discomfort), 'High' (noticeable lethargy/illness), 'Critical' (severe emergency, collapse, moribund)."
        )
        reason: str = Field(
            description="Diagnostic explanation based on visual posture, plumage, comb, duration, and climate telemetry."
        )
        farmer_action: str = Field(
            description="Concrete, actionable recommendation for the poultry farmer or caretaker."
        )
else:
    ChickenDiagnosticVerdict = None

# --- SMS Gateway (sms-gate.app) Integration ---
# Uses `requests` over HTTP Basic Auth to dispatch SMS via an Android phone
# running SMS Gateway for Android (local LAN server or api.sms-gate.app cloud).

# --- 2. Import Ultralytics YOLO ---
os.environ["YOLO_AUTOINSTALL"] = "0"
os.environ["ULTRALYTICS_SKIP_REQUIREMENTS_CHECKS"] = "1"
try:
    from ultralytics import YOLO
    HAS_YOLO = True
except ImportError:
    HAS_YOLO = False
    print("[WARN] Ultralytics not installed. Install with: pip install ultralytics")

# --- 2. Import Flask ---
try:
    from flask import Flask, Response, jsonify, request
except ImportError:
    print("[ERROR] Flask is required. Install it with: pip install flask")
    sys.exit(1)

# --- Paths and Models ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(SCRIPT_DIR, "models")

# The streaming primitives live beside this script. Running the server directly
# already puts SCRIPT_DIR on sys.path; make it explicit so module imports work too.
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from stream_pipeline import FrameBuffer, RateGate, normalize_motion  # noqa: E402

# --- Environment Variables (.env) Loader ---
def load_env_file():
    """Load configuration from .env into os.environ if not already present."""
    candidates = [
        os.path.join(SCRIPT_DIR, ".env"),
        os.path.join(os.path.dirname(SCRIPT_DIR), ".env")
    ]
    for env_path in candidates:
        if os.path.isfile(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            k = k.strip()
                            v = v.strip().strip('"').strip("'")
                            if k and k not in os.environ:
                                os.environ[k] = v
            except Exception as e:
                print(f"[ENV] Notice reading {env_path}: {e}")

load_env_file()

# Detection is the expensive stage. The preview remains smooth on its own
# thread, while boxes update at a sustainable production cadence.
# 12 Hz on Ryzen 5 3500 + RX 580 keeps boxes fresh without starving classifiers.
DETECTION_MAX_RATE_HZ = float(os.environ.get("DETECTION_MAX_RATE_HZ", "30.0"))

# Two thresholds, deliberately different:
#
# DETECTOR_CONF is what the detector reports. It must stay LOW so BoT-SORT's
# second association stage can still see a blurred/fast chicken or one facing away. Ultralytics
# drops everything below this before the tracker runs, so raising it silently
# disables track_low_thresh.
# DETECTION_CONF is what may create a new track or a new box on screen.
DETECTOR_CONF = float(os.environ.get("POULTRYSENSE_DETECTOR_CONF", "0.12"))
DETECTOR_IMGSZ = int(os.environ.get("POULTRYSENSE_DETECTOR_IMGSZ", "640"))
# Detector precision. INT8 is OPT-IN: it needs a calibration dataset, and an
# uncalibrated INT8 model can lose far more accuracy than the speed is worth.
#   POULTRYSENSE_INT8=1          enable INT8 for the detector only
#   POULTRYSENSE_CALIB_DATA=...  path to a YOLO data.yaml (recommended)
#   POULTRYSENSE_CALIB_DIR=...   folder of representative images
# With neither set, the bundled chicken dataset is used. Classifiers always
# stay FP32: a 2-class head is too easy to flip with quantization.
INT8_ENABLED = os.environ.get("POULTRYSENSE_INT8", "").strip().lower() in (
    "1", "true", "yes", "on",
)
DETECTOR_PRECISION = "int8" if INT8_ENABLED else "fp32"
CALIB_DATA = os.environ.get("POULTRYSENSE_CALIB_DATA", "").strip()
CALIB_DIR = os.environ.get("POULTRYSENSE_CALIB_DIR", "").strip()
DETECTION_CONF = float(os.environ.get("POULTRYSENSE_DETECTION_CONF", "0.38"))
MAX_DISPLAY_BOXES = int(os.environ.get("POULTRYSENSE_MAX_DISPLAY_BOXES", "0"))
STREAM_JPEG_QUALITY = int(os.environ.get("STREAM_JPEG_QUALITY", "70"))
# Cap preview publishing so a fast/virtual camera cannot burn CPU encoding
# hundreds of JPEGs per second. 20 FPS is smooth enough for monitoring while
# leaving CPU/GPU time for detection.
STREAM_MAX_FPS = float(os.environ.get("STREAM_MAX_FPS", "30"))

# --- Firebase & SMS Gateway (sms-gate.app) Alert Dispatch Logic ---
FIREBASE_DATABASE_URL = os.environ.get(
    "FIREBASE_DATABASE_URL",
    "https://poultrysense-app-default-rtdb.asia-southeast1.firebasedatabase.app"
).rstrip("/")

# Live alerts are partitioned per farmer account. The signed-in Android app
# publishes its Firebase UID to /system_control/alert_owner_uid; the edge server
# (which uses unauthenticated REST) reads that value and writes only into that
# account's partition. POULTRYSENSE_OWNER_UID pins an owner explicitly and is
# useful for headless deployments; when neither is present the legacy global
# nodes are used, but signed-in app builds never read those nodes.
ALERT_OWNER_ENV_UID = os.environ.get("POULTRYSENSE_OWNER_UID", "").strip()
ALERT_OWNER_REFRESH_SEC = max(
    1.0, float(os.environ.get("POULTRYSENSE_OWNER_REFRESH_SEC", "5"))
)
_firebase_alert_owner_uid = ALERT_OWNER_ENV_UID
_alert_owner_last_fetch = 0.0
_alert_owner_lock = threading.Lock()


def _clean_owner_uid(value):
    """Reject values that are not valid Firebase path segments."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value:
        return ""
    if any(ch in value for ch in ".$#[]/"):
        return ""
    return value


def set_firebase_alert_owner(uid):
    global _firebase_alert_owner_uid, _alert_owner_last_fetch
    clean = _clean_owner_uid(uid)
    with _alert_owner_lock:
        _firebase_alert_owner_uid = clean
        _alert_owner_last_fetch = time.time()
    return clean


def get_firebase_alert_owner(force=False):
    """Return the account UID that owns live alerts ('' = legacy global)."""
    global _firebase_alert_owner_uid, _alert_owner_last_fetch
    if ALERT_OWNER_ENV_UID:
        return ALERT_OWNER_ENV_UID

    with _alert_owner_lock:
        cached = _firebase_alert_owner_uid
        last_fetch = _alert_owner_last_fetch

    if not force and (time.time() - last_fetch) < ALERT_OWNER_REFRESH_SEC:
        return cached
    if requests is None:
        return cached

    fetched = None
    try:
        resp = requests.get(
            f"{FIREBASE_DATABASE_URL}/system_control/alert_owner_uid.json",
            timeout=2,
        )
        if resp.status_code == 200:
            value = resp.json()
            fetched = _clean_owner_uid(value if isinstance(value, str) else "")
    except Exception:
        # Keep the last known owner when Firebase is temporarily unreachable.
        fetched = None

    with _alert_owner_lock:
        if fetched is not None:
            _firebase_alert_owner_uid = fetched
        _alert_owner_last_fetch = time.time()
        return _firebase_alert_owner_uid


def scoped_alert_url(node, suffix=".json"):
    """URL for an alert root, scoped to the active account when known."""
    owner = get_firebase_alert_owner()
    if owner:
        return f"{FIREBASE_DATABASE_URL}/{node}/{owner}{suffix}"
    return f"{FIREBASE_DATABASE_URL}/{node}{suffix}"


def scoped_alert_child_url(node, child, suffix=".json"):
    """URL for one alert child under the active account partition."""
    return f"{scoped_alert_url(node, '')}/{child}{suffix}"


_runtime_alert_owner = None
_runtime_alert_owner_lock = threading.Lock()


def sync_runtime_alert_owner(force=False):
    """Apply an account switch before publishing any monitoring state.

    When the owner changes, the previous account's in-memory bird identities,
    baselines and Gemini verdicts must be discarded; otherwise the next account
    would inherit live monitoring data that belongs to someone else.
    """
    global _runtime_alert_owner
    owner = get_firebase_alert_owner(force=force)
    with _runtime_alert_owner_lock:
        previous = _runtime_alert_owner
        _runtime_alert_owner = owner
    if previous is not None and previous != owner:
        print("[Firebase] Alert owner changed — resetting live monitoring state.")
        try:
            reset_all_tracking_state()
        except Exception as exc:
            print(f"[Firebase] Notice resetting monitoring state: {exc}")
    return owner


# Optional remote access / security configuration
POULTRYSENSE_API_TOKEN = os.environ.get("POULTRYSENSE_API_TOKEN", "").strip()
POULTRYSENSE_REMOTE_URL = os.environ.get("POULTRYSENSE_REMOTE_URL", "").strip().rstrip("/")

# --- Gemini Alert Cooldown Configuration ---
# Each chicken owns its own cooldown window (default 900 s = 15 min), so one
# flagged bird can no longer silence Gemini for the rest of the flock. A short
# system-wide gap (default 20 s) still keeps calls from firing simultaneously.
# SMS is scan-scoped and unaffected: the farmer gets one summary when the scan ends.
GLOBAL_ALERT_COOLDOWN_SEC = float(os.environ.get("GLOBAL_ALERT_COOLDOWN_SEC", "120.0"))
GEMINI_MIN_QUERY_GAP_SEC = float(os.environ.get("GEMINI_MIN_QUERY_GAP_SEC", "6.0"))
DAYTIME_RECUMBENT_THRESHOLD_SEC = float(os.environ.get("DAYTIME_RECUMBENT_THRESHOLD_SEC", os.environ.get("STATIONARY_DURATION_THRESHOLD_SEC", "30.0")))
GEMINI_TRIGGER_STATIONARY_SEC = float(os.environ.get("POULTRYSENSE_STATIONARY_TRIGGER_SEC", "20.0"))
OBSERVATION_WINDOW = float(os.environ.get("POULTRYSENSE_OBSERVATION_WINDOW", "20.0"))
# A scanned chicken must stay Normal this long before its cumulative scan tally
# is downgraded, so the History entry matches the live monitor panel instead of
# permanently keeping a one-off flag.
SCAN_NORMAL_CLEAR_SEC = float(os.environ.get("POULTRYSENSE_SCAN_NORMAL_CLEAR_SEC", "10.0"))
# Health anomalies require multi-day individual baselines instead of live seconds/minutes alerts.
ALLOW_LIVE_SHORT_TERM_ALERTS = (
    os.environ.get("POULTRYSENSE_LIVE_SHORT_TERM_ALERTS", "0").strip().lower()
    in {"1", "true", "yes"}
)
# Optional slot scope for live anomaly tiers, e.g. "2" = Chicken #2 (blue) only.
# Slots listed here get live short-term evaluation even when it is globally off;
# every other chicken keeps baseline-only evaluation.
ANOMALY_SLOTS = {
    int(part)
    for part in os.environ.get("POULTRYSENSE_ANOMALY_SLOTS", "").replace(";", ",").split(",")
    if part.strip().isdigit()
}

# High-risk visual sickness can escalate before the normal 20 s calibration
# window, but never on a single frame. A bird whose health classifier reports
# >= 70% unhealthy must still have been observed for 10 s and be stationary for
# 10 s (see the sustained-anomaly gate below). Normal birds keep the full window.
EARLY_HIGH_RISK_UNHEALTHY_PROB = 0.70
EARLY_HIGH_RISK_OBS_WINDOW = float(
    os.environ.get("POULTRYSENSE_EARLY_HIGH_RISK_OBS_WINDOW", "10.0")
)

# Queue limits: cap memory and never send a stale frame to Gemini.
VERDICT_QUEUE_MAXSIZE = int(os.environ.get("POULTRYSENSE_VERDICT_QUEUE_MAXSIZE", "8"))
VERDICT_MAX_CROP_AGE_SEC = float(
    os.environ.get("POULTRYSENSE_VERDICT_MAX_CROP_AGE_SEC", "30.0")
)
# A failed Gemini call must not burn the full 15-minute per-bird window.
FAILED_VERDICT_RETRY_BACKOFF_SEC = float(
    os.environ.get("POULTRYSENSE_FAILED_VERDICT_BACKOFF_SEC", "60.0")
)

_last_global_alert_timestamp = 0.0
_last_global_sms_timestamp = 0.0
_last_alert_timestamp_by_id = {}   # display_id -> timestamp of that bird's last Gemini query
_global_cooldown_lock = threading.Lock()
_last_cooldown_log_time = 0.0

def is_global_cooldown_active(curr_time=None):
    """Returns True while the short system-wide gap between Gemini calls is running."""
    global _last_global_alert_timestamp
    if curr_time is None:
        curr_time = time.time()
    with _global_cooldown_lock:
        return (curr_time - _last_global_alert_timestamp) < GEMINI_MIN_QUERY_GAP_SEC

def get_global_cooldown_remaining(curr_time=None):
    """Returns remaining seconds in the short system-wide gap between Gemini calls."""
    global _last_global_alert_timestamp
    if curr_time is None:
        curr_time = time.time()
    with _global_cooldown_lock:
        elapsed = curr_time - _last_global_alert_timestamp
        return max(0.0, GEMINI_MIN_QUERY_GAP_SEC - elapsed)

def is_track_cooldown_active(track_id, curr_time=None):
    """Returns True while this specific chicken is still inside its own cooldown window."""
    if curr_time is None:
        curr_time = time.time()
    with _global_cooldown_lock:
        last = _last_alert_timestamp_by_id.get(track_id, 0.0)
        return (curr_time - last) < GLOBAL_ALERT_COOLDOWN_SEC

def get_track_cooldown_remaining(track_id, curr_time=None):
    """Returns seconds left before this chicken may be sent to Gemini again."""
    if curr_time is None:
        curr_time = time.time()
    with _global_cooldown_lock:
        last = _last_alert_timestamp_by_id.get(track_id, 0.0)
        return max(0.0, GLOBAL_ALERT_COOLDOWN_SEC - (curr_time - last))

def record_global_alert(timestamp=None, track_id=None):
    """Stamps the system-wide gap and, when given, this chicken's cooldown window."""
    global _last_global_alert_timestamp
    if timestamp is None:
        timestamp = time.time()
    with _global_cooldown_lock:
        _last_global_alert_timestamp = timestamp
        if track_id is not None:
            _last_alert_timestamp_by_id[track_id] = timestamp
            print(f"[COOLDOWN] Chicken #{track_id} cooling down for {GLOBAL_ALERT_COOLDOWN_SEC:.0f}s "
                  f"({GLOBAL_ALERT_COOLDOWN_SEC/60:.1f} min). Other chickens are unaffected.")

def record_track_alert(track_id, timestamp=None):
    """Records a Gemini query for one chicken without touching the other birds."""
    record_global_alert(timestamp=timestamp, track_id=track_id)


def record_track_failure(track_id, timestamp=None, backoff_sec=None):
    """Short retry window after a failed Gemini call.

    The per-bird window is normally the full cooldown, but a network/API
    failure is not evidence about the bird. Re-stamp the window so only
    ``backoff_sec`` remains, then let the next sustained anomaly retry.
    """
    if timestamp is None:
        timestamp = time.time()
    if backoff_sec is None:
        backoff_sec = FAILED_VERDICT_RETRY_BACKOFF_SEC
    backoff_sec = max(0.0, float(backoff_sec))
    with _global_cooldown_lock:
        # remaining = GLOBAL - (now - last)  ->  last = now - (GLOBAL - backoff)
        _last_alert_timestamp_by_id[track_id] = timestamp - max(
            0.0, GLOBAL_ALERT_COOLDOWN_SEC - backoff_sec
        )


def verdict_request_is_stale(enqueued_at, now=None, max_age=None):
    """True when a queued crop is too old to be worth sending to Gemini."""
    if now is None:
        now = time.time()
    if max_age is None:
        max_age = VERDICT_MAX_CROP_AGE_SEC
    return (float(now) - float(enqueued_at)) > float(max_age)


def evaluation_window_open(elapsed_obs, unhealthy_prob, is_sim=False):
    """Whether the anomaly/Gemini gate may open for this bird this frame.

    Normal birds keep the full OBSERVATION_WINDOW calibration. A bird whose
    classifier already reports >= 70% unhealthy may open at the shorter
    early high-risk window. Simulation keeps its existing observation gate.
    """
    # Simulation keeps its existing gate; the 4 s simulator thresholds below
    # only apply after the observation window has opened.
    if is_sim:
        return elapsed_obs >= OBSERVATION_WINDOW
    if (
        unhealthy_prob is not None
        and unhealthy_prob >= EARLY_HIGH_RISK_UNHEALTHY_PROB
    ):
        return elapsed_obs >= EARLY_HIGH_RISK_OBS_WINDOW
    return elapsed_obs >= OBSERVATION_WINDOW

def reset_global_cooldown():
    """Clears every cooldown: the system-wide gap and all per-chicken windows."""
    global _last_global_alert_timestamp, _last_global_sms_timestamp
    with _global_cooldown_lock:
        _last_global_alert_timestamp = 0.0
        _last_global_sms_timestamp = 0.0
        _last_alert_timestamp_by_id.clear()
        print("[COOLDOWN] All Gemini cooldowns reset.")

def get_cloud_sms_settings():
    """Fetches real-time SMS alert preferences configured by the farmer in the Android app."""
    if requests is None:
        return None
    try:
        url = f"{FIREBASE_DATABASE_URL}/system_control/sms_alert_settings.json"
        resp = requests.get(url, timeout=3)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return None

_last_climate_poll_time = 0.0

def _climate_poller_worker():
    """Background thread that refreshes Firebase sensor data every 15s without touching the detection loop."""
    global latest_sensor_data, _last_climate_poll_time
    while True:
        try:
            time.sleep(15.0)
            now = time.time()
            # Only poll if ESP32 hasn't sent local data recently (within 30s)
            if now - latest_sensor_data.get("last_updated", 0.0) < 30.0:
                continue
            if requests is not None:
                resp = requests.get(f"{FIREBASE_DATABASE_URL}/sensor_data.json", timeout=3)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        live = data.get("live") if isinstance(data.get("live"), dict) else data
                        raw_t = live.get("temperature") or live.get("temp")
                        raw_h = live.get("humidity") or live.get("hum")
                        if raw_t is not None:
                            latest_sensor_data["temperature"] = float(raw_t)
                        if raw_h is not None:
                            latest_sensor_data["humidity"] = float(raw_h)
                        latest_sensor_data["last_updated"] = now
        except Exception:
            pass

_climate_thread = threading.Thread(target=_climate_poller_worker, daemon=True)
_climate_thread.start()

def get_current_climate():
    """Returns (temperature, humidity, climate_str) from in-memory sensor cache.
    Zero network latency, 100% non-blocking for real-time AI inference.
    """
    global latest_sensor_data
    t = latest_sensor_data.get("temperature")
    h = latest_sensor_data.get("humidity")

    if t is not None and h is not None:
        return t, h, f"{t:.1f}°C • {h:.1f}% Hum"
    elif t is not None:
        return t, None, f"{t:.1f}°C"
    elif h is not None:
        return None, h, f"{h:.1f}% Hum"
    else:
        return None, None, "Unavailable"

def _normalize_phone_e164(phone):
    """Normalize local PH mobile numbers (e.g. 09451904171) to E.164 (+639451904171)."""
    raw = str(phone or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(r"[\s\-()]+", "", raw)
    if re.fullmatch(r"09\d{9}", cleaned):
        return "+63" + cleaned[1:]
    if re.fullmatch(r"639\d{9}", cleaned):
        return "+" + cleaned
    return cleaned


def _resolve_sms_gate_url(raw_url):
    """Normalize a local or cloud sms-gate.app URL to its message endpoint."""
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/message") or url.endswith("/messages"):
        return url
    if "/3rdparty/v1" in url:
        return f"{url}/messages"
    return f"{url}/message"


def _dispatch_sms(sms_body, enforce_cooldown=True):
    """Send a single SMS through Android SMS Gateway (sms-gate.app).

    Supports both Local Server mode (e.g. http://<phone-ip>:8080/message) and
    Cloud Server mode (https://api.sms-gate.app/3rdparty/v1/messages).
    Honours the farmer's in-app SMS switch and phone number, falling back to the
    .env configuration. Returns True only when the gateway accepted the message.
    """
    global _last_global_sms_timestamp
    try:
        if requests is None:
            print("[SMS] Notice: requests library not available. Skipping SMS.")
            return False

        curr_time = time.time()
        if enforce_cooldown:
            with _global_cooldown_lock:
                if _last_global_sms_timestamp > 0.0 and (curr_time - _last_global_sms_timestamp) < GLOBAL_ALERT_COOLDOWN_SEC:
                    rem = int(GLOBAL_ALERT_COOLDOWN_SEC - (curr_time - _last_global_sms_timestamp))
                    print(f"[SMS] Global alert cooldown active ({rem}s remaining). Skipping duplicate SMS dispatch.")
                    return False

        gate_url = _resolve_sms_gate_url(os.environ.get("SMS_GATE_URL", ""))
        gate_user = os.environ.get("SMS_GATE_USERNAME", "").strip()
        gate_pass = os.environ.get("SMS_GATE_PASSWORD", "").strip()
        sim_raw = os.environ.get("SMS_GATE_SIM_NUMBER", "").strip()
        device_id = os.environ.get("SMS_GATE_DEVICE_ID", "").strip()
        to_number = _normalize_phone_e164(os.environ.get("FARMER_ALERT_PHONE_NUMBER", ""))

        # Check real-time settings configured by the farmer in the Android app
        cloud_settings = get_cloud_sms_settings()
        if cloud_settings:
            if cloud_settings.get("sms_alerts_enabled") is False:
                print("[SMS] Notice: SMS alerts toggled OFF by farmer in Android app. Skipping dispatch.")
                return False
            app_phone = _normalize_phone_e164(cloud_settings.get("farmer_phone_number") or "")
            if app_phone:
                to_number = app_phone

        if not (gate_url and gate_user and gate_pass and to_number):
            print("[SMS] Notice: sms-gate.app credentials or recipient phone number not configured. SMS skipped.")
            return False

        payload = {
            "textMessage": {"text": sms_body},
            "phoneNumbers": [to_number],
        }
        if sim_raw:
            try:
                payload["simNumber"] = int(sim_raw)
            except ValueError:
                print(f"[SMS] Notice: Invalid SMS_GATE_SIM_NUMBER '{sim_raw}', ignoring.")
        if device_id:
            payload["deviceId"] = device_id

        resp = requests.post(
            gate_url,
            json=payload,
            auth=(gate_user, gate_pass),
            timeout=10,
        )
        if not (200 <= resp.status_code < 300):
            print(f"[SMS] ⚠ sms-gate.app returned HTTP {resp.status_code}: {resp.text[:200]}")
            return False

        msg_id = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                msg_id = str(data.get("id") or data.get("state") or "").strip()
        except Exception:
            pass

        with _global_cooldown_lock:
            _last_global_sms_timestamp = curr_time
        suffix = f" (id/state: {msg_id})" if msg_id else ""
        print(f"[SMS] ✓ Dispatched via sms-gate.app to {to_number}{suffix}")
        return True
    except Exception as e:
        print(f"[SMS] ⚠ Failed to dispatch SMS via sms-gate.app: {e}")
        return False


# ─── Session Video Recorder & Multi-Day Batch State ──────────────────────────
RECORDINGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings")
os.makedirs(RECORDINGS_DIR, exist_ok=True)
CRITICAL_IMMOBILE_SEC = float(os.environ.get("POULTRYSENSE_CRITICAL_IMMOBILE_SEC", "90.0"))


class _SessionVideoRecorder:
    """Non-blocking background MP4 recorder for daily monitoring sessions."""

    def __init__(self):
        self._lock = threading.Lock()
        self._queue = None
        self._thread = None
        self._stop_event = threading.Event()
        self._file_path = ""
        self._rel_path = ""
        self._writer = None
        self._fps = 10.0
        self._last_write_ts = 0.0

    def start(self, batch_id, day_number):
        self.stop()
        safe_batch = re.sub(r"[^a-zA-Z0-9_-]", "_", str(batch_id or "batch_default"))
        batch_dir = os.path.join(RECORDINGS_DIR, safe_batch)
        os.makedirs(batch_dir, exist_ok=True)
        ts_str = time.strftime("%Y%m%d_%H%M%S")
        filename = f"day_{int(day_number or 1)}_{ts_str}.mp4"
        full_path = os.path.join(batch_dir, filename)
        rel_path = f"{safe_batch}/{filename}"

        with self._lock:
            self._file_path = full_path
            self._rel_path = rel_path
            self._stop_event.clear()
            self._queue = queue.Queue(maxsize=45)
            self._last_write_ts = 0.0
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()
        print(f"[RECORDING] Started local session video: {rel_path}")
        return rel_path

    def enqueue(self, frame):
        q = self._queue
        if q is None or self._stop_event.is_set() or frame is None:
            return
        now = time.time()
        # Cap recording at ~10 FPS to keep 4-7 hour files manageable on disk
        if now - self._last_write_ts < (1.0 / self._fps):
            return
        self._last_write_ts = now
        try:
            q.put_nowait(frame.copy())
        except queue.Full:
            pass

    def _worker(self):
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        while not self._stop_event.is_set() or (self._queue is not None and not self._queue.empty()):
            try:
                frame = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                if self._writer is None:
                    h, w = frame.shape[:2]
                    self._writer = cv2.VideoWriter(self._file_path, fourcc, self._fps, (w, h))
                if self._writer is not None and self._writer.isOpened():
                    self._writer.write(frame)
            except Exception as e:
                print(f"[RECORDING] Write error: {e}")
        if self._writer is not None:
            try:
                self._writer.release()
            except Exception:
                pass
            self._writer = None

    def stop(self):
        with self._lock:
            self._stop_event.set()
            t = self._thread
            rel = self._rel_path
            full = self._file_path
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        with self._lock:
            self._queue = None
            self._file_path = ""
            self._rel_path = ""
        if not full or not os.path.exists(full) or os.path.getsize(full) == 0:
            return "", ""
        if rel:
            print(f"[RECORDING] Saved session video: {rel}")
        return full, rel


_session_recorder = _SessionVideoRecorder()
_critical_immobile_alerted = set()  # per-bird deduplication within a scan


def _upload_video_to_firebase_storage(local_path, rel_path):
    """Best-effort upload to Firebase Storage if POULTRYSENSE_FIREBASE_BUCKET is configured."""
    bucket = os.environ.get("POULTRYSENSE_FIREBASE_BUCKET", "").strip()
    if not bucket or requests is None or not local_path or not os.path.exists(local_path):
        return ""
    try:
        encoded = requests.utils.quote(f"recordings/{rel_path}", safe="")
        url = f"https://firebasestorage.googleapis.com/v0/b/{bucket}/o?uploadType=media&name={encoded}"
        with open(local_path, "rb") as f:
            resp = requests.post(url, headers={"Content-Type": "video/mp4"}, data=f, timeout=60)
        if resp.status_code in (200, 201):
            token = resp.json().get("downloadTokens", "")
            dl_url = f"https://firebasestorage.googleapis.com/v0/b/{bucket}/o/{encoded}?alt=media"
            if token:
                dl_url += f"&token={token}"
            print(f"[Firebase Storage] Uploaded session video: {dl_url}")
            return dl_url
    except Exception as e:
        print(f"[Firebase Storage] Upload skipped/failed: {e}")
    return ""


# ─── Scan session summary ────────────────────────────────────────────────────
# One SMS per completed scan. Per-bird messages are no longer sent mid-scan; the
# farmer gets a single tally when the app reports the scan finished.
_scan_lock = threading.Lock()
_scan_state = {
    "active": False,
    "started_at": 0.0,
    "batch_id": "",
    "day_number": 1,
    "duration_hours": 4,
    "seen_ids": set(),
    "warning_ids": set(),
    "alert_ids": set(),
    "critical_immobile_ids": set(),
    "chickens": {},  # {track_id: {chicken_id, anomaly_score, anomaly_tier, behavior, gemini_summary}}
    "behavior_counts": Counter(),
    "feeding_duration_sec": 0.0,
    "drinking_duration_sec": 0.0,
    "feeding_events": 0,
    "drinking_events": 0,
    "motion_sum": 0.0,
    "sample_count": 0,
    "video_rel_path": "",
    "prev_baseline": None,
}

# Observation clock for the current scan. Kept separate from track_first_seen so
# display IDs survive a scan while every bird still gets a fresh 15 s calibration.
_scan_observation_epoch = 0.0


def get_observed_seconds(display_id, curr_time):
    """Seconds this bird has been observed in the current scan window."""
    first_seen = track_first_seen.get(display_id, curr_time)
    return max(0.0, curr_time - max(first_seen, _scan_observation_epoch))


def scan_start(batch_id="", day_number=1, duration_hours=4, prev_baseline=None):
    """Begin a scan window. Clears the previous tally, bird evidence, starts local video recording, and resets active_alerts in DB."""
    # A new scan must belong to the currently signed-in account. If the app
    # switched accounts, drop the previous account's live monitoring state
    # before recording anything.
    sync_runtime_alert_owner(force=True)
    eff_batch = str(batch_id or f"batch_{int(time.time())}").strip()
    eff_day = int(day_number or 1)
    eff_hours = int(duration_hours or 4)
    rel_path = _session_recorder.start(eff_batch, eff_day)

    with _scan_lock:
        _scan_state["active"] = True
        _scan_state["started_at"] = time.time()
        _scan_state["batch_id"] = eff_batch
        _scan_state["day_number"] = eff_day
        _scan_state["duration_hours"] = eff_hours
        _scan_state["prev_baseline"] = prev_baseline if isinstance(prev_baseline, dict) else None
        _scan_state["seen_ids"] = set()
        _scan_state["warning_ids"] = set()
        _scan_state["alert_ids"] = set()
        _scan_state["critical_immobile_ids"] = set()
        _scan_state["chickens"] = {}
        _scan_state["behavior_counts"] = Counter()
        _scan_state["feeding_duration_sec"] = 0.0
        _scan_state["drinking_duration_sec"] = 0.0
        _scan_state["feeding_events"] = 0
        _scan_state["drinking_events"] = 0
        _scan_state["motion_sum"] = 0.0
        _scan_state["sample_count"] = 0
        _scan_state["video_rel_path"] = rel_path
    _critical_immobile_alerted.clear()

    # Fresh evidence for the new scan, but keep each chicken's persistent ID,
    # auto-assigned color, visual characteristics, and established baseline.
    global _scan_observation_epoch
    _scan_observation_epoch = time.time()

    try:
        restore_monitoring_state_from_firebase()
        restore_zones_from_firebase()
    except Exception:
        pass

    if monitoring_service is not None:
        try:
            monitoring_service.start_scan(
                eff_batch,
                eff_day,
                eff_hours,
                timestamp=_scan_observation_epoch,
            )
        except Exception as exc:
            print(f"[MONITOR] Notice starting persistent scan: {exc}")

    behavior_history.records.clear()
    behavior_history.baselines.clear()
    track_histories.clear()
    track_motion_windows.clear()
    track_stationary_duration.clear()
    track_classifications.clear()
    track_last_hist_time.clear()

    # Reset active_alerts in Firebase Realtime Database for the new scan session
    if monitoring_service is not None and not ALLOW_LIVE_SHORT_TERM_ALERTS:
        try:
            with monitoring_service._lock:
                monitoring_service.alerts._data["alerts"] = {}
                monitoring_service.alerts.save(force=True)
        except Exception:
            pass
    if requests is not None:
        try:
            requests.delete(scoped_alert_url("active_alerts"), timeout=3)
            requests.delete(scoped_alert_url("persistent_alerts"), timeout=3)
            with _persistent_alert_sync_lock:
                _persistent_alert_synced_ids.clear()
                _persistent_alert_payload_cache.clear()
            print("[Firebase] ✓ Cleared this account's active_alerts and persistent_alerts nodes for fresh scan.")
        except Exception as e:
            print(f"[Firebase] Notice clearing alert nodes: {e}")

    print("[SCAN] Session started — per-bird evidence cleared; cumulative details active.")


def scan_record(det):
    """Track unique birds seen, and maintain cumulative details & day baseline metrics during this scan."""
    if det.get("identity_uncertain"):
        return
    with _scan_lock:
        if not _scan_state["active"]:
            return
        track_id = int(det.get("track_id") or 0)
        if track_id <= 0 or track_id > MAX_TRACKED_CHICKENS:
            return
        if track_id not in _scan_state["seen_ids"] and len(_scan_state["seen_ids"]) >= MAX_TRACKED_CHICKENS:
            return
        tier = det.get("anomaly_tier", "Normal")
        curr_score = det.get("anomaly_score", 0)
        curr_summary = det.get("gemini_summary", "")
        curr_behavior = (det.get("behavior", "") or "stand").lower()
        if curr_behavior in ("recumbent", "resting", "sleep", "sleeping", "sit", "sitting"):
            curr_behavior = "rest"
        gemini_verified = det.get("gemini_verified", False)
        curr_motion = float(det.get("motion", 0.0) or 0.0)

        _scan_state["seen_ids"].add(track_id)
        _scan_state["behavior_counts"][curr_behavior] += 1
        _scan_state["motion_sum"] += curr_motion
        _scan_state["sample_count"] += 1
        if det.get("critical_immobility"):
            _scan_state["critical_immobile_ids"].add(track_id)

        # Gemini is the definitive authority: if Gemini verified Normal, clear from warnings/alerts
        if gemini_verified and tier == "Normal":
            _scan_state["warning_ids"].discard(track_id)
            _scan_state["alert_ids"].discard(track_id)
        elif tier == "Suspicious":
            _scan_state["warning_ids"].add(track_id)
            _scan_state["alert_ids"].discard(track_id)
        elif tier == "High Concern":
            _scan_state["alert_ids"].add(track_id)
            _scan_state["warning_ids"].discard(track_id)

        tier_weights = {"Normal": 0, "Monitor": 1, "Suspicious": 2, "High Concern": 3}
        existing = _scan_state["chickens"].get(track_id)
        now_zone_ts = time.time()

        if existing is None:
            existing = {
                "chicken_id": track_id,
                "identity_id": det.get("identity_id") or "",
                "visual_summary": det.get("visual_summary") or "",
                "baseline_status": det.get("baseline_status") or "",
                "anomaly_score": curr_score,
                "anomaly_tier": tier,
                "behavior": curr_behavior,
                "gemini_summary": curr_summary,
                "sample_count": 0,
                "eating_samples": 0,
                "drinking_samples": 0,
                "feeding_duration_sec": 0.0,
                "drinking_duration_sec": 0.0,
                "feeding_events": 0,
                "drinking_events": 0,
                "walk_pct": 0.0,
                "peck_pct": 0.0,
                "rest_pct": 0.0,
                "stand_pct": 0.0,
                "avg_motion": 0.0,
                "_in_feeder": False,
                "_in_waterer": False,
                "_normal_sec": 0.0,
                "_last_zone_ts": now_zone_ts,
            }
            _scan_state["chickens"][track_id] = existing
            dt_zone = 0.0
        else:
            prev_zone_ts = float(existing.get("_last_zone_ts") or now_zone_ts)
            dt_zone = min(2.0, max(0.0, now_zone_ts - prev_zone_ts))
            existing["_last_zone_ts"] = now_zone_ts
            if det.get("identity_id"):
                existing["identity_id"] = det.get("identity_id")
            if det.get("visual_summary"):
                existing["visual_summary"] = det.get("visual_summary") or ""
            if det.get("baseline_status"):
                existing["baseline_status"] = det.get("baseline_status") or ""
            for _metric in ("walk_pct", "peck_pct", "rest_pct", "stand_pct", "avg_motion"):
                if det.get(_metric) is not None:
                    existing[_metric] = det.get(_metric)
            # If Gemini has rendered an authoritative verdict, override prior heuristic scores
            if gemini_verified:
                existing["anomaly_tier"] = tier
                existing["anomaly_score"] = curr_score
            else:
                if curr_score > existing.get("anomaly_score", 0):
                    existing["anomaly_score"] = curr_score
                if tier_weights.get(tier, 0) > tier_weights.get(existing.get("anomaly_tier", "Normal"), 0):
                    existing["anomaly_tier"] = tier
            if curr_summary:
                existing["gemini_summary"] = curr_summary
            if curr_behavior:
                existing["behavior"] = curr_behavior

            # Keep the History tally in step with the live monitor panel: once the
            # bird has been Normal (and not critically immobile) for
            # SCAN_NORMAL_CLEAR_SEC, drop the earlier flag instead of keeping it
            # for the whole scan.
            if tier == "Normal" and not det.get("critical_immobility"):
                existing["_normal_sec"] = float(existing.get("_normal_sec", 0.0) or 0.0) + dt_zone
                if existing["_normal_sec"] >= SCAN_NORMAL_CLEAR_SEC:
                    existing["anomaly_tier"] = "Normal"
                    existing["anomaly_score"] = 0
                    existing["gemini_summary"] = ""
                    _scan_state["warning_ids"].discard(track_id)
                    _scan_state["alert_ids"].discard(track_id)
            else:
                existing["_normal_sec"] = 0.0

        existing["sample_count"] = int(existing.get("sample_count", 0)) + 1
        if curr_behavior in ("eating", "eat", "feed", "feeding"):
            existing["eating_samples"] = int(existing.get("eating_samples", 0)) + 1
            existing["feeding_duration_sec"] = float(existing.get("feeding_duration_sec", 0.0)) + dt_zone
            _scan_state["feeding_duration_sec"] = float(_scan_state.get("feeding_duration_sec", 0.0)) + dt_zone
            if not existing.get("_in_feeder", False):
                existing["_in_feeder"] = True
                existing["feeding_events"] = int(existing.get("feeding_events", 0)) + 1
                _scan_state["feeding_events"] = int(_scan_state.get("feeding_events", 0)) + 1
        else:
            existing["_in_feeder"] = False

        if curr_behavior in ("drinking", "drink"):
            existing["drinking_samples"] = int(existing.get("drinking_samples", 0)) + 1
            existing["drinking_duration_sec"] = float(existing.get("drinking_duration_sec", 0.0)) + dt_zone
            _scan_state["drinking_duration_sec"] = float(_scan_state.get("drinking_duration_sec", 0.0)) + dt_zone
            if not existing.get("_in_waterer", False):
                existing["_in_waterer"] = True
                existing["drinking_events"] = int(existing.get("drinking_events", 0)) + 1
                _scan_state["drinking_events"] = int(_scan_state.get("drinking_events", 0)) + 1
        else:
            existing["_in_waterer"] = False


def send_scan_summary_sms(barn_name, total, warnings, alerts, duration_sec=0.0):
    """Single end-of-scan SMS when any bird is flagged (warnings or alerts)."""
    warnings_n = int(warnings or 0)
    alerts_n = int(alerts or 0)
    if warnings_n <= 0 and alerts_n <= 0:
        print("[SMS] Scan complete with no flagged birds — skipping summary SMS to save credits.")
        return False

    _, _, climate_str = get_current_climate()
    # Keep SMS purely GSM-7 ASCII (no ° or •) to avoid multi-segment UCS-2 encoding.
    climate_sms = climate_str.replace("°", "").replace("•", "|") if climate_str else ""
    climate_line = f"Climate: {climate_sms}\n" if climate_sms and climate_sms != "Unavailable" else ""

    barn = (barn_name or "Barn").strip()
    mins = int(round(duration_sec / 60.0)) if duration_sec else 0
    duration_line = f"Duration: {mins} min\n" if mins > 0 else ""

    action = "Inspect alert birds now" if alerts_n > 0 else "Review warning birds"

    sms_body = (
        f"[PoultrySense SCAN ALERT]\n"
        f"Barn: {barn}\n"
        f"Birds scanned: {total}\n"
        f"Warnings: {warnings_n}\n"
        f"Alerts: {alerts_n}\n"
        f"{duration_line}"
        f"{climate_line}"
        f"Action: {action}"
    )
    # Flagged scan summaries are user-initiated and bounded, so the alert
    # cooldown does not apply — every scan with warnings/alerts gets reported.
    return _dispatch_sms(sms_body, enforce_cooldown=False)


def scan_stop(barn_name=""):
    """End the scan window, finalize video & day baseline, send one summary SMS, and return the tally."""
    full_vid_path, rel_vid_path = _session_recorder.stop()

    with _scan_lock:
        was_active = _scan_state["active"]
        total = len(_scan_state["seen_ids"])
        warnings = len(_scan_state["warning_ids"])
        alerts = len(_scan_state["alert_ids"])
        critical_immobile_count = len(_scan_state["critical_immobile_ids"])
        started = _scan_state["started_at"]
        batch_id = _scan_state.get("batch_id", "")
        day_number = _scan_state.get("day_number", 1)
        duration_hours = _scan_state.get("duration_hours", 4)
        behavior_counts = Counter(_scan_state["behavior_counts"])
        feeding_duration_sec = round(float(_scan_state.get("feeding_duration_sec", 0.0) or 0.0), 1)
        drinking_duration_sec = round(float(_scan_state.get("drinking_duration_sec", 0.0) or 0.0), 1)
        feeding_events = int(_scan_state.get("feeding_events", 0) or 0)
        drinking_events = int(_scan_state.get("drinking_events", 0) or 0)
        motion_sum = _scan_state["motion_sum"]
        sample_count = _scan_state["sample_count"]
        prev_baseline = _scan_state.get("prev_baseline")
        chickens_copy = []
        for ch_entry in _scan_state["chickens"].values():
            cleaned = {k: v for k, v in ch_entry.items() if not str(k).startswith("_")}
            ch_samples = max(1, int(cleaned.get("sample_count", 0) or 0))
            cleaned["eating_pct"] = round((int(cleaned.get("eating_samples", 0) or 0) / ch_samples) * 100.0, 1)
            cleaned["drinking_pct"] = round((int(cleaned.get("drinking_samples", 0) or 0) / ch_samples) * 100.0, 1)
            cleaned["feeding_duration_sec"] = round(float(cleaned.get("feeding_duration_sec", 0.0) or 0.0), 1)
            cleaned["drinking_duration_sec"] = round(float(cleaned.get("drinking_duration_sec", 0.0) or 0.0), 1)
            cleaned["feeding_events"] = int(cleaned.get("feeding_events", 0) or 0)
            cleaned["drinking_events"] = int(cleaned.get("drinking_events", 0) or 0)
            chickens_copy.append(cleaned)
        _scan_state["active"] = False
        _scan_state["started_at"] = 0.0
        _scan_state["seen_ids"] = set()
        _scan_state["warning_ids"] = set()
        _scan_state["alert_ids"] = set()
        _scan_state["critical_immobile_ids"] = set()
        _scan_state["chickens"] = {}
        _scan_state["behavior_counts"] = Counter()
        _scan_state["feeding_duration_sec"] = 0.0
        _scan_state["drinking_duration_sec"] = 0.0
        _scan_state["feeding_events"] = 0
        _scan_state["drinking_events"] = 0
        _scan_state["motion_sum"] = 0.0
        _scan_state["sample_count"] = 0
        _scan_state["video_rel_path"] = ""
        _scan_state["prev_baseline"] = None

    if not was_active:
        # No /scan/start was seen (older app build) — fall back to the live frame.
        with frame_lock:
            total = latest_status.get("flock_count", 0)
            warnings = latest_status.get("warning_count", 0)
            alerts = latest_status.get("unhealthy_count", 0)
            chickens_copy = [
                {
                    "chicken_id": d["track_id"],
                    "anomaly_score": d.get("anomaly_score", 0),
                    "anomaly_tier": d.get("anomaly_tier", "Normal"),
                    "behavior": d.get("behavior", ""),
                    "gemini_summary": d.get("gemini_summary", "")
                }
                for d in latest_status.get("detections", [])
            ]

    duration = max(0.0, time.time() - started) if started else 0.0

    # Compute Day Baseline percentages
    total_samples = max(1, sample_count)
    walk_pct = round((behavior_counts.get("walk", 0) / total_samples) * 100.0, 1)
    eating_count = behavior_counts.get("eating", 0) + behavior_counts.get("eat", 0) + behavior_counts.get("feed", 0) + behavior_counts.get("feeding", 0)
    drinking_count_samples = behavior_counts.get("drinking", 0) + behavior_counts.get("drink", 0)
    eating_pct = round((eating_count / total_samples) * 100.0, 1)
    drinking_pct = round((drinking_count_samples / total_samples) * 100.0, 1)
    peck_pct = round(
        (behavior_counts.get("peck", 0) + eating_count + drinking_count_samples) / total_samples * 100.0,
        1,
    )
    rest_pct = round(
        (
            behavior_counts.get("rest", 0)
            + behavior_counts.get("sleep", 0)
            + behavior_counts.get("resting", 0)
            + behavior_counts.get("recumbent", 0)
        ) / total_samples * 100.0,
        1,
    )
    stand_pct = round((behavior_counts.get("stand", 0) / total_samples) * 100.0, 1)
    recumbent_pct = 0.0
    avg_motion = round(motion_sum / total_samples, 2) if sample_count > 0 else 0.0
    dominant_behavior = behavior_counts.most_common(1)[0][0] if behavior_counts else "stand"
    active_today = round(walk_pct + peck_pct, 1)

    # Finalize persistent multi-day monitoring & baseline evaluation FIRST so scan
    # verdicts use completed multi-day baselines rather than short seconds/minutes.
    monitoring_result = {}
    if monitoring_service is not None:
        try:
            monitoring_result = monitoring_service.finish_scan(timestamp=time.time())
            threading.Thread(
                target=sync_monitoring_state_to_firebase, args=(True,), daemon=True
            ).start()
        except Exception as exc:
            print(f"[MONITOR] Notice finishing persistent scan: {exc}")

    baseline_updates = (monitoring_result.get("baseline_updates") or {}) if isinstance(monitoring_result, dict) else {}

    # Enrich the saved per-session chicken entries with the monitoring day's own
    # per-identity baseline. Without this, History records 0% walk/peck/stand/rest
    # even though the monitoring engine measured them for every chicken.
    if monitoring_service is not None and isinstance(monitoring_result, dict):
        day_identities = ((monitoring_result.get("day") or {}).get("identities") or {})
        for ch_entry in chickens_copy:
            rec = day_identities.get(ch_entry.get("identity_id") or "")
            if not isinstance(rec, dict):
                continue
            bp = rec.get("behavior_pct") or {}
            if isinstance(bp, dict) and bp:
                ch_entry["walk_pct"] = round(float(bp.get("walk", 0.0) or 0.0), 1)
                ch_entry["peck_pct"] = round(float(bp.get("peck", 0.0) or 0.0), 1)
                ch_entry["rest_pct"] = round(float(bp.get("rest", 0.0) or 0.0), 1)
                ch_entry["stand_pct"] = round(float(bp.get("stand", 0.0) or 0.0), 1)
            if rec.get("avg_motion") is not None:
                ch_entry["avg_motion"] = round(float(rec.get("avg_motion") or 0.0), 2)
            if rec.get("eating_pct") is not None:
                ch_entry["eating_pct"] = round(float(rec.get("eating_pct") or 0.0), 1)
            if rec.get("drinking_pct") is not None:
                ch_entry["drinking_pct"] = round(float(rec.get("drinking_pct") or 0.0), 1)

    # Fold the alert states seen during this scan into the saved chicken entries:
    # a session must not report Normal for a bird that was actually alerted
    # (e.g. critical immobility) while it ran. The worst state of the session wins.
    alert_state_weight = {"Healthy": 0, "Monitor": 1, "Needs Attention": 2, "Critical Alert": 3}
    alert_tier_map = {
        "Critical Alert": ("High Concern", 85),
        "Needs Attention": ("Suspicious", 68),
        "Monitor": ("Monitor", 40),
    }
    tier_rank = {"Normal": 0, "Monitor": 1, "Suspicious": 2, "High Concern": 3}
    worst_alert = {}
    worst_alert_reason = {}
    if isinstance(monitoring_result, dict):
        for iid, events in (monitoring_result.get("alert_transitions") or {}).items():
            for ev in events:
                st = ev.get("state") or ev.get("to") or "Healthy"
                if alert_state_weight.get(st, 0) >= alert_state_weight.get(worst_alert.get(iid, "Healthy"), 0):
                    worst_alert[iid] = st
                    if ev.get("reason"):
                        worst_alert_reason[iid] = ev.get("reason")
        for iid, rec in ((monitoring_result.get("day") or {}).get("identities") or {}).items():
            st = rec.get("final_state") or "Healthy"
            if alert_state_weight.get(st, 0) > alert_state_weight.get(worst_alert.get(iid, "Healthy"), 0):
                worst_alert[iid] = st

    def apply_alert_states(entries):
        """Raise recorded tiers to the alert severity seen during the scan."""
        for entry in entries:
            iid = entry.get("identity_id") or ""
            alert_tier, alert_score = alert_tier_map.get(worst_alert.get(iid, ""), (None, 0))
            if alert_tier and tier_rank.get(alert_tier, 0) > tier_rank.get(entry.get("anomaly_tier", "Normal"), 0):
                entry["anomaly_tier"] = alert_tier
                entry["anomaly_score"] = alert_score
                if worst_alert_reason.get(iid) and not (entry.get("gemini_summary") or "").strip():
                    entry["gemini_summary"] = f"Monitoring alert: {worst_alert_reason[iid]}"
        return (
            sum(1 for e in entries if e.get("anomaly_tier") == "High Concern"),
            sum(1 for e in entries if e.get("anomaly_tier") == "Suspicious"),
        )

    if baseline_updates and not ALLOW_LIVE_SHORT_TERM_ALERTS:
        # Authoritative multi-day baseline verdict per monitored chicken
        base_alerts = 0
        base_warnings = 0
        base_critical = 0
        alert_summaries = []
        warning_summaries = []
        min_consec_collected = None
        req_days_target = 1
        incomplete_seen = False

        updates_by_identity = {}
        for iid, upd in baseline_updates.items():
            updates_by_identity[iid] = upd
            cmp_res = upd.get("comparison") or {}
            upd_meta = upd.get("update") or {}
            req_days_target = int(cmp_res.get("min_days") or upd_meta.get("required_days") or 1)
            consec_d = int(cmp_res.get("consecutive_days", upd_meta.get("consecutive_days", 0)) or 0)
            if min_consec_collected is None or consec_d < min_consec_collected:
                min_consec_collected = consec_d
            if cmp_res.get("reason") == "monitoring_day_incomplete":
                incomplete_seen = True
            if cmp_res.get("ready"):
                v = cmp_res.get("verdict")
                c_cls = cmp_res.get("classification", "")
                if v == "Needs Attention":
                    base_alerts += 1
                    if c_cls == "Critical":
                        base_critical += 1
                    if cmp_res.get("summary"):
                        alert_summaries.append(cmp_res["summary"])
                elif v == "Monitor":
                    base_warnings += 1
                    if cmp_res.get("summary"):
                        warning_summaries.append(cmp_res["summary"])

        alerts = base_alerts
        warnings = base_warnings

        for ch_entry in chickens_copy:
            iid = ch_entry.get("identity_id") or ""
            upd = updates_by_identity.get(iid) or {}
            cmp_res = upd.get("comparison") or {}
            upd_meta = upd.get("update") or {}
            if cmp_res.get("ready") and cmp_res.get("verdict") == "Needs Attention":
                ch_entry["anomaly_tier"] = "High Concern" if cmp_res.get("classification") == "Critical" else "Suspicious"
                ch_entry["anomaly_score"] = 85 if cmp_res.get("classification") == "Critical" else 68
                ch_entry["baseline_status"] = "established"
                if cmp_res.get("summary"):
                    ch_entry["gemini_summary"] = cmp_res["summary"]
            elif cmp_res.get("ready") and cmp_res.get("verdict") == "Monitor":
                ch_entry["anomaly_tier"] = "Monitor"
                ch_entry["anomaly_score"] = 40
                ch_entry["baseline_status"] = "established"
            else:
                ch_entry["anomaly_tier"] = "Normal"
                ch_entry["anomaly_score"] = 0
                ch_entry["baseline_status"] = upd_meta.get("baseline_status", ch_entry.get("baseline_status") or "collecting")
                if cmp_res.get("explanation"):
                    ch_entry["gemini_summary"] = cmp_res["explanation"]

        # A bird that was alerted during the scan must not be saved as Normal:
        # the recorded tier follows the alert, and the counts follow the tiers
        # so the session header and the History list agree.
        alert_entries, warning_entries = apply_alert_states(chickens_copy)
        base_alerts = max(base_alerts, alert_entries)
        base_warnings = max(base_warnings, warning_entries)
        alerts = base_alerts
        warnings = base_warnings

        if base_critical > 0:
            day_verdict = "Critical Alert"
            verdict_reason = alert_summaries[0] if alert_summaries else f"{base_critical} bird(s) deviated critically from established baseline"
        elif base_alerts > 0:
            day_verdict = "Action Needed"
            verdict_reason = alert_summaries[0] if alert_summaries else f"{base_alerts} bird(s) showed multi-day baseline deviation"
        elif base_warnings > 0:
            day_verdict = "Monitor Closely"
            verdict_reason = warning_summaries[0] if warning_summaries else f"{base_warnings} bird(s) showed mild baseline shift"
        elif total > 0:
            day_verdict = "Healthy"
            if incomplete_seen and (min_consec_collected or 0) < req_days_target:
                verdict_reason = (
                    f"Behavior saved to Firebase ({min_consec_collected or 0}/{req_days_target} learned baseline). "
                    "Needs >=1.0h monitoring before day-level baseline anomaly comparison."
                )
            elif (min_consec_collected or 0) < req_days_target:
                verdict_reason = (
                    f"Learning individual baseline ({min_consec_collected or 0}/{req_days_target} baseline(s)) — "
                    "recorded to Firebase; anomaly detection activates once a baseline day is saved."
                )
            else:
                verdict_reason = (
                    f"Behavior saved ({min_consec_collected or 0} baseline(s) recorded). "
                    "Monitoring session < 1.0h; day-level comparison runs on full monitoring sessions."
                    if incomplete_seen
                    else f"Behavior consistent with learned baseline (Active {active_today}%, dominant: {dominant_behavior})"
                )
        else:
            day_verdict = "No Birds Detected"
            verdict_reason = "No chickens were detected in camera view"
    elif monitoring_service is not None and not ALLOW_LIVE_SHORT_TERM_ALERTS:
        # Preserve any live alerts that fired during the session; only clear unflagged birds
        alerts = 0
        warnings = 0
        for ch_entry in chickens_copy:
            tier = str(ch_entry.get("anomaly_tier", "Normal"))
            score = int(ch_entry.get("anomaly_score", 0) or 0)
            is_live_flagged = (tier not in ("", "Normal", "Healthy", "Watch")) or score >= 40
            if is_live_flagged:
                if tier in ("High Concern", "High", "Critical") or score >= 65:
                    alerts += 1
                else:
                    warnings += 1
            else:
                ch_entry["anomaly_tier"] = "Normal"
                ch_entry["anomaly_score"] = 0
            ch_entry["baseline_status"] = ch_entry.get("baseline_status") or "collecting"
        if total > 0:
            day_verdict = "Healthy"
            verdict_reason = (
                f"Learning initial baseline behavior (Day {day_number}, Walk {walk_pct}%, Peck {peck_pct}%, Rest {rest_pct}%). "
                "Anomaly comparison activates once the initial baseline is learned."
            )
        else:
            day_verdict = "No Birds Detected"
            verdict_reason = "No chickens were detected in camera view"
    else:
        verdict_reason = ""
        activity_drop = 0.0
        yesterday_drop = 0.0
        recumbent_rise = 0.0
        prev_days_count = 0
        if isinstance(prev_baseline, dict) and sample_count > 0:
            prev_days_count = int(prev_baseline.get("days_count") or 1)
            prev_active = float(prev_baseline.get("walk_pct", 0.0)) + float(prev_baseline.get("peck_pct", 0.0))
            prev_recumbent = float(prev_baseline.get("recumbent_pct", 0.0))
            last_day_active = float(prev_baseline.get("last_day_active_pct", prev_active))
            activity_drop = round(prev_active - active_today, 1)
            yesterday_drop = round(last_day_active - active_today, 1)
            recumbent_rise = round(recumbent_pct - prev_recumbent, 1)

        baseline_label = "Day 1 baseline" if prev_days_count <= 1 else f"Days 1–{prev_days_count} baseline"

        if critical_immobile_count > 0:
            day_verdict = "Critical Alert"
            verdict_reason = f"{critical_immobile_count} bird(s) immobile / unable to walk — immediate check required"
        elif alerts > 0 or (isinstance(prev_baseline, dict) and (activity_drop >= 20.0 or yesterday_drop >= 20.0 or recumbent_rise >= 15.0)):
            day_verdict = "Action Needed"
            if alerts > 0:
                verdict_reason = f"{alerts} high-concern bird(s) flagged during Day {day_number}"
            else:
                drop_val = max(activity_drop, yesterday_drop)
                verdict_reason = f"Active movement dropped by {drop_val}% vs {baseline_label}"
        elif warnings > 0 or (isinstance(prev_baseline, dict) and (activity_drop >= 10.0 or yesterday_drop >= 10.0)):
            day_verdict = "Monitor Closely"
            if warnings > 0:
                verdict_reason = f"{warnings} warning bird(s) observed during Day {day_number}"
            else:
                drop_val = max(activity_drop, yesterday_drop)
                verdict_reason = f"Mild activity dip (-{drop_val}%) compared to {baseline_label}"
        elif total > 0:
            day_verdict = "Healthy"
            if isinstance(prev_baseline, dict):
                verdict_reason = f"Consistent with {baseline_label} (Active {active_today}%, dominant: {dominant_behavior})"
            else:
                verdict_reason = f"Normal flock activity (Walk {walk_pct}%, Peck {peck_pct}%, Rest {rest_pct}%)"
        else:
            day_verdict = "No Birds Detected"
            verdict_reason = "No chickens were detected in camera view"

    day_baseline = {
        "walk_pct": walk_pct,
        "peck_pct": peck_pct,
        "eating_pct": eating_pct,
        "drinking_pct": drinking_pct,
        "feeding_duration_sec": feeding_duration_sec,
        "drinking_duration_sec": drinking_duration_sec,
        "feeding_events": feeding_events,
        "drinking_events": drinking_events,
        "rest_pct": rest_pct,
        "stand_pct": stand_pct,
        "recumbent_pct": recumbent_pct,
        "avg_motion": avg_motion,
        "dominant_behavior": dominant_behavior,
        "day_verdict": day_verdict,
        "verdict_reason": verdict_reason,
        "sample_count": sample_count,
    }

    # Upload video to Firebase Storage if configured (optional), otherwise keep local URL
    firebase_vid_url = _upload_video_to_firebase_storage(full_vid_path, rel_vid_path) if rel_vid_path else ""
    local_vid_route = f"/recordings/{rel_vid_path}" if rel_vid_path else ""

    # Dispatch summary SMS only when at least one bird was flagged (warnings or alerts)
    # so healthy scans do not trigger unnecessary SMS alerts.
    should_send_sms = (warnings > 0 or alerts > 0)
    if should_send_sms:
        def _async_sms():
            try:
                send_scan_summary_sms(barn_name, total, warnings, alerts, duration)
            except Exception as e:
                print(f"[SMS] Notice in async summary SMS: {e}")

        threading.Thread(target=_async_sms, daemon=True).start()
    else:
        print("[SMS] Scan complete with 0 warnings/alerts — skipping summary SMS.")

    ill_count = warnings + alerts
    healthy_count = max(0, total - ill_count)
    summary = {
        "total": total,
        "warnings": warnings,
        "alerts": alerts,
        "healthy": healthy_count,
        "illCount": ill_count,
        "duration_sec": round(duration, 1),
        "batch_id": batch_id,
        "day_number": day_number,
        "duration_hours": duration_hours,
        "day_verdict": day_verdict,
        "day_baseline": day_baseline,
        "video_path": rel_vid_path,
        "video_url": firebase_vid_url or local_vid_route,
        "sms_sent": should_send_sms,
        "chicken_details": chickens_copy,
        "monitoring": monitoring_result.get("day_status", {}),
        "monitoring_day": monitoring_result.get("day", {}),
        "monitoring_baselines": monitoring_result.get("baseline_updates", {}),
        "combined_summaries": {
            identity_id: (record or {}).get("combined_summary", {})
            for identity_id, record in (
                (monitoring_result.get("day", {}) or {}).get("identities", {}) or {}
            ).items()
        },
        "persistent_identities": monitoring_service.get_identities() if monitoring_service is not None else []
    }
    print(f"[SCAN] Day {day_number} Complete ({day_verdict}) — {total} birds, {warnings} warnings, {alerts} alerts, "
          f"video={rel_vid_path or 'none'}")
    return summary


def encode_alert_snapshot_b64(snapshot_path, max_width=320, quality=55):
    """Encodes a compact JPEG thumbnail as a base64 data URI for remote alert cards."""
    if not snapshot_path or not os.path.exists(snapshot_path):
        return None
    try:
        img = cv2.imread(snapshot_path)
        if img is None or img.size == 0:
            return None
        h, w = img.shape[:2]
        if w > max_width and max_width > 0:
            new_h = max(1, int(round(h * (max_width / float(w)))))
            img = cv2.resize(img, (max_width, new_h), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
        if not ok:
            return None
        return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")
    except Exception:
        return None


def sync_verdict_to_firebase(verdict_obj):
    """
    Writes JSON diagnostic alert directly to Firebase Realtime Database via REST.
    Stores under active_alerts/chicken_{id}.json and diagnostic_verdicts/latest.json.
    Ensures both 'tier'/'anomaly_tier' and 'reason'/'gemini_summary' are populated for app compatibility.
    """
    if requests is None:
        return False
    payload = dict(verdict_obj)
    cid = payload.get("chicken_id", "unknown")

    # Bridge field names between server and app
    if "anomaly_tier" in payload and "tier" not in payload:
        payload["tier"] = payload["anomaly_tier"]
    elif "tier" in payload and "anomaly_tier" not in payload:
        payload["anomaly_tier"] = payload["tier"]

    if "reason" in payload and "gemini_summary" not in payload:
        payload["gemini_summary"] = payload["reason"]
    elif "gemini_summary" in payload and "reason" not in payload:
        payload["reason"] = payload["gemini_summary"]

    tier = payload.get("tier", "Normal")
    severity = payload.get("severity", "Low")
    is_normal = tier in ["Normal", "Healthy"] or severity in ["Low", "Normal", "Healthy"]

    try:
        # 1. Update active alerts node for live alerts view:
        # If Gemini confirms the chicken is Normal/Healthy, REMOVE it from active_alerts!
        url_alert = scoped_alert_child_url("active_alerts", f"chicken_{cid}")
        if is_normal:
            requests.delete(url_alert, timeout=5)
            print(f"[Firebase] Chicken #{cid} verified Healthy/Normal by Gemini — cleared from active_alerts.")
        else:
            requests.put(url_alert, json=payload, timeout=5)

        # 2. Update diagnostic verdicts node (keep the full record for clinical history)
        url_diag = scoped_alert_child_url("diagnostic_verdicts", f"chicken_{cid}")
        requests.put(url_diag, json=payload, timeout=5)

        # 3. Update latest verdict reference
        url_latest = scoped_alert_child_url("diagnostic_verdicts", "latest")
        requests.put(url_latest, json=payload, timeout=5)
        is_gemini = payload.get("gemini_evaluated", False) or "Gemini:" in str(payload.get("gemini_summary", ""))
        source_label = "Gemini Cloud Verdict" if is_gemini else "Local Edge Tracker"
        print(f"[Firebase] ✓ Synced active alert ({source_label}) for Chicken #{cid} [{payload.get('anomaly_tier', payload.get('severity'))}]")
        return True
    except Exception as e:
        print(f"[Firebase] ⚠ Failed to sync alert to RTDB: {e}")
        return False

# Backward compatibility alias
sync_alert_to_firebase = sync_verdict_to_firebase


_last_live_alert_sync = {}
def sync_live_alert_debounced(cid, payload):
    """Syncs live suspicious/alert chickens to Firebase active_alerts at most once every 5 seconds per chicken."""
    now = time.time()
    last_sync = _last_live_alert_sync.get(cid, 0.0)
    if now - last_sync >= 5.0:
        _last_live_alert_sync[cid] = now
        def _bg():
            sync_verdict_to_firebase(payload)
        threading.Thread(target=_bg, daemon=True).start()

_persistent_alert_synced_ids = set()
_persistent_alert_payload_cache = {}
_persistent_alert_owner = ""
_persistent_alert_sync_lock = threading.Lock()
_last_persistent_alert_sync = 0.0

_PERSISTENT_STATE_SEVERITY = {
    "Monitor": "Medium",
    "Needs Attention": "High",
    "Critical Alert": "Critical",
}
_PERSISTENT_STATE_TIER = {
    "Monitor": "Monitor",
    "Needs Attention": "Suspicious",
    "Critical Alert": "High Concern",
}


def build_persistent_alert_payload(record, identity_label=None, now=None, evidence=None):
    """One identity-keyed alert document for Firebase / persistent_alerts.

    The app can therefore reconstruct the alert from the stable identity, not
    from a recycled tracker display slot.
    """
    now = time.time() if now is None else float(now)
    identity_id = str(record.get("identity_id") or "")
    state = record.get("state", "Monitor")
    last_seen = float(record.get("last_seen", 0.0) or 0.0)
    since = float(record.get("since", now) or now)
    data_sufficient = bool(record.get("data_sufficient", True))
    review_required = (
        not data_sufficient
        and last_seen > 0.0
        and (now - last_seen) >= PERSISTENT_ALERT_REVIEW_SEC
    )
    evidence = evidence if isinstance(evidence, dict) else {}
    explanation = str(evidence.get("explanation") or "")
    classification = str(
        evidence.get("classification")
        or ("Healthy" if state == "Healthy" else ("Critical" if state == "Critical Alert" else "Warning"))
    )
    return {
        "identity_id": identity_id,
        "identity_label": identity_label or identity_id,
        "alert_state": state,
        "state": state,
        "severity": _PERSISTENT_STATE_SEVERITY.get(state, "Medium"),
        "anomaly_tier": _PERSISTENT_STATE_TIER.get(state, "Monitor"),
        "classification": classification,
        "reason": explanation or f"Persistent monitoring: {state}",
        "explanation": explanation,
        "deviations": list(evidence.get("deviations") or []),
        "baseline_reliability": evidence.get("reliability") or {},
        "profile": evidence.get("profile") or {},
        "current_observations": evidence.get("current_observations") or {},
        "monitoring_period": evidence.get("monitoring_period") or {},
        "gemini_summary": explanation or f"Persistent monitoring: {state}",
        "gemini_evaluated": False,
        "verdict_source": "persistent_monitoring",
        "source": "persistent_monitoring",
        "data_sufficient": data_sufficient,
        "review_required": review_required,
        "alert_since_epoch": since,
        "last_seen_epoch": last_seen,
        "timestamp_epoch": now,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)),
    }


def _sync_persistent_alerts_now():
    """Synchronous diff sync. Called from a background thread only."""
    service = monitoring_service
    req = requests
    if service is None or req is None:
        return
    owner = get_firebase_alert_owner()
    base_url = f"{FIREBASE_DATABASE_URL}/persistent_alerts"
    if owner:
        base_url = f"{base_url}/{owner}"

    global _persistent_alert_owner
    with _persistent_alert_sync_lock:
        if owner != _persistent_alert_owner:
            # Account switched: every cached row must be written into the new
            # partition instead of being skipped as "already synced".
            _persistent_alert_owner = owner
            _persistent_alert_synced_ids.clear()
            _persistent_alert_payload_cache.clear()

    try:
        active = service.get_alerts()
        labels = {
            item.get("identity_id"): item.get("label")
            for item in service.get_identities()
        }
    except Exception:
        return

    try:
        summaries = service.get_combined_summaries()
        latest_evidence = {
            identity_id: (items[-1] if items else {})
            for identity_id, items in summaries.items()
        }
    except Exception:
        latest_evidence = {}

    now = time.time()
    active_ids = set()
    for record in active:
        identity_id = record.get("identity_id")
        if not identity_id:
            continue
        active_ids.add(identity_id)
        payload = build_persistent_alert_payload(
            record,
            identity_label=labels.get(identity_id),
            now=now,
            evidence=latest_evidence.get(identity_id),
        )
        cache_key = (
            payload["alert_state"],
            payload["data_sufficient"],
            payload["review_required"],
            int(payload["alert_since_epoch"]),
        )
        with _persistent_alert_sync_lock:
            if _persistent_alert_payload_cache.get(identity_id) == cache_key:
                continue
        url = f"{base_url}/{identity_id}.json"
        try:
            req.put(url, json=payload, timeout=3)
            with _persistent_alert_sync_lock:
                _persistent_alert_payload_cache[identity_id] = cache_key
        except Exception:
            pass

    with _persistent_alert_sync_lock:
        recovered = _persistent_alert_synced_ids - active_ids
    for identity_id in recovered:
        url = f"{base_url}/{identity_id}.json"
        try:
            req.delete(url, timeout=3)
        except Exception:
            pass
        with _persistent_alert_sync_lock:
            _persistent_alert_payload_cache.pop(identity_id, None)

    with _persistent_alert_sync_lock:
        _persistent_alert_synced_ids.clear()
        _persistent_alert_synced_ids.update(active_ids)


def sync_persistent_alerts_to_firebase(force=False):
    """Throttled, non-blocking push of identity-keyed monitoring alerts."""
    global _last_persistent_alert_sync
    now = time.time()
    with _persistent_alert_sync_lock:
        if not force and (now - _last_persistent_alert_sync) < PERSISTENT_ALERT_SYNC_SEC:
            return
        _last_persistent_alert_sync = now
    threading.Thread(target=_sync_persistent_alerts_now, daemon=True).start()


_cloud_state_sync_lock = threading.Lock()
_last_cloud_state_sync = 0.0
CLOUD_STATE_SYNC_SEC = 30.0

# A node whose deployed rules deny the edge server would otherwise be retried on
# every sync tick and flood the log with the same 401. Back off per node instead
# so healthy nodes (for example chicken_baselines) keep syncing.
CLOUD_NODE_BACKOFF_BASE_SEC = float(
    os.environ.get("POULTRYSENSE_CLOUD_BACKOFF_SEC", "300") or 300
)
CLOUD_NODE_BACKOFF_MAX_SEC = float(
    os.environ.get("POULTRYSENSE_CLOUD_BACKOFF_MAX_SEC", "3600") or 3600
)
_cloud_node_state_lock = threading.Lock()
_cloud_node_failures = {}  # node -> {failures, next_attempt, status, logged}


def _scoped_cloud_node_url(node):
    owner = get_firebase_alert_owner()
    if owner:
        return f"{FIREBASE_DATABASE_URL}/{node}/{owner}.json"
    return f"{FIREBASE_DATABASE_URL}/{node}/default.json"


def _cloud_node_in_backoff(node):
    """Return True while a failed node is cooling down; skips its request."""
    with _cloud_node_state_lock:
        entry = _cloud_node_failures.get(node)
        if not entry:
            return False
        return time.time() < entry["next_attempt"]


def _record_cloud_node_failure(node, status, detail=None):
    """Track a failed node write and log each distinct problem only once."""
    now = time.time()
    with _cloud_node_state_lock:
        entry = _cloud_node_failures.get(node)
        if entry is None:
            entry = {"failures": 0, "next_attempt": 0.0, "status": None, "logged": False}
            _cloud_node_failures[node] = entry
        entry["failures"] += 1
        delay = min(
            CLOUD_NODE_BACKOFF_MAX_SEC,
            CLOUD_NODE_BACKOFF_BASE_SEC * (2 ** (entry["failures"] - 1)),
        )
        entry["next_attempt"] = now + delay
        first_report = not entry["logged"] or entry["status"] != status
        entry["status"] = status
        entry["logged"] = True
        failures = entry["failures"]
    if first_report:
        if status == "network":
            print(
                f"[Firebase] {node} access error: {detail}. "
                f"Retrying in {delay:.0f}s (further errors suppressed)."
            )
        else:
            print(
                f"[Firebase] {node} access rejected (HTTP {status}); the deployed "
                f"rules reject unauthenticated access. Retrying in {delay:.0f}s "
                f"(further errors suppressed)."
            )


def _record_cloud_node_success(node):
    with _cloud_node_state_lock:
        entry = _cloud_node_failures.pop(node, None)
    if entry and entry.get("logged"):
        print(f"[Firebase] {node} writes recovered.")


def _put_cloud_node(node, value):
    """PUT one monitoring node and surface denied/failed writes once per node.

    The edge server uses unauthenticated REST, so a permission error otherwise
    fails silently and the app keeps showing stale baselines. Denied nodes back
    off instead of retrying every sync tick, which keeps other nodes healthy.
    """
    if _cloud_node_in_backoff(node):
        return False
    try:
        resp = requests.put(_scoped_cloud_node_url(node), json=value, timeout=4)
    except Exception as exc:
        _record_cloud_node_failure(node, "network", exc)
        return False
    status = getattr(resp, "status_code", 0)
    if status and status >= 400:
        _record_cloud_node_failure(node, status)
        return False
    _record_cloud_node_success(node)
    return True


def sync_monitoring_state_to_firebase(force=False):
    """Persist chicken profiles, auto-assigned colors, baselines, and daily records to Firebase RTDB."""
    global _last_cloud_state_sync
    service = monitoring_service
    req = requests
    if service is None or req is None:
        return False
    now = time.time()
    with _cloud_state_sync_lock:
        if not force and (now - _last_cloud_state_sync) < CLOUD_STATE_SYNC_SEC:
            return False
        _last_cloud_state_sync = now
    try:
        state = service.export_cloud_state()
        wrote = False
        if state.get("profiles"):
            wrote = _put_cloud_node("chicken_profiles", state["profiles"]) or wrote
        if state.get("baselines"):
            wrote = _put_cloud_node("chicken_baselines", state["baselines"]) or wrote
        if state.get("daily_records"):
            wrote = _put_cloud_node("chicken_daily_records", state["daily_records"]) or wrote
        return wrote
    except Exception as exc:
        print(f"[Firebase] Notice syncing chicken profiles/baselines: {exc}")
        return False


def restore_monitoring_state_from_firebase():
    """Retrieve persisted chicken profiles, colors, baselines, and daily records from Firebase RTDB."""
    service = monitoring_service
    req = requests
    if service is None or req is None:
        return {"profiles": 0, "baselines": 0, "daily_records": 0}
    payload = {}
    for node, key in (
        ("chicken_profiles", "profiles"),
        ("chicken_baselines", "baselines"),
        ("chicken_daily_records", "daily_records"),
    ):
        if _cloud_node_in_backoff(node):
            continue
        try:
            resp = req.get(_scoped_cloud_node_url(node), timeout=3)
        except Exception as exc:
            _record_cloud_node_failure(node, "network", exc)
            continue
        status = getattr(resp, "status_code", 0)
        if status and status >= 400:
            _record_cloud_node_failure(node, status)
            continue
        if status == 200:
            try:
                val = resp.json()
            except Exception:
                continue
            if isinstance(val, dict):
                payload[key] = val
            _record_cloud_node_success(node)
    if not payload:
        return {"profiles": 0, "baselines": 0, "daily_records": 0}
    res = service.import_cloud_state(payload)
    return res


def sync_zones_to_firebase(zones_state=None):
    """Persist feeder & waterer ROI zones to Firebase RTDB (/system_control/roi_zones)."""
    req = requests
    if req is None:
        return False
    try:
        from pipeline.zones import get_zones_state
        state = zones_state if isinstance(zones_state, dict) else get_zones_state()
        url = f"{FIREBASE_DATABASE_URL}/system_control/roi_zones.json"
        resp = req.put(url, json=state, timeout=4)
        return bool(200 <= getattr(resp, "status_code", 0) < 300)
    except Exception as exc:
        print(f"[Firebase] Notice syncing roi_zones: {exc}")
        return False


def restore_zones_from_firebase():
    """Merge remote Firebase roi_zones with local data/zones.json by updated_at timestamp."""
    req = requests
    if req is None:
        return {}
    try:
        from pipeline.zones import apply_zones_state, get_zones_state
        url = f"{FIREBASE_DATABASE_URL}/system_control/roi_zones.json"
        resp = req.get(url, timeout=3)
        if getattr(resp, "status_code", 0) == 200:
            remote = resp.json()
            if isinstance(remote, dict):
                local_state = get_zones_state()
                remote_ts = int(remote.get("updated_at", 0) or 0)
                local_ts = int(local_state.get("updated_at", 0) or 0)
                if remote_ts > local_ts:
                    zones = apply_zones_state(remote)
                    print(f"[Firebase] Restored feeder/waterer ROI zones: {list(zones.keys())}")
                    return zones
                elif local_ts > remote_ts and local_state.get("zones"):
                    sync_zones_to_firebase(local_state)
                    return local_state.get("zones", {})
        local_state = get_zones_state()
        if local_state.get("zones"):
            sync_zones_to_firebase(local_state)
        return local_state.get("zones", {})
    except Exception as exc:
        print(f"[Firebase] Notice restoring roi_zones: {exc}")
        return {}


TRACKER_NAME = os.environ.get("POULTRYSENSE_TRACKER", "botsort").strip().lower()
TRACKER_YAML = os.path.join(SCRIPT_DIR, "pipeline", TRACKER_NAME + ".yaml")
if not os.path.exists(TRACKER_YAML):
    TRACKER_YAML = os.path.join(SCRIPT_DIR, "pipeline", "botsort.yaml")

DET_MODELS = [
    # Color-class fine-tune (red/blue) - its classes feed the identity layer.
    # Remove this line to go back to the plain PIO detector below.
    os.path.join(MODELS_DIR, "PoultrySense_ChickenDet_v6_colored_26n.pt"),
    os.path.join(MODELS_DIR, "PoultrySense_ChickenDet_v6_pio_26n.pt"),
    os.path.join(MODELS_DIR, "PoultrySense_ChickenDet_v5_26n.pt"),
    os.path.join(MODELS_DIR, "PoultrySense_ChickenDet_v4_26n.pt"),
    os.path.join(MODELS_DIR, "healthyChicken detector V5.pt"),
    os.path.join(MODELS_DIR, "PoultrySense_ChickenDet_v3_26n.pt"),
]

BEHAVIOR_MODELS = [
    os.path.join(MODELS_DIR, "PoultrySense_BehaviorModel_v2_26n.pt"),
    os.path.join(MODELS_DIR, "PoultrySense_BehaviorModel_v2.pt"),
    os.path.join(MODELS_DIR, "PoultrySense_BehaviorModel.pt"),
    os.path.join(SCRIPT_DIR, "PoultrySense_BehaviorModel.pt"),
]

HEALTH_MODELS = [
    os.path.join(MODELS_DIR, "PoultrySense_HealthClassifier.pt"),
    os.path.join(SCRIPT_DIR, "PoultrySense_HealthClassifier.pt"),
]

BEHAVIOR_NAMES = {0: "peck", 1: "stand", 2: "walk"}
# Human-readable posture wording sent to Gemini. "rest" is assigned by the
# motion heuristic when a bird has been still for 15 s or more.
POSTURE_LABELS = {
    "peck": "Feeding / pecking at ground",
    "stand": "Standing upright (alert, looking at surroundings)",
    "walk": "Walking (locomotion across pen)",
    "rest": "Resting / lying calmly on litter",
    "resting": "Resting / lying calmly on litter",
}
HEALTH_NAMES = {0: "Healthy", 1: "Unhealthy"}

# --- Global shared state ---
latest_frame = None
latest_jpeg_bytes = None
latest_raw_jpeg_bytes = None
latest_status = {
    "active": False,
    "fps": 0.0,
    "flock_count": 0,
    "person_count": 0,
    "hand_count": 0,
    "observing_count": 0,
    "healthy_count": 0,
    "warning_count": 0,
    "unhealthy_count": 0,
    "isolated_count": 0,
    "health_index": 100,
    "track_count": 0,
    "temperature": None,
    "humidity": None,
    "sensor_connected": False,
    "detections": []
}
latest_sensor_data = {
    "temperature": None,
    "humidity": None,
    "last_updated": 0
}
frame_lock = threading.Lock()
frame_cond = threading.Condition(frame_lock)
server_stop_event = threading.Event()  # set by /server/stop to gracefully stop the AI server
server_paused = threading.Event()      # set by /server/pause (or Firebase) to pause detection

# --- Motion & History State ---
track_histories = defaultdict(lambda: deque(maxlen=30))
track_motion_windows = defaultdict(lambda: deque(maxlen=90))  # 3-second rolling window at 30 FPS
track_last_hist_time = {}   # display_id -> timestamp of last non-coasting position update

track_first_seen = {}              # display_id -> first appearance timestamp
track_stationary_duration = {}     # display_id -> continuous seconds stationary (motion < 1.6)
track_locomotion_duration = {}     # display_id -> continuous seconds of active locomotion
# display_id -> {"stationary", "first_seen", "saved_at"}: immobility record kept
# across track loss so a re-acquired chicken resumes its clock instead of
# restarting at 0 (an injured bird can drop out of the tracker for a while).
_immobility_carryover = {}
track_display_ids = {}
track_missed_counts = {}
track_classifications = {}
track_last_positions = {}
inactive_tracks = {}
track_velocities = defaultdict(lambda: (0.0, 0.0))  # display_id -> (vx, vy) in px/sec
display_id_last_positions = {}                       # display_id -> (cx, cy, time)
track_hit_streaks = defaultdict(int)         # raw_id -> consecutive confident detections
track_confirmed_raw_ids = set()             # set of raw_ids confirmed (debounce >= 2 or handoff)
display_coasting_boxes = {}                 # display_id -> last known bbox & metadata for anti-blink coasting
track_crop_sig = {}                         # raw_id -> last 16x16 gray crop signature (static-phantom gate)
track_frozen_streaks = defaultdict(int)     # raw_id -> consecutive pixel-identical observations
track_appearance_profiles = {}              # display_id -> biometric visual profile (lum, sat, aspect, area, tex)
track_behavior_smoothers = {}               # display_id -> TemporalBehaviorFilter instance (hysteresis & smoothing)
track_color_votes = defaultdict(lambda: deque(maxlen=8))  # raw_id -> recent back-paint color votes
track_locked_color = {}                     # raw_id -> {"color": str, "slot_id": int, "confidence": float}
display_locked_color = {}                   # display_id -> {"color": str, "slot_id": int, "confidence": float}
track_last_color_sample = {}                # raw_id -> last color-check timestamp
anomaly_cache = {}                          # display_id -> last anomaly result
anomaly_cache_time = {}                    # display_id -> timestamp of last computation

# Pixel-churn gate tuning: mean-abs-diff (/255) below CHURN_EPS counts as frozen;
# CHURN_MAX_FROZEN consecutive frozen observations veto a confirmation hit.
# Four consecutive frozen observations instead of two: a genuinely still
# chicken (resting, dust-bathing, broody) must not be mistaken for a frozen poster.
CHURN_EPS = 2.0
CHURN_MAX_FROZEN = int(os.environ.get("CHURN_MAX_FROZEN", "20"))
# Hold the last known box for up to 14 missed frames (~1.0s) so chickens passing
# each other or turning away keep their boxes without flickering or vanishing.
COAST_MAX_FRAMES = int(os.environ.get("POULTRYSENSE_COAST_MAX_FRAMES", "14"))
# Coasting stops extrapolating after this many frames and holds position, so a
# stale velocity cannot fling the box across the frame.
COAST_EXTRAPOLATE_FRAMES = max(4, int(round(0.4 * DETECTION_MAX_RATE_HZ)))
# A full stationary reset needs this many seconds of CONTINUOUS locomotion, so a
# single misclassified frame cannot erase a long immobility record (an injured
# chicken lying in one spot for hours must still trip the 20-minute check).
LOCOMOTION_RESET_SEC = float(os.environ.get("POULTRYSENSE_LOCOMOTION_RESET_SEC", "5.0"))
# How long a lost track's immobility record is kept for when the chicken is
# re-acquired (same slot). Longer than the 8 s inactive-track window so a short
# occlusion or missed detection never restarts the 20-minute immobility check.
IMMOBILITY_CARRYOVER_SEC = float(os.environ.get("POULTRYSENSE_IMMOBILITY_CARRYOVER_SEC", "300.0"))
# Optional slot restriction for the carryover, e.g. "2" keeps it for Chicken #2
# (blue) only. Empty = every chicken. Useful when one bird is the test subject.
IMMOBILITY_CARRYOVER_SLOTS = {
    int(part)
    for part in os.environ.get("POULTRYSENSE_IMMOBILITY_CARRYOVER_SLOTS", "").replace(";", ",").split(",")
    if part.strip().isdigit()
}
# Minimum box side as a fraction of frame width.
MIN_BOX_FRACTION = float(os.environ.get("POULTRYSENSE_MIN_BOX_FRACTION", "0.02"))
MIN_BOX_PX_FLOOR = int(os.environ.get("POULTRYSENSE_MIN_BOX_PX", "12"))
# A classification older than this is ignored instead of being reported forever.
CLASSIFICATION_MAX_AGE_SEC = float(os.environ.get("POULTRYSENSE_CLASSIFICATION_MAX_AGE_SEC", "5.0"))
HEALTH_CLASSIFICATION_MAX_AGE_SEC = float(os.environ.get("POULTRYSENSE_HEALTH_CLASSIFICATION_MAX_AGE_SEC", "20.0"))
# Classifier input sizes in ONE place each. Changing them must also re-export the
# OpenVINO/ONNX model, which is now keyed by size (see resolve_openvino).
CLASSIFIER_IMGSZ = int(os.environ.get("POULTRYSENSE_CLASSIFIER_IMGSZ", "224"))
# Health classifier is trained/exported/inferred at 320 per project spec.
HEALTH_CLASSIFIER_IMGSZ = int(os.environ.get("POULTRYSENSE_HEALTH_CLASSIFIER_IMGSZ", "320"))
# Human/face veto cadence. Runs on its own thread; 2 Hz preserves CPU for real-time chicken tracking.
VETO_HZ = float(os.environ.get("POULTRYSENSE_VETO_HZ", "1.0"))
# Appearance (ReID) encoder device. Measured on this machine: CPU 1.8 ms/crop,
# OpenVINO GPU 3.0 ms/crop + 15s compile + 9s first inference — GPU is far
# slower for this small model, so CPU is the default. Set
# POULTRYSENSE_REID_DEVICE=gpu to force OpenVINO GPU (opt-in).
REID_DEVICE = os.environ.get("POULTRYSENSE_REID_DEVICE", "cpu").strip().lower()
DEBUG_TRACK = os.environ.get("POULTRYSENSE_DEBUG_TRACK", "").strip().lower() in {"1", "true", "yes"}
# Secondary classifiers are intentionally bounded. New evidence replaces stale
# work instead of allowing a backlog to consume all available compute.
CLASSIFIER_INTERVAL_SEC = float(os.environ.get("POULTRYSENSE_CLASSIFIER_INTERVAL_SEC", "2.0"))
HEALTH_CLASSIFIER_INTERVAL_SEC = float(os.environ.get("POULTRYSENSE_HEALTH_CLASSIFIER_INTERVAL_SEC", "5.0"))
# Sampling cadence for the rolling 3-minute behavior history. 2 Hz is enough
# for a farm-health alert and keeps the per-frame work bounded; the old 999 s
# value meant the history was effectively never refreshed.
BEHAVIOR_HISTORY_SAMPLE_SEC = max(0.5, float(os.environ.get("POULTRYSENSE_HISTORY_SAMPLE_SEC", "2.0")))
classification_queue = queue.Queue(maxsize=2)
classification_lock = threading.Lock()
behavior_history_sample_times = {}
behavior_stats_cache = {}
behavior_baseline_cache = {}

# Limit active tracked subjects: fixed system capacity for 10 chickens
MAX_TRACKED_CHICKENS = int(os.environ.get("POULTRYSENSE_MAX_TRACKED_CHICKENS", "10"))
# Default to back-paint color confirmation + persistent color-to-ID assignment across days.
AUTO_IDENTITY_ENABLED = os.environ.get("POULTRYSENSE_AUTO_IDENTITY", "0").strip().lower() not in {"0", "false", "no"}
COLOR_CONFIRM_WAIT_FRAMES = max(1, int(os.environ.get("POULTRYSENSE_COLOR_CONFIRM_FRAMES", "5")))
track_uncertain_display_ids = {}  # raw_id -> ephemeral display slot (>= 101) for uncertain identities

# --- Persistent individual monitoring (identity, daily stats, 7-day baseline, alerts) ---
# Everything is opt-out so an older deployment can disable it with
# POULTRYSENSE_MONITORING=0. Data is written atomically beside the server.
MONITORING_ENABLED = os.environ.get("POULTRYSENSE_MONITORING", "1").strip().lower() not in {"0", "false", "no"}
MONITORING_DIR = os.environ.get(
    "POULTRYSENSE_MONITORING_DIR", os.path.join(SCRIPT_DIR, "data", "monitoring")
)
MONITORING_ENROLL_DIR = os.environ.get(
    "POULTRYSENSE_ENROLL_DIR", os.path.join(SCRIPT_DIR, "enroll")
)
APPEARANCE_SAMPLE_SEC = max(0.25, float(os.environ.get("POULTRYSENSE_APPEARANCE_SAMPLE_SEC", "0.75")))
PERSISTENT_ALERT_SYNC_SEC = float(os.environ.get("POULTRYSENSE_PERSISTENT_ALERT_SYNC_SEC", "5.0"))
PERSISTENT_ALERT_REVIEW_SEC = float(os.environ.get("POULTRYSENSE_ALERT_REVIEW_SEC", str(24 * 3600)))
monitoring_service = None
_fallback_color_detector = None
if MONITORING_ENABLED:
    try:
        from monitoring.service import MonitoringService  # noqa: E402

        monitoring_service = MonitoringService(
            MONITORING_DIR,
            sample_interval_sec=BEHAVIOR_HISTORY_SAMPLE_SEC,
            appearance_sample_sec=APPEARANCE_SAMPLE_SEC,
            enroll_dir=MONITORING_ENROLL_DIR,
        )
        print(f"[MONITOR] Persistent monitoring ready at {MONITORING_DIR}")
    except Exception as _monitoring_exc:
        print(f"[MONITOR] Disabled: {_monitoring_exc}")
        monitoring_service = None


def get_color_detector():
    """Return the active BackPaintColorDetector (from MonitoringService or standalone fallback)."""
    global _fallback_color_detector
    if monitoring_service is not None and getattr(monitoring_service, "color_detector", None) is not None:
        return monitoring_service.color_detector
    if _fallback_color_detector is None:
        from monitoring.color_tag import BackPaintColorDetector  # noqa: E402
        from monitoring.storage import JsonStore  # noqa: E402
        _fallback_color_detector = BackPaintColorDetector(
            JsonStore(os.path.join(MONITORING_DIR, "color_reid.json"))
        )
    return _fallback_color_detector

# --- Camera Configuration ---
# Camera index: 1 = external USB camera ("HD Camera")
#               0 = built-in laptop camera (fallback)
EXTERNAL_CAMERA_INDEX = int(os.environ.get("POULTRYSENSE_CAM_INDEX", "1"))
FALLBACK_CAMERA_INDEX = 0
active_cam = None


# =====================================================================
#   POULTRYSENSE MULTI-STAGE BEHAVIOR & GEMINI 2.5 ESCALATION ENGINE
# =====================================================================

class ChickenBehaviorHistory:
    """
    Maintains time-series behavior history and normal baseline per tracked chicken ID.
    Calculates walking, feeding/pecking, resting/inactivity, drinking percentages,
    continuous inactivity duration, average optical motion, and spatial isolation frequency.
    """
    def __init__(self, window_sec=180.0):
        self.window_sec = window_sec
        self.records = defaultdict(lambda: deque(maxlen=360))  # 3 min at 2 Hz sampling; keeps get_stats O(360)
        self.baselines = {}

    def record(self, track_id, timestamp, behavior, motion, is_isolated, center_pt):
        q = self.records[track_id]
        q.append((timestamp, behavior, motion, is_isolated, center_pt))
        cutoff = timestamp - self.window_sec
        while q and q[0][0] < cutoff:
            q.popleft()

    def get_stats(self, track_id, current_time):
        q = self.records[track_id]
        if not q:
            return {
                "observed_sec": 0.0,
                "walk_pct": 50.0,
                "feed_pct": 25.0,
                "drink_pct": 5.0,
                "rest_pct": 20.0,
                "rest_lying_pct": 10.0,
                "stand_pct": 10.0,
                "active_pct": 75.0,
                "avg_motion": 2.5,
                "isolation_pct": 0.0,
                "continuous_inactivity_sec": 0.0,
                "sample_count": 0
            }

        total = len(q)
        observed_sec = max(0.1, current_time - q[0][0])
        walk_cnt = sum(1 for _, b, _, _, _ in q if b == "walk")
        feed_cnt = sum(1 for _, b, _, _, _ in q if (b or "").lower() in ("peck", "eating"))
        drink_cnt = sum(1 for _, b, _, _, _ in q if (b or "").lower() in ("drink", "drinking"))
        rest_cnt = sum(1 for _, b, _, _, _ in q if b in ("stand", "sit", "rest", "sleep", "recumbent"))
        # Separately track lying/resting vs standing so they can be compared with
        # the per-chicken daily baseline (which stores rest_lying_pct).
        rest_lying_cnt = sum(1 for _, b, _, _, _ in q if b in ("sit", "rest", "sleep", "recumbent"))
        stand_cnt = sum(1 for _, b, _, _, _ in q if b == "stand")
        iso_cnt = sum(1 for _, _, _, iso, _ in q if iso)
        avg_motion = float(np.mean([m for _, _, m, _, _ in q]))

        # Calculate continuous inactivity duration from recent samples
        inact_sec = 0.0
        for ts, _, m, _, _ in reversed(q):
            if m < 1.6:
                inact_sec = current_time - ts
            else:
                break

        stats = {
            "observed_sec": round(observed_sec, 1),
            "walk_pct": round((walk_cnt / total) * 100.0, 1),
            "feed_pct": round((feed_cnt / total) * 100.0, 1),
            "drink_pct": round((drink_cnt / total) * 100.0, 1),
            "rest_pct": round((rest_cnt / total) * 100.0, 1),
            "rest_lying_pct": round((rest_lying_cnt / total) * 100.0, 1),
            "stand_pct": round((stand_cnt / total) * 100.0, 1),
            "active_pct": round(((walk_cnt + feed_cnt + drink_cnt) / total) * 100.0, 1),
            "avg_motion": round(avg_motion, 2),
            "isolation_pct": round((iso_cnt / total) * 100.0, 1),
            "continuous_inactivity_sec": round(inact_sec, 1),
            "sample_count": total
        }

        # Initialize rolling baseline once chicken has been observed for >= 10 seconds
        if observed_sec >= 10.0 and track_id not in self.baselines:
            self.baselines[track_id] = {
                "walk_pct": max(20.0, stats["walk_pct"]),
                "feed_pct": max(15.0, stats["feed_pct"]),
                "drink_pct": max(5.0, stats["drink_pct"]),
                "rest_pct": min(40.0, stats["rest_pct"]),
                "avg_motion": max(1.5, stats["avg_motion"])
            }

        return stats

    def get_baseline(self, track_id):
        return self.baselines.get(track_id, {
            "walk_pct": 40.0,
            "feed_pct": 25.0,
            "drink_pct": 8.0,
            "rest_pct": 27.0,
            "avg_motion": 2.2
        })


class AnomalyDetectionEngine:
    """
    Baseline-driven individual anomaly evaluation.

    The chicken's own multi-day behavioral baseline is the primary reference.
    Fixed durations (standing/resting/not moving for N seconds or minutes) are
    supporting context only: they can never create an anomaly on their own.

    Deviation indicators are compared with the individual baseline:
      - Activity / walking
      - Feeding
      - Movement level
      - Resting / lying
      - Isolation

    Tiers (existing app vocabulary):
      0–29:   Normal        (Healthy)
      30–59:  Monitor       (Warning)
      60–79:  Suspicious    (Warning — triggers Gemini escalation)
      80–100: High Concern  (Critical)

    While the baseline is still being established, baseline-based anomaly
    classification is withheld; only strong visual/posture evidence (or an
    acute collapse) may escalate immediately.
    """
    @staticmethod
    def compute_anomaly(
        stats,
        baseline,
        unhealthy_prob,
        is_isolated,
        stationary_sec,
        behavior_label="stand",
        individual_baseline=None,
        baseline_trusted=False,
        last_day_baseline=None,
    ):
        observed_sec = float(stats.get("observed_sec", 0.0) or 0.0)
        ind = individual_baseline if isinstance(individual_baseline, dict) else {}
        last_d = last_day_baseline if isinstance(last_day_baseline, dict) else {}
        stationary_sec = float(stationary_sec or 0.0)

        walk_pct = float(stats.get("walk_pct", 0.0) or 0.0)
        feed_pct = float(stats.get("feed_pct", 0.0) or 0.0)
        rest_lying_pct = float(stats.get("rest_lying_pct", stats.get("rest_pct", 0.0)) or 0.0)
        avg_motion = float(stats.get("avg_motion", 0.0) or 0.0)
        isolation_pct = float(stats.get("isolation_pct", 0.0) or 0.0)

        # Posture/visual classifier evidence is independent of elapsed time.
        posture_score = min(100.0, max(0.0, float(unhealthy_prob or 0.0) * 100.0))
        # Resting / lying down is a normal behaviour class, not pathology. Only
        # this chicken's own established baseline may make it suspicious.
        is_rest_posture = behavior_label in (
            "rest", "recumbent", "sleep", "resting", "sleeping"
        )

        deviations = []
        magnitudes = []
        act_score = feed_score = motion_score = iso_score = 0.0

        def _compare_ref(ref_dict):
            ref_bp = ref_dict.get("behavior_pct") if isinstance(ref_dict.get("behavior_pct"), dict) else {}
            r_walk = float(ref_dict.get("walk", ref_bp.get("walk", 0.0)) or 0.0)
            r_peck = float(ref_dict.get("peck", ref_bp.get("peck", 0.0)) or 0.0)
            r_active = max(1.0, r_walk + r_peck)
            c_active = walk_pct + feed_pct
            r_act_drop = max(0.0, (r_active - c_active) / r_active * 100.0)

            r_feed = max(1.0, r_peck)
            r_feed_drop = max(0.0, (r_feed - feed_pct) / r_feed * 100.0)

            r_motion = float(ref_dict.get("avg_motion", 0.0) or 0.0)
            r_motion_drop = (
                (r_motion - avg_motion) / max(r_motion, 0.5) * 100.0
                if r_motion > 0.0 else 0.0
            )

            r_rest = float(
                ref_dict.get(
                    "rest_lying_pct",
                    float(ref_bp.get("rest", 0.0) or 0.0) + float(ref_bp.get("recumbent", 0.0) or 0.0),
                ) or 0.0
            )
            r_rest_rise = max(0.0, rest_lying_pct - r_rest)

            r_iso = float(ref_dict.get("isolation_pct", 0.0) or 0.0)
            r_iso_rise = max(0.0, isolation_pct - r_iso)
            return r_act_drop, r_feed_drop, r_motion_drop, r_rest_rise, r_iso_rise

        if baseline_trusted and (ind or last_d):
            refs = [r for r in (ind, last_d) if r]
            deltas = [_compare_ref(r) for r in refs]
            activity_drop_pct = max(d[0] for d in deltas)
            feeding_drop_pct = max(d[1] for d in deltas)
            motion_drop_pct = max(d[2] for d in deltas)
            rest_rise = max(d[3] for d in deltas)
            iso_rise = max(d[4] for d in deltas)

            act_score = min(100.0, activity_drop_pct)
            feed_score = min(100.0, feeding_drop_pct)
            motion_score = min(100.0, max(0.0, motion_drop_pct))
            iso_score = min(100.0, iso_rise * 2.0)

            if activity_drop_pct >= 25.0:
                deviations.append(f"reduced activity vs baseline (-{activity_drop_pct:.0f}%)")
                magnitudes.append(activity_drop_pct)
            if feeding_drop_pct >= 40.0:
                deviations.append(f"reduced feeding vs baseline (-{feeding_drop_pct:.0f}%)")
                magnitudes.append(feeding_drop_pct)
            if motion_drop_pct >= 30.0:
                deviations.append(f"lower movement vs baseline (-{motion_drop_pct:.0f}%)")
                magnitudes.append(motion_drop_pct)
            if rest_rise >= 15.0:
                deviations.append(f"increased resting/lying vs baseline (+{rest_rise:.0f}%)")
                magnitudes.append(min(100.0, rest_rise * 2.0))
            if iso_rise >= 20.0:
                deviations.append(f"more isolation vs baseline (+{iso_rise:.0f}%)")
                magnitudes.append(iso_rise)

            if magnitudes:
                avg_mag = sum(magnitudes) / len(magnitudes)
                deviation_score = min(100.0, avg_mag * 0.85 + max(0, len(magnitudes) - 1) * 15.0)
            else:
                deviation_score = 0.0
        else:
            deviation_score = 0.0

        # Time is supporting evidence only. It cannot create primary evidence.
        time_support = min(10.0, max(0.0, (stationary_sec - 20.0) / 10.0))
        # The visual score is only independent primary evidence for a NON-rest
        # posture. A resting bird can look "flat" to the classifier;
        # that alone must never be treated as illness.
        visual_primary = (not is_rest_posture) and posture_score >= 55.0
        primary_evidence = bool(magnitudes) or visual_primary
        support_score = time_support if primary_evidence else 0.0

        if baseline_trusted and (ind or last_d):
            # Baseline deviations are the primary reference.
            deviation_component = (
                0.70 * deviation_score + 0.25 * posture_score + 0.05 * support_score
            )
            raw_score = deviation_component
            if visual_primary:
                visual_component = 0.85 * posture_score + 0.15 * support_score
                raw_score = max(raw_score, visual_component)
            # Live frames must never alert Needs Attention / Critical from a short
            # time slice; cap live observations at Watch (<= 59). Authoritative
            # anomaly classification runs on completed day comparisons against baseline.
            raw_score = min(raw_score, 59.0)
            anomaly_basis = (
                "individual_baseline"
                if magnitudes
                else ("visual" if visual_primary else "baseline_consistent")
            )
        else:
            # Baseline still being established: record behaviour for the
            # baseline, but withhold long-term anomaly classification.
            raw_score = (
                (0.85 * posture_score + 0.15 * support_score) if visual_primary else 0.0
            )
            raw_score = min(raw_score, 59.0)
            anomaly_basis = "establishing"

        total_score = int(round(min(100.0, max(0.0, raw_score))))

        # Cold-start dampener: only for newly seen birds in the first seconds
        if observed_sec < 25.0 and posture_score < 40.0:
            total_score = min(total_score, 25)

        if total_score < 30:
            tier, status = "Normal", "Healthy"
            classification = "Healthy" if baseline_trusted else "Establishing"
        elif total_score < 60:
            tier, status = "Monitor", "Monitor"
            classification = "Warning" if baseline_trusted else "Establishing"
        elif total_score < 80:
            tier, status, classification = "Suspicious", "Needs Attention", "Warning"
        else:
            tier, status, classification = "High Concern", "High Concern", "Critical"

        if deviations:
            explanation = "Behavior differs from the chicken's individual baseline: " + "; ".join(deviations) + "."
        elif not baseline_trusted:
            explanation = (
                "Individual baseline still being established; this observation is "
                "recorded for the baseline and is not classified as a health anomaly."
            )
        elif is_rest_posture:
            explanation = (
                "Resting/lying posture is consistent with this chicken's normal "
                "behavioral range and established baseline."
            )
        elif visual_primary:
            explanation = f"Visual posture/plumage indicator ({posture_score:.0f}%)."
        else:
            explanation = "Behavior is consistent with the chicken's established individual baseline."
        if support_score > 0.0 and deviations:
            explanation += f" Stationary duration ({stationary_sec:.0f}s) is supporting context only."

        return {
            "anomaly_score": total_score,
            "anomaly_tier": tier,
            "status": status,
            "classification": classification,
            "anomaly_basis": anomaly_basis,
            "baseline_trusted": bool(baseline_trusted),
            "deviations": deviations,
            "explanation": explanation,
            "sub_scores": {
                "activity": round(act_score, 1),
                "feeding": round(feed_score, 1),
                "movement": round(motion_score, 1),
                "isolation": round(iso_score, 1),
                "posture": round(posture_score, 1),
            }
        }


# 10-Chicken Poultry Tag Palette matching Android ChickenTagHelper (9 Paint Colors + #10 Unpainted)
POULTRY_TAG_PALETTE = [
    {"name": "Red", "hex": "#FF1744", "emoji": "🔴"},
    {"name": "Blue", "hex": "#0091EA", "emoji": "🔵"},
    {"name": "Yellow", "hex": "#FFD600", "emoji": "🟡"},
    {"name": "Green", "hex": "#00E676", "emoji": "🟢"},
    {"name": "Orange", "hex": "#FF6D00", "emoji": "🟠"},
    {"name": "Purple", "hex": "#AA00FF", "emoji": "🟣"},
    {"name": "Pink", "hex": "#FF4081", "emoji": "🌸"},
    {"name": "Cyan", "hex": "#00E5FF", "emoji": "🔷"},
    {"name": "Black", "hex": "#1E293B", "emoji": "⚫"},
    {"name": "Unpainted", "hex": "#64748B", "emoji": "⚪"},
]

def get_poultry_tag_info(track_id):
    try:
        num = int(track_id)
    except Exception:
        num = 1
    idx = (abs(num - 1)) % len(POULTRY_TAG_PALETTE)
    tag = POULTRY_TAG_PALETTE[idx]
    phys = (
        f"Unpainted Natural Bird #{num}"
        if tag["name"] == "Unpainted"
        else f"Bright {tag['name']} Back Paint #{num}"
    )
    return {
        "tag_number": num,
        "tag_color": tag["name"],
        "tag_color_hex": tag["hex"],
        "tag_emoji": tag["emoji"],
        "tag_label": f"{tag['emoji']} {tag['name']} #{num}",
        "physical_description": phys
    }
GEMINI_SYSTEM_INSTRUCTION = (
    "You are PoultrySense AI's expert poultry veterinary and ethology diagnostic engine.\n"
    "Your objective is to evaluate multimodal chicken observations consisting of:\n"
    "1. A cropped camera snapshot of a flagged chicken ('flagged_chicken.jpg') flagged by YOLO/ByteTrack or environmental sensors.\n"
    "2. Quantitative telemetry data including stationary duration, optical flow motion, lethargy markers, flock isolation, and ambient environmental sensor vectors (DHT22 temperature & humidity).\n\n"
    "DIAGNOSTIC GUIDELINES:\n"
    "- Distinguish between physiological rest/sleep/standing vs pathological lethargy/illness.\n"
    "- Normal rest/sleep/standing: smooth plumage, bright red comb, head upright or tucked, resting in flock proximity, alertness.\n"
    "- Pathological markers: ruffled/dirty plumage, closed eyes, drooped wings resting on litter, hunched 'sick bird' posture, cyanotic/pale comb, solitary isolation, inability to stand.\n"
    "- Ignore livestock-safe color paint/markers (e.g., red, blue, green, yellow) on the feathers/back — these are harmless farmer ID tags, NOT blood, wounds, or illness.\n"
    "- Correlate with climate: Temperature >30°C causes acute heat stress (panting, wing elevation, lethargy). Temperature <18°C causes cold huddling.\n"
    "- BEHAVIORAL POSTURE RECOGNITION GUIDELINES:\n"
    "  * 'Standing': Bird is on its feet with head held upright looking around at surroundings. Do NOT assume it is pecking or feeding unless the snapshot clearly shows the beak in direct contact with or pointing straight down at the ground.\n"
    "  * 'Resting': Bird is sitting calmly on litter or stationary with eyes closed/relaxed, smooth plumage, bright comb. This is normal healthy physiological rest/sleep, NOT illness.\n"
    "  * 'Walking': Bird is actively moving its legs across the floor.\n"
    "  * 'Pecking': Bird is actively dipping its head downward to feed or forage on the ground.\n"
    "- SEVERITY RATING CRITERIA (strictly follow):\n"
    "  * 'Low': Bird is HEALTHY, alert, standing, resting, feeding, or shows NO signs of disease/distress. If plumage and comb are normal, severity MUST be 'Low' (even if flagged for stationary duration).\n"
    "  * 'Medium': Mild watch or environmental discomfort (slight panting from heat, but alert and upright).\n"
    "  * 'High': Moderate distress, noticeable lethargy, hunched posture, ruffled feathers.\n"
    "  * 'Critical': Severe emergency, collapsed, unable to stand, acute respiratory distress, moribund.\n"
    "- Output MUST strictly conform to the required JSON schema with fields: severity, reason, and farmer_action.\n"
    "- The 'severity' field must be one of: 'Low', 'Medium', 'High', 'Critical'."
)


class GeminiVerdictEngine:
    """
    Multimodal Gemini 2.5 Flash Health Diagnostic Engine for PoultrySense.

    Architecture:
    1. YOLO/ByteTrack or environmental sensors detect abnormal behaviors (prolonged immobility, lethargic posture,
       flock isolation, or heat/cold stress).
    2. Automatically crops and saves temporary snapshot ('flagged_chicken.jpg').
    3. Global timestamp-based cooldown (15 minutes = 900 seconds) ensures no duplicate queries or SMS alerts across the entire flock,
       preventing duplicate notifications when tracker IDs switch upon exit/re-entry.
    4. Gemini 2.5 Flash evaluates both cropped image and text telemetry with enforced JSON schema.
    5. Saves diagnostic verdict directly to Firebase Realtime Database.
    6. Dispatches SMS alert via sms-gate.app if severity is High or Critical, wrapped in try-except.
    """

    def __init__(self):
        self.verdicts = {}              # track_id -> full verdict dict from Gemini
        self.active_alerts = {}         # track_id -> alert dict (for /alerts endpoint)
        self.chicken_summaries = {}     # track_id -> 1-sentence reason (backwards compat)
        # Gemini is an escalation layer, never part of the live frame path.
        # An environment variable or local configuration can still override this.
        self.model_name = "gemini-3.6-flash"
        self.api_key = self._find_api_key()
        self.client = None
        self._init_client()

        # Sequential verdict queue: one Gemini query at a time, no main-loop blocking,
        # no artificial 20 s gap, no global _query_in_progress flag. Every flagged
        # bird gets checked in order; per-bird 15-min cooldown still prevents dupes.
        self._verdict_queue = queue.Queue(maxsize=VERDICT_QUEUE_MAXSIZE)
        # Track IDs that are queued OR currently being evaluated. A second
        # trigger for the same bird while it is pending is dropped, so the
        # queue can never fill with duplicates.
        self._pending_track_ids = set()
        self._queue_lock = threading.Lock()
        self._worker_thread = threading.Thread(target=self._verdict_queue_worker, daemon=True)
        self._worker_thread.start()

    def _find_api_key(self):
        global GLOBAL_ALERT_COOLDOWN_SEC
        # 1. Environment variable
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        model = os.environ.get("GEMINI_MODEL", "").strip()
        if model:
            self.model_name = model
        # 2. Local config json
        cfg_path = os.path.join(SCRIPT_DIR, "gemini_config.json")
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    k = data.get("gemini_api_key", "").strip()
                    m = data.get("model", "").strip()
                    if m:
                        self.model_name = m
                    cd = data.get("cooldown_seconds")
                    if cd is not None:
                        try:
                            GLOBAL_ALERT_COOLDOWN_SEC = float(cd)
                        except Exception:
                            pass
                    if k and k != "YOUR_GEMINI_API_KEY_HERE" and not key:
                        key = k
            except Exception:
                pass
        # 3. Local .env file
        if not key:
            env_path = os.path.join(SCRIPT_DIR, ".env")
            if os.path.exists(env_path):
                try:
                    with open(env_path, "r", encoding="utf-8") as f:
                        for line in f:
                            if line.strip().startswith("GEMINI_API_KEY="):
                                k = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
                                if k:
                                    key = k
                            elif line.strip().startswith("GEMINI_MODEL="):
                                m = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
                                if m:
                                    self.model_name = m
                except Exception:
                    pass
        return key

    def _init_client(self):
        if self.api_key and HAS_GEMINI:
            try:
                self.client = genai.Client(api_key=self.api_key)
                print(f"[Gemini] ✓ Initialized multimodal diagnostic engine ({self.model_name}).")
            except Exception as e:
                print(f"[Gemini] Client init notice: {e}")
        else:
            if not self.api_key:
                print("[Gemini] Notice: GEMINI_API_KEY not found. Operating in local heuristic-only mode.")
                print("                  Add key to poultrysense_ai/gemini_config.json to enable Gemini multimodal verdicts.")

    def request_verdict_async(self, track_id, stats, baseline, anomaly_info, crop, curr_time, is_isolated, stationary_sec, snapshot_path=None, abnormal_flags=None, behavior_label="stand"):
        """
        Triggers asynchronous multimodal analysis with Gemini.
        Each chicken has its own cooldown; a short system-wide gap keeps calls
        from firing at the same instant.
        """
        # 1. Per-chicken cooldown — one bird's alert never silences the flock.
        if is_track_cooldown_active(track_id, curr_time):
            return False

        # 2. One pending/running request per bird. Cooldown normally covers
        #    this, but an expired cooldown while the worker is still busy must
        #    not enqueue a duplicate.
        with self._queue_lock:
            if track_id in self._pending_track_ids:
                return False
            if self._verdict_queue.full():
                print(f"[Gemini] Queue full ({VERDICT_QUEUE_MAXSIZE}); dropping request for Chicken #{track_id}.")
                return False
            self._pending_track_ids.add(track_id)

        # 3. Stamp this bird's window now, so the cooldown starts when we ask,
        #    not when Gemini answers. A failed call re-stamps a short backoff
        #    in _verdict_worker.
        record_track_alert(track_id, curr_time)

        # The crop is copied into the background queue. Disk encoding happens in
        # that worker so a flagged event never pauses live detection.
        if snapshot_path is None:
            snapshot_path = os.path.join(SCRIPT_DIR, f"flagged_chicken_{track_id}.jpg")
        snapshot_crop = crop.copy() if crop is not None and crop.size > 0 else None

        # 4. Enqueue for the sequential background worker (non-blocking).
        try:
            self._verdict_queue.put_nowait((
                track_id, stats, baseline, anomaly_info, snapshot_path, snapshot_crop,
                curr_time, is_isolated, stationary_sec, abnormal_flags, behavior_label
            ))
        except queue.Full:
            with self._queue_lock:
                self._pending_track_ids.discard(track_id)
            # Do not leave a cooldown stamped for a request that never ran.
            with _global_cooldown_lock:
                _last_alert_timestamp_by_id.pop(track_id, None)
            print(f"[Gemini] Queue full ({VERDICT_QUEUE_MAXSIZE}); dropping request for Chicken #{track_id}.")
            return False
        return True

    def _verdict_queue_worker(self):
        """Single background worker: drains the verdict queue sequentially so every
        flagged bird gets checked without blocking the detection loop."""
        while True:
            try:
                item = self._verdict_queue.get(timeout=1.0)
            except Exception:
                continue
            track_id = item[0]
            try:
                (track_id, stats, baseline, anomaly_info, snapshot_path, snapshot_crop,
                 curr_time, is_isolated, stationary_sec, abnormal_flags, behavior_label) = item
                if verdict_request_is_stale(curr_time):
                    print(f"[Gemini] Dropping stale request for Chicken #{track_id} "
                          f"({time.time() - curr_time:.0f}s old).")
                    continue
                if snapshot_crop is not None:
                    try:
                        cv2.imwrite(snapshot_path, snapshot_crop)
                    except Exception as ex_save:
                        print(f"[Vision Engine] Notice saving flagged snapshot: {ex_save}")
                self._verdict_worker(
                    track_id, stats, baseline, anomaly_info, snapshot_path,
                    curr_time, is_isolated, stationary_sec, abnormal_flags, behavior_label
                )
            except Exception as ex:
                print(f"[Gemini] Verdict worker error: {ex}")
            finally:
                with self._queue_lock:
                    self._pending_track_ids.discard(track_id)
                self._verdict_queue.task_done()
            # small polite gap between Gemini calls
            time.sleep(1.0)

    def _verdict_worker(self, track_id, stats, baseline, anomaly_info, snapshot_path, curr_time, is_isolated, stationary_sec, abnormal_flags=None, behavior_label="stand"):
        """
        Background worker: passes cropped image snapshot and telemetry vectors to Gemini,
        enforces schema and saves the verdict to Firebase RTDB. Per-bird SMS is not
        sent here; the farmer gets one summary when the scan completes.
        """
        try:
            score = anomaly_info.get("anomaly_score", 0)
            tier = anomaly_info.get("anomaly_tier", "Normal")
            sub = anomaly_info.get("sub_scores", {})

            # Fetch live coop environmental climate from sensor / Firebase
            curr_temp, curr_hum, climate_str = get_current_climate()
            temp_str = f"{curr_temp:.1f}°C" if curr_temp is not None else "Sensor offline / not connected"
            hum_str = f"{curr_hum:.1f}%" if curr_hum is not None else "Sensor offline / not connected"

            climate_note = "Normal ambient thermal range"
            if curr_temp is not None:
                if curr_temp > 30.0:
                    climate_note = "HEAT STRESS (Elevated ambient temperature > 30°C, high risk of heat-induced lethargy and panting)"
                elif curr_temp < 18.0:
                    climate_note = "COLD STRESS (Low ambient temperature < 18°C, high risk of huddled immobility)"

            flags_summary = ", ".join(abnormal_flags) if abnormal_flags else "Flagged behavioral anomaly"
            baseline_trusted = bool(anomaly_info.get("baseline_trusted", False))
            baseline_state = (
                "ESTABLISHED individual multi-day baseline"
                if baseline_trusted
                else "STILL COLLECTING - no reliable long-term profile yet"
            )
            baseline_deviations = anomaly_info.get("deviations") or []
            deviation_summary = (
                "; ".join(baseline_deviations)
                if baseline_deviations
                else "No reliable deviation from this chicken's own baseline"
            )

            # Default local heuristic fallback. This is explicitly NOT a Gemini
            # verdict; the app must be able to tell them apart.
            gemini_evaluated = False
            gemini_failure_reason = ""
            if self.client is None:
                gemini_failure_reason = "Gemini client unavailable"
            elif not os.path.exists(snapshot_path):
                gemini_failure_reason = "Snapshot missing"
            verdict_severity = "Low" if score < 30 else ("Medium" if score < 60 else ("High" if score < 80 else "Critical"))
            verdict_reason = f"Chicken #{track_id} flagged: {flags_summary} (Local score: {score}%)."
            verdict_farmer_action = "Continue monitoring flock; ensure adequate ventilation and clean water."

            # Multimodal Gemini analysis
            if self.client is not None and os.path.exists(snapshot_path):
                try:
                    with open(snapshot_path, "rb") as f:
                        img_bytes = f.read()

                    image_part = types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg")

                    telemetry_prompt = (
                        f"[POULTRYSENSE MULTIMODAL TELEMETRY LOG]\n"
                        f"- Target Chicken ID: #{track_id}\n"
                        f"- Flagged Anomaly Triggers: {flags_summary}\n"
                        f"- Individual Baseline: {baseline_state}\n"
                        f"- Baseline Deviations: {deviation_summary}\n"
                        f"- Posture State: {POSTURE_LABELS.get(behavior_label, behavior_label)} "
                        f"(held {stationary_sec:.1f}s)\n"
                        f"- Stationary Duration (supporting context only): {stationary_sec:.1f}s\n"
                        f"- Continuous Inactivity (supporting context only): {stats.get('continuous_inactivity_sec', stationary_sec):.1f}s\n"
                        f"- Total Observed Time: {stats.get('observed_sec', 0.0):.1f}s\n"
                        f"- Average Optical Motion: {stats.get('avg_motion', 0.0):.2f} px/frame\n"
                        f"- Behavior Time Distribution: Resting {stats.get('rest_pct', 0.0)}% | Walking {stats.get('walk_pct', 0.0)}% | Feeding {stats.get('feed_pct', 0.0)}%\n"
                        f"- Spatial Proximity: {'Isolated from flock' if is_isolated else 'Within flock cluster'} ({stats.get('isolation_pct', 0.0):.1f}% time isolated)\n\n"
                        f"[COOP ENVIRONMENTAL SENSOR VECTORS]\n"
                        f"- Ambient Temperature: {temp_str} (Normal Thermal Comfort: 20°C - 26°C)\n"
                        f"- Relative Humidity: {hum_str} (Ideal Range: 50% - 70%)\n"
                        f"- Climate Stress Status: {climate_note}\n\n"
                        f"[ANALYSIS TASK]\n"
                        f"Evaluate the attached cropped snapshot ('flagged_chicken.jpg') alongside these sensor and behavioral telemetry vectors.\n"
                        f"Determine whether this flagged anomaly represents healthy physiological resting/sleep or pathological lethargy, heat/cold stress, or injury.\n"
                        f"Do NOT classify a chicken as abnormal only because it rested, stood, or did not move for a number of seconds or minutes. Different chickens have different normal activity. A stationary duration is supporting context, not primary evidence.\n"
                        f"Weigh the magnitude, consistency, frequency and combination of deviations from THIS chicken's own established baseline, plus the visual posture evidence.\n"
                        f"You MUST output valid JSON strictly conforming to the schema with fields 'severity', 'reason', and 'farmer_action'."
                    )

                    config = types.GenerateContentConfig(
                        system_instruction=GEMINI_SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        response_schema=ChickenDiagnosticVerdict,
                        temperature=0.2
                    )

                    # Model cascade: try requested model, fall back gracefully if rate/quota-limited
                    candidate_models = [self.model_name]
                    for fb in ["gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]:
                        if fb not in candidate_models:
                            candidate_models.append(fb)

                    response = None
                    used_model = self.model_name
                    for try_model in candidate_models:
                        try:
                            response = self.client.models.generate_content(
                                model=try_model,
                                contents=[image_part, telemetry_prompt],
                                config=config
                            )
                            if response:
                                used_model = try_model
                                break
                        except Exception as ex_call:
                            err_str = str(ex_call).lower()
                            if "quota" in err_str or "429" in err_str or "resource_exhausted" in err_str or "503" in err_str:
                                print(f"[Gemini] Model {try_model} rate/quota limit reached; attempting fallback...")
                                continue
                            else:
                                print(f"[Gemini] API error on {try_model}: {ex_call}")
                                break

                    # Parse structured response
                    parsed_data = None
                    if response is not None:
                        if hasattr(response, "parsed") and response.parsed is not None:
                            if isinstance(response.parsed, ChickenDiagnosticVerdict):
                                parsed_data = response.parsed.model_dump()
                            elif isinstance(response.parsed, dict):
                                parsed_data = response.parsed
                            else:
                                parsed_data = json.loads(json.dumps(response.parsed, default=str))

                        if parsed_data is None and hasattr(response, "text") and response.text:
                            raw_text = response.text.strip()
                            if raw_text.startswith("```"):
                                raw_text = raw_text.split("```")[1]
                                if raw_text.startswith("json"):
                                    raw_text = raw_text[4:]
                            raw_text = raw_text.strip()
                            parsed_data = json.loads(raw_text)

                    if isinstance(parsed_data, dict):
                        gemini_evaluated = True
                        raw_sev = str(parsed_data.get("severity", "Low")).strip().capitalize()
                        if raw_sev in ["Low", "Medium", "High", "Critical"]:
                            verdict_severity = raw_sev
                        elif "CRIT" in raw_sev.upper():
                            verdict_severity = "Critical"
                        elif "HIGH" in raw_sev.upper():
                            verdict_severity = "High"
                        elif "MED" in raw_sev.upper() or "MOD" in raw_sev.upper():
                            verdict_severity = "Medium"
                        else:
                            verdict_severity = "Low"

                        verdict_reason = parsed_data.get("reason", verdict_reason)
                        verdict_farmer_action = parsed_data.get("farmer_action", verdict_farmer_action)

                        print(f"[Gemini {used_model}] ✓ Verdict for Chicken #{track_id}: {verdict_severity} — {verdict_reason}")

                except Exception as ex:
                    gemini_failure_reason = f"Gemini API error: {ex}"
                    print(f"[Gemini] API error for Chicken #{track_id}: {ex}")

                if not gemini_evaluated and not gemini_failure_reason:
                    gemini_failure_reason = "Gemini returned no parsable verdict"

            # Semantic consistency guard: if Gemini's diagnostic reason explicitly confirms the bird is healthy,
            # alert, or shows no signs of illness, enforce severity = 'Low' to eliminate false alarms!
            lower_reason = verdict_reason.lower()
            healthy_signals = [
                "shows no signs of illness",
                "no signs of illness",
                "no signs of disease",
                "no signs of stress",
                "normal physiological",
                "healthy physiological",
                "indicates normal",
                "normal resting and alertness",
                "rather than pathological",
                "healthy red comb",
                "alert posture with smooth plumage"
            ]
            pathological_signals = [
                "severe", "moribund", "respiratory distress", "unable to stand", "cyanotic", "acute lethargy"
            ]
            if any(hs in lower_reason for hs in healthy_signals) and not any(ps in lower_reason for ps in pathological_signals):
                if verdict_severity != "Low":
                    print(f"[Gemini] Auto-calibrated severity from {verdict_severity} to Low (diagnostic reason confirmed healthy/normal)")
                    verdict_severity = "Low"

            # Map severity to internal tier and label
            SEV_TO_TIER = {
                "Low": ("Normal", "Healthy"),
                "Medium": ("Monitor", "Monitor"),
                "High": ("Suspicious", "Needs Attention"),
                "Critical": ("High Concern", "Critical Alert")
            }
            v_tier, v_label = SEV_TO_TIER.get(verdict_severity, (tier, tier))

            # Calibrate anomaly score to match Gemini's expert diagnostic verdict
            if verdict_severity == "Low" or v_tier == "Normal":
                calibrated_score = min(score, 15)  # Confirmed healthy/normal
            elif verdict_severity == "Medium" or v_tier == "Monitor":
                calibrated_score = 40  # Monitor tier (30-59)
            elif verdict_severity == "High" or v_tier == "Suspicious":
                calibrated_score = max(65, min(score, 79))  # Suspicious tier (60-79)
            else:  # Critical / High Concern
                calibrated_score = max(85, score)  # High Concern tier (80-100)

            # Store the verdict in memory
            self.verdicts[track_id] = {
                "tier": v_tier,
                "label": v_label,
                "severity": verdict_severity,
                "anomaly_score": calibrated_score,
                "reason": verdict_reason,
                "recommendation": verdict_farmer_action,
                "farmer_action": verdict_farmer_action,
                "temperature": curr_temp,
                "humidity": curr_hum,
                "climate": climate_str,
                "gemini_evaluated": gemini_evaluated,
                "verdict_source": "gemini" if gemini_evaluated else "local_fallback",
                "gemini_failure_reason": "" if gemini_evaluated else gemini_failure_reason,
                "timestamp": curr_time
            }

            self.chicken_summaries[track_id] = f"Gemini: {verdict_reason}" if gemini_evaluated else ""

            alert_obj = {
                "chicken_id": track_id,
                "status": f"{v_label} • Chicken #{track_id}",
                "severity": verdict_severity,
                "reason": verdict_reason,
                "farmer_action": verdict_farmer_action,
                "recommendation": verdict_farmer_action,
                "anomaly_score": calibrated_score,
                "anomaly_tier": v_tier,
                "behavior": f"Stationary {stationary_sec:.0f}s • Resting {stats.get('rest_pct', 0.0)}%",
                "duration_sec": round(stationary_sec, 1),
                "stationary_sec": round(stationary_sec, 1),
                "temperature": curr_temp,
                "humidity": curr_hum,
                "climate": climate_str,
                "gemini_evaluated": gemini_evaluated,
                "verdict_source": "gemini" if gemini_evaluated else "local_fallback",
                "gemini_failure_reason": "" if gemini_evaluated else gemini_failure_reason,
                "model": self.model_name,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "timestamp_epoch": time.time()
            }
            if v_tier == "Normal" or verdict_severity == "Low":
                self.active_alerts.pop(track_id, None)
            else:
                snap_b64 = encode_alert_snapshot_b64(snapshot_path)
                if snap_b64:
                    alert_obj["snapshot_b64"] = snap_b64
                self.active_alerts[track_id] = alert_obj

            # 1. Save Gemini's JSON diagnostic verdict directly to Firebase Realtime Database
            sync_verdict_to_firebase(alert_obj)

            # 2. No per-bird SMS here. The farmer gets one summary SMS when the
            #    scan completes (see scan_stop), so a noisy minute cannot spam them.
            # 3. A successful Gemini call keeps the full per-bird cooldown. A
            #    failed/missing-image call only gets a short retry backoff, so
            #    one network error cannot hide a sick bird for 15 minutes.
            if not gemini_evaluated:
                record_track_failure(track_id)

        finally:
            pass

        return alert_obj

    def get_verdict(self, track_id):
        """Returns the latest Gemini verdict for a chicken, or None if not yet evaluated."""
        return self.verdicts.get(track_id)

    def get_active_alerts(self):
        return list(self.active_alerts.values())

    def get_chicken_summary(self, track_id):
        return self.chicken_summaries.get(track_id, "")


# Global Multi-Stage Architecture Instances
behavior_history = ChickenBehaviorHistory(window_sec=180.0)
anomaly_engine = AnomalyDetectionEngine()
gemini_escalator = GeminiVerdictEngine()



def classification_worker(beh_model, hlth_model, beh_imgsz=None, hlth_imgsz=None):
    """Background worker that continuously classifies chicken health and behavior
    on a secondary core without blocking the video tracking loop."""
    if beh_imgsz is None:
        beh_imgsz = CLASSIFIER_IMGSZ
    if hlth_imgsz is None:
        hlth_imgsz = HEALTH_CLASSIFIER_IMGSZ

    while True:
        try:
            disp_id, crop, run_behavior, run_health = classification_queue.get(timeout=1.0)
        except Exception:
            continue

        b_label = None
        unhealthy_prob = None

        if run_behavior and beh_model is not None:
            try:
                beh_kwargs = {"source": crop, "imgsz": beh_imgsz, "verbose": False}
                if not str(getattr(beh_model, "model_name", "") or "").lower().endswith(".onnx"):
                    beh_kwargs["device"] = "cpu"
                b_res = beh_model.predict(**beh_kwargs)[0]
                b_label = BEHAVIOR_NAMES.get(int(b_res.probs.top1), "stand")
            except Exception as ex_beh:
                print(f"[CLASSIFY] Behavior inference failed: {ex_beh}")

        if run_health and hlth_model is not None:
            try:
                hlth_kwargs = {"source": crop, "imgsz": hlth_imgsz, "verbose": False}
                if not str(getattr(hlth_model, "model_name", "") or "").lower().endswith(".onnx"):
                    hlth_kwargs["device"] = "cpu"
                h_res = hlth_model.predict(**hlth_kwargs)[0]
                # In PoultrySense_HealthClassifier: index 0 is Healthy, index 1 is Unhealthy
                if h_res.probs is not None and len(h_res.probs.data) >= 2:
                    unhealthy_prob = float(h_res.probs.data[1])
            except Exception as ex_hlth:
                print(f"[CLASSIFY] Health inference failed: {ex_hlth}")

        # Never write a fabricated "healthy" result on failure: leave the
        # previous entry in place and let CLASSIFICATION_MAX_AGE_SEC expire it.
        if b_label is None and unhealthy_prob is None:
            continue

        with classification_lock:
            previous = track_classifications.get(disp_id, {})
            updated_at = time.time()
            track_classifications[disp_id] = {
                "behavior": b_label if b_label is not None else previous.get("behavior", "stand"),
                "unhealthy_prob": (
                    unhealthy_prob if unhealthy_prob is not None
                    else previous.get("unhealthy_prob", 0.0)
                ),
                "behavior_time": updated_at if b_label is not None else previous.get("behavior_time", 0.0),
                "health_time": updated_at if unhealthy_prob is not None else previous.get("health_time", 0.0),
                "time": updated_at
            }



# --- Threaded Camera Reader for 30 FPS capture ---
# Camera backends in order of preference.
#
# MSMF first because it is the only Windows backend that implements
# CAP_PROP_BUFFERSIZE, and a buffer of 1 is what stops the driver handing back
# frames that are already several frames old. DSHOW never implemented that
# property (get() returns -1, set() returns False), so it falls back to a
# driver-managed queue that we can only flush at open time.
# Camera backends in order of preference. MSMF first (buffer control), DSHOW
# second (higher resolutions on some cameras). Override with
# POULTRYSENSE_CAMERA_BACKEND=DSHOW (or MSMF/ANY) to force a backend.
_forced_backend = os.environ.get("POULTRYSENSE_CAMERA_BACKEND", "").strip().upper()
if _forced_backend in ("MSMF", "DSHOW", "ANY"):
    CAMERA_BACKEND_PREFERENCE = ((_forced_backend, "CAP_" + _forced_backend),)
else:
    CAMERA_BACKEND_PREFERENCE = (
        ("MSMF", "CAP_MSMF"),
        ("DSHOW", "CAP_DSHOW"),
        ("ANY", "CAP_ANY"),
    )


def fourcc_to_str(value):
    """Decode an OpenCV FOURCC integer into its four-character code.

    Returns an empty string when the backend does not report a codec.
    """
    try:
        value = int(value)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    code = "".join(chr((value >> (8 * i)) & 0xFF) for i in range(4))
    return code if code.isprintable() and code.strip() else ""


def next_backoff(current, maximum=5.0):
    """Exponential backoff with a ceiling so a dead camera cannot spin."""
    return min(max(0.05, float(current) * 2.0), float(maximum))


def configure_capture(cap, width, height, fps, want_mjpg=True, flush_frames=3):
    """Apply the requested capture mode and report what the driver accepted.

    ``VideoCapture.set()`` on Windows returns ``True`` for any *known*
    property even when the driver rejects the value, so every request is
    verified by reading the property back.

    ``flush_frames`` discards frames the driver queued during negotiation.
    It is skipped on reconnect, where a half-initialised device can block
    indefinitely inside ``grab()``.
    """
    def _get(prop, default=0.0):
        try:
            value = cap.get(prop)
            return default if value is None else float(value)
        except Exception:
            return default

    def _set(prop, value):
        try:
            return bool(cap.set(prop, value))
        except Exception:
            return False

    # FOURCC must be negotiated before width/height: UVC drivers lock the
    # supported format list once a resolution has been selected.
    if want_mjpg:
        _set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))

    _set(cv2.CAP_PROP_FRAME_WIDTH, width)
    _set(cv2.CAP_PROP_FRAME_HEIGHT, height)
    _set(cv2.CAP_PROP_FPS, fps)

    # Buffer control: -1 means the backend has no such property at all.
    buffer_ok = _get(cv2.CAP_PROP_BUFFERSIZE, -1.0) == 1.0
    if not buffer_ok:
        _set(cv2.CAP_PROP_BUFFERSIZE, 1)
        buffer_ok = _get(cv2.CAP_PROP_BUFFERSIZE, -1.0) == 1.0

    # Auto-exposure: 0.25 = automatic, 0.75 = manual. Only touch it when the
    # driver actually reports the property, otherwise the request is a no-op
    # that used to be logged as if it had worked.
    auto_exposure = _get(cv2.CAP_PROP_AUTO_EXPOSURE, -1.0)
    exposure_set = None
    if auto_exposure >= 0.0:
        _set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)
        exposure_set = _get(cv2.CAP_PROP_AUTO_EXPOSURE, -1.0)

    _set(cv2.CAP_PROP_BRIGHTNESS, 128)
    _set(cv2.CAP_PROP_CONTRAST, 40)

    # Flush whatever the driver queued while the format was being negotiated.
    for _ in range(max(0, int(flush_frames))):
        try:
            cap.grab()
        except Exception:
            break

    codec = fourcc_to_str(_get(cv2.CAP_PROP_FOURCC, 0.0))
    return {
        "codec": codec,
        "mjpg_requested": bool(want_mjpg),
        "mjpg_applied": codec.upper() == "MJPG",
        "width": int(_get(cv2.CAP_PROP_FRAME_WIDTH, 0.0)),
        "height": int(_get(cv2.CAP_PROP_FRAME_HEIGHT, 0.0)),
        "fps": _get(cv2.CAP_PROP_FPS, 0.0),
        "buffer_control": buffer_ok,
        "auto_exposure": exposure_set,
    }


class ThreadedCamera:
    """Reads frames from the camera in a background thread so capture
    is decoupled from the (slower) YOLO inference loop.

    The reader keeps only the newest frame, reopens the device after a run of
    failed reads instead of spinning at 100% CPU, and reports the mode the
    driver actually negotiated rather than the one that was requested.
    """

    # Consecutive failed reads before the device is considered dead.
    RECONNECT_AFTER = 5
    MAX_BACKOFF_SEC = 5.0
    # Give the driver time to tear the old stream down before reopening.
    RECONNECT_SETTLE_SEC = 0.5

    def __init__(self, camera_index=EXTERNAL_CAMERA_INDEX,
                 width=None, height=None, fps=None):
        self._buffer = FrameBuffer()
        self._ret = False
        self._running = False
        self._thread = None
        self._cap_lock = threading.Lock()
        self._switch_lock = threading.Lock()
        self._switching = False
        self._last_backend_attr = None
        self._last_frame_time = 0.0
        self._stats = {"frames": 0, "read_failures": 0, "reconnects": 0}
        self.was_rewound = False
        self.is_video_file = False

        self._preferred_index = camera_index
        self.index = camera_index
        self.width = int(width if width is not None
                         else os.environ.get("POULTRYSENSE_CAM_WIDTH", "640"))
        self.height = int(height if height is not None
                          else os.environ.get("POULTRYSENSE_CAM_HEIGHT", "480"))
        self.fps = float(fps if fps is not None
                         else os.environ.get("POULTRYSENSE_CAM_FPS", "30"))
        self.want_mjpg = os.environ.get(
            "POULTRYSENSE_CAM_CODEC", "MJPG"
        ).strip().upper() != "NONE"

        self.cap = None
        self.backend_name = "?"
        self.mode = {}
        self._open(camera_index)

    def _index_candidates(self, camera_index):
        candidates = [camera_index]
        if camera_index != FALLBACK_CAMERA_INDEX:
            candidates.append(FALLBACK_CAMERA_INDEX)
        return candidates

    def _try_open(self, index):
        """Open ``index`` on the first backend that yields a working capture."""
        for backend_name, attr in CAMERA_BACKEND_PREFERENCE:
            api = getattr(cv2, attr, None)
            if api is None:
                continue
            cap = cv2.VideoCapture(index, api)
            if not cap.isOpened():
                cap.release()
                continue
            mode = configure_capture(cap, self.width, self.height, self.fps, self.want_mjpg)
            self.cap = cap
            self.index = index
            self.backend_name = backend_name
            self.mode = mode
            self._log_opened(index, backend_name, mode)
            return True
        return False

    def _open(self, camera_index):
        # 0. Check for video or image simulation source (POULTRYSENSE_VIDEO_SOURCE)
        video_src = os.environ.get("POULTRYSENSE_VIDEO_SOURCE", "").strip()
        if not video_src and isinstance(camera_index, str):
            video_src = camera_index

        image_extensions = (".jfif", ".jpg", ".jpeg", ".png", ".bmp", ".webp")

        if video_src:
            candidate_paths = [
                video_src,
                os.path.join(SCRIPT_DIR, video_src),
            ]
            base, ext = os.path.splitext(video_src)
            if not ext:
                for img_ext in image_extensions:
                    candidate_paths.append(video_src + img_ext)
                    candidate_paths.append(os.path.join(SCRIPT_DIR, video_src + img_ext))

            candidate_paths.extend([
                os.path.join(SCRIPT_DIR, "5mins chicken.mp4"),
                os.path.join(SCRIPT_DIR, "4mins chicken.mp4"),
                os.path.join(SCRIPT_DIR, "picture of bantres.jfif"),
                os.path.join(SCRIPT_DIR, "pciture of bantres.jfif"),
                os.path.join(SCRIPT_DIR, "picture of bantres.jpg"),
                os.path.join(SCRIPT_DIR, "bantres.jpg"),
                os.path.join(SCRIPT_DIR, "bantres.mp4"),
                os.path.join(SCRIPT_DIR, "chicken_coop_simulation.mp4")
            ])

            for p in candidate_paths:
                if not os.path.exists(p) or os.path.isdir(p):
                    continue

                p_lower = p.lower()
                is_img = p_lower.endswith(image_extensions)

                # Check if it's an image file
                if is_img:
                    img = cv2.imread(p)
                    if img is not None:
                        h, w = img.shape[:2]
                        self.static_frame = img
                        self.is_image_file = True
                        self.is_video_file = True
                        self.index = p
                        self.backend_name = "ImageSimulation"
                        self.width = w
                        self.height = h
                        self.fps = 30.0
                        print(f"[INFO] Running in SIMULATION MODE with picture: {p} ({w}x{h} @ {self.fps:.0f} FPS continuous feed)")
                        return True

                # Video file capture
                cap = cv2.VideoCapture(p)
                if cap.isOpened():
                    if hasattr(cv2, 'CAP_PROP_ORIENTATION_AUTO'):
                        try:
                            cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)
                        except Exception:
                            pass
                    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    if total_frames == 1 or is_img:
                        ret, img = cap.read()
                        cap.release()
                        if ret and img is not None:
                            h, w = img.shape[:2]
                            self.static_frame = img
                            self.is_image_file = True
                            self.is_video_file = True
                            self.index = p
                            self.backend_name = "ImageSimulation"
                            self.width = w
                            self.height = h
                            self.fps = 30.0
                            print(f"[INFO] Running in SIMULATION MODE with picture: {p} ({w}x{h} @ {self.fps:.0f} FPS continuous feed)")
                            return True

                    self.cap = cap
                    self.index = p
                    self.backend_name = "VideoSimulation"
                    self.is_video_file = True
                    self.is_image_file = False
                    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 640)
                    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 480)
                    fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
                    self.fps = fps if fps > 0 else 30.0
                    print(f"[INFO] Running in SIMULATION MODE with video: {p} ({w}x{h} @ {self.fps:.0f} FPS)")
                    return True

        for index in self._index_candidates(camera_index):
            if self._try_open(index):
                return True
        print("[ERROR] No camera could be opened!")
        return False

    def _log_opened(self, index, backend_name, mode):
        codec = mode.get("codec") or "unreported"
        if mode.get("mjpg_applied"):
            codec_note = f"codec={codec} (MJPG confirmed)"
        elif mode.get("codec"):
            codec_note = f"codec={codec} (driver refused MJPG; using native format)"
        elif mode.get("mjpg_requested"):
            codec_note = "codec=unreported (backend does not expose FOURCC)"
        else:
            codec_note = "codec=unreported"

        if mode.get("buffer_control"):
            buffer_note = "buffer=1 (no stale frames)"
        else:
            buffer_note = "buffer=driver-managed (flushed at open)"

        exposure = mode.get("auto_exposure")
        exposure_note = (
            "auto-exposure=on" if exposure is not None and exposure <= 0.5
            else "auto-exposure=manual" if exposure is not None
            else "auto-exposure=unsupported"
        )

        print(
            f"[INFO] Camera opened: index={index}, backend={backend_name}, "
            f"{codec_note}, res={mode.get('width')}x{mode.get('height')}, "
            f"fps={float(mode.get('fps') or 0.0):.0f}, {buffer_note}, {exposure_note}"
        )

        if index != self._preferred_index:
            print(
                f"[WARN] Preferred camera {self._preferred_index} unavailable; "
                f"using camera {index}. Reconnect the coop camera and restart to switch back."
            )

    def start(self):
        if self._running:
            return self
        self._running = True
        self._thread = threading.Thread(
            target=self._reader_loop, name="camera-reader", daemon=True
        )
        self._thread.start()
        return self

    def _reader_loop(self):
        failures = 0
        backoff = 0.25
        is_sim = getattr(self, "is_video_file", False)
        is_image = getattr(self, "is_image_file", False)

        # Static image simulation: stream the static image continuously at target fps
        if is_image and getattr(self, "static_frame", None) is not None:
            frame_interval = 1.0 / max(1.0, self.fps)
            while self._running:
                self._ret = True
                self._last_frame_time = time.monotonic()
                self._stats["frames"] += 1
                self._buffer.publish(self.static_frame.copy())
                time.sleep(frame_interval)
            return

        while self._running:
            if getattr(self, "_switching", False):
                time.sleep(0.05)
                continue
            cap = self.cap
            ret, frame = (False, None) if cap is None else cap.read()

            if is_sim and not ret and cap is not None:
                # Video simulation reached end: rewind to beginning for seamless infinite loop
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                self.was_rewound = True
                ret, frame = cap.read()
                if not ret or frame is None:
                    # Instant reopen to guarantee continuous zero-freeze looping without backoff
                    with self._cap_lock:
                        if self.cap is not None:
                            try:
                                self.cap.release()
                            except Exception:
                                pass
                        self.cap = cv2.VideoCapture(self.index)
                        cap = self.cap
                    if cap is not None and cap.isOpened():
                        if hasattr(cv2, 'CAP_PROP_ORIENTATION_AUTO'):
                            try:
                                cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)
                            except Exception:
                                pass
                        ret, frame = cap.read()

            if ret and frame is not None:
                failures = 0
                backoff = 0.25
                self._ret = True
                self._last_frame_time = time.monotonic()
                self._stats["frames"] += 1
                self._buffer.publish(frame)
                if is_sim:
                    time.sleep(max(0.001, 1.0 / max(1.0, self.fps)))
                continue

            # A failed read must never spin the CPU: back off, then reopen.
            failures += 1
            self._ret = False
            self._stats["read_failures"] += 1
            if failures >= self.RECONNECT_AFTER:
                failures = 0
                if self._reconnect():
                    # Device is back: read again immediately instead of
                    # sleeping out the backoff we accumulated while it was dead.
                    backoff = 0.25
                    continue
            time.sleep(backoff)
            backoff = next_backoff(backoff, self.MAX_BACKOFF_SEC)

    def _reconnect(self):
        if getattr(self, "is_image_file", False):
            return True

        with self._cap_lock:
            old = self.cap
            self.cap = None
        if old is not None:
            try:
                old.release()
            except Exception:
                pass

        if getattr(self, "is_video_file", False):
            cap = cv2.VideoCapture(self.index)
            if cap.isOpened():
                if hasattr(cv2, 'CAP_PROP_ORIENTATION_AUTO'):
                    try:
                        cap.set(cv2.CAP_PROP_ORIENTATION_AUTO, 1)
                    except Exception:
                        pass
                self.cap = cap
                self.was_rewound = True
                return True
            return False

        self._stats["reconnects"] += 1
        print(
            f"[WARN] Camera {self.index} stopped delivering frames; "
            f"reopening (attempt {self._stats['reconnects']})."
        )
        time.sleep(self.RECONNECT_SETTLE_SEC)

        for backend_name, attr in CAMERA_BACKEND_PREFERENCE:
            api = getattr(cv2, attr, None)
            if api is None:
                continue
            cap = cv2.VideoCapture(self.index, api)
            if not cap.isOpened():
                cap.release()
                continue
            mode = configure_capture(
                cap, self.width, self.height, self.fps, self.want_mjpg,
                flush_frames=0,
            )
            with self._cap_lock:
                self.cap = cap
            self.backend_name = backend_name
            self.mode = mode
            self._log_opened(self.index, backend_name, mode)
            return True
        return False

    def info(self):
        """Report the negotiated mode and reader health for /status."""
        since_frame = None
        if self._last_frame_time:
            since_frame = round(time.monotonic() - self._last_frame_time, 2)
        is_image = getattr(self, "is_image_file", False)
        return {
            "index": self.index,
            "backend": self.backend_name,
            "codec": self.mode.get("codec", "STATIC_IMAGE" if is_image else ""),
            "mjpg_applied": bool(self.mode.get("mjpg_applied")),
            "width": self.width if is_image else self.mode.get("width", 0),
            "height": self.height if is_image else self.mode.get("height", 0),
            "fps": round(float(self.fps or 0.0), 1),
            "buffer_control": True if is_image else bool(self.mode.get("buffer_control")),
            "auto_exposure": self.mode.get("auto_exposure"),
            "frames": self._stats["frames"],
            "read_failures": self._stats["read_failures"],
            "reconnects": self._stats["reconnects"],
            "seconds_since_frame": since_frame,
            "reader_alive": bool(self._thread and self._thread.is_alive()),
        }

    def read(self):
        frame, _ = self._buffer.read()
        return self._ret, frame.copy() if frame is not None else None

    def read_newer(self, last_generation, timeout=0.5):
        """Block until a camera frame newer than ``last_generation`` arrives.

        Returns ``(ret, frame, generation)``. This lets the preview publisher
        run at the camera's true frame rate instead of busy-looping on the
        latest cached frame.
        """
        frame, generation = self._buffer.wait_for_newer(
            last_generation, timeout=timeout
        )
        if frame is None:
            return False, None, generation
        # A buffered frame is valid even if the most recent read failed, so
        # report success on the frame rather than on the last device read.
        return True, frame.copy(), generation

    def isOpened(self):
        if getattr(self, "is_image_file", False) and getattr(self, "static_frame", None) is not None:
            return True
        with self._cap_lock:
            return self.cap is not None and self.cap.isOpened()

    def _open_with_retry(self, index, timeout_sec=0.6):
        """Open ``index`` fast: try immediately, only retry briefly on failure.

        The camera driver usually frees the old handle at once, so the old
        fixed 0.4 s sleep is gone. The backend that last worked is probed
        first, which skips slow failed probes (e.g. MSMF on a busy device).
        """
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        backends = list(CAMERA_BACKEND_PREFERENCE)
        if self._last_backend_attr:
            backends.sort(key=lambda item: 0 if item[1] == self._last_backend_attr else 1)
        while True:
            for backend_name, attr in backends:
                api = getattr(cv2, attr, None)
                if api is None:
                    continue
                cap = cv2.VideoCapture(index, api)
                if not cap.isOpened():
                    cap.release()
                    continue
                mode = configure_capture(
                    cap, self.width, self.height, self.fps, self.want_mjpg,
                    flush_frames=0,
                )
                self.cap = cap
                self.backend_name = backend_name
                self.mode = mode
                self._last_backend_attr = attr
                self._log_opened(index, backend_name, mode)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.08)

    def switch_camera(self, target_index):
        """Switch camera device index dynamically without restarting the server.

        Always leaves a working camera behind: if the target cannot be opened,
        the previous camera is reopened instead of leaving the stream dead.
        """
        try:
            target_index = int(target_index)
        except (ValueError, TypeError):
            target_index = 0

        with self._switch_lock:
            self._switching = True
            started = time.monotonic()
            try:
                with self._cap_lock:
                    current_open = self.cap is not None and self.cap.isOpened()
                    if self.index == target_index and current_open:
                        print(f"[INFO] Camera already active at index {target_index}")
                        return True

                    old_index = self.index
                    old = self.cap
                    self.cap = None
                    if old is not None:
                        try:
                            old.release()
                        except Exception as e:
                            print(f"[WARN] Error releasing previous camera: {e}")

                    print(f"[INFO] Switching active camera from index {old_index} to index {target_index}...")
                    if self._open_with_retry(target_index):
                        self.index = target_index
                        self._preferred_index = target_index
                        self._stats["reconnects"] = 0
                        self._stats["read_failures"] = 0
                        elapsed_ms = (time.monotonic() - started) * 1000.0
                        print(f"[INFO] Successfully switched to camera {target_index} ({self.backend_name}) in {elapsed_ms:.0f} ms")
                        return True

                    # Target unavailable: bring the previous camera back so the
                    # stream keeps working instead of dying on a bad index.
                    print(f"[WARN] Camera {target_index} unavailable; reopening camera {old_index}...")
                    if self._open_with_retry(old_index):
                        self.index = old_index
                        self._preferred_index = old_index
                        print(f"[INFO] Restored camera {old_index} ({self.backend_name})")
                    else:
                        print(f"[ERROR] Failed to switch to camera {target_index} and could not restore camera {old_index}!")
                    return False
            finally:
                self._switching = False

    def release(self):
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        with self._cap_lock:
            cap = self.cap
            self.cap = None
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def get_model_path(candidates):
    custom = os.environ.get("POULTRYSENSE_MODEL", "").strip()
    if custom:
        if os.path.exists(custom):
            return custom
        cand_custom = os.path.join(MODELS_DIR, custom)
        if os.path.exists(cand_custom):
            return cand_custom
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


_GPU_NAMES_CACHE = None


def get_gpu_names():
    """Return display-adapter names on Windows (best effort, cached, never fatal)."""
    global _GPU_NAMES_CACHE
    if _GPU_NAMES_CACHE is not None:
        return _GPU_NAMES_CACHE

    names = []
    if os.name == "nt":
        try:
            import subprocess
            result = subprocess.run(
                [
                    "powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        except Exception:
            names = []

    _GPU_NAMES_CACHE = names
    return names


def has_directml():
    """True when the installed ONNX Runtime build exposes the DirectML provider."""
    try:
        import onnxruntime as ort
        return "DmlExecutionProvider" in ort.get_available_providers()
    except Exception:
        return False


def get_inference_backend():
    """Pick the best detector backend automatically.

    Order: NVIDIA CUDA -> AMD DirectML -> Intel OpenVINO GPU -> DirectML -> CPU.
    Set POULTRYSENSE_BACKEND to force one of: cuda, directml, openvino, cpu.

    Returns:
        (backend, device, model_format)
    """
    forced = os.environ.get("POULTRYSENSE_BACKEND", "").strip().lower()
    if forced in {"cuda", "nvidia"}:
        return "cuda", 0, "pt"
    if forced in {"directml", "dml", "onnx", "amd"}:
        return "directml", "cpu", "onnx"
    if forced in {"openvino", "intel"}:
        return "openvino", "xpu", "openvino"
    if forced in {"cpu"}:
        return "cpu", "cpu", "openvino"

    # 1. NVIDIA CUDA (PyTorch)
    try:
        import torch
        if torch.cuda.is_available():
            gpu_name = torch.cuda.get_device_name(0)
            print(f"[AI ENGINE] NVIDIA GPU detected! CUDA acceleration active ({gpu_name}).")
            return "cuda", 0, "pt"
    except Exception:
        pass

    # 2. AMD Radeon via DirectML (Windows, ONNX Runtime DirectML build)
    dml = has_directml()
    if dml:
        names = get_gpu_names()
        amd = any(("amd" in n.lower() or "radeon" in n.lower()) for n in names)
        if amd:
            print(f"[AI ENGINE] AMD GPU detected ({', '.join(names)})! DirectML active.")
            return "directml", "cpu", "onnx"

    # 3. Intel GPU via OpenVINO (Intel UHD / Iris / Arc)
    try:
        import openvino as ov
        core = ov.Core()
        if "GPU" in core.available_devices:
            print("[AI ENGINE] Intel GPU detected! OpenVINO GPU active.")
            return "openvino", "xpu", "openvino"
    except Exception:
        pass

    # 4. Any other DirectX 12 GPU
    if dml:
        print("[AI ENGINE] DirectML GPU active.")
        return "directml", "cpu", "onnx"

    print("[AI ENGINE] OpenVINO AVX2 Engine active (CPU fallback).")
    return "cpu", "cpu", "openvino"


def get_execution_device():
    """Backward-compatible wrapper: returns only the device for the chosen backend."""
    return get_inference_backend()[1]


_DML_EXEC_LOCK = threading.RLock()


def enable_directml_providers():
    """Teach Ultralytics' ONNX backend to run on the DirectML execution provider.

    Ultralytics only selects CUDA/CoreML/CPU, so without this the RX 580 would
    silently run the ONNX detector on the CPU. Safe no-op when DirectML is absent.
    """
    try:
        import onnxruntime as ort
        from ultralytics.nn.autobackend import ONNXBackend
    except Exception as e:
        print(f"[AI ENGINE] DirectML unavailable ({e}); ONNX will run on CPU.")
        return False

    if "DmlExecutionProvider" not in ort.get_available_providers():
        print("[AI ENGINE] DirectML provider not installed; ONNX will run on CPU.")
        return False
    if getattr(ONNXBackend, "_poultrysense_dml", False):
        return True

    original_load_model = ONNXBackend.load_model
    original_forward = ONNXBackend.forward

    def load_model_with_dml(self, weight):
        original_load_model(self, weight)
        self._uses_directml = False
        cpu_session = getattr(self, "session", None)
        try:
            opt_mode = os.environ.get("POULTRYSENSE_DML_OPT", "all").strip().lower()
            opt_map = {
                "all": ort.GraphOptimizationLevel.ORT_ENABLE_ALL,
                "extended": ort.GraphOptimizationLevel.ORT_ENABLE_EXTENDED,
                "basic": ort.GraphOptimizationLevel.ORT_ENABLE_BASIC,
                "disable": ort.GraphOptimizationLevel.ORT_DISABLE_ALL,
            }
            sess_opts = ort.SessionOptions()
            sess_opts.graph_optimization_level = opt_map.get(
                opt_mode, ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            )
            sess_opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            sess_opts.intra_op_num_threads = 2
            sess_opts.inter_op_num_threads = 1
            # Required by ONNX Runtime DirectML execution provider
            sess_opts.enable_mem_pattern = False
            sess_opts.enable_cpu_mem_arena = True
            with _DML_EXEC_LOCK:
                self.session = None
                self.session = ort.InferenceSession(
                    str(weight),
                    sess_options=sess_opts,
                    providers=["DmlExecutionProvider", "CPUExecutionProvider"],
                )
            self.output_names = [x.name for x in self.session.get_outputs()]
            self._uses_directml = "DmlExecutionProvider" in self.session.get_providers()
            print(f"[AI ENGINE] DirectML provider active for ONNX inference ({os.path.basename(str(weight))}, opt={opt_mode}).")
        except Exception as e:
            if getattr(self, "session", None) is None and cpu_session is not None:
                self.session = cpu_session
            self._uses_directml = False
            print(f"[AI ENGINE] DirectML session failed ({e}); using CPU.")

    def forward_with_dml_lock(self, *args, **kwargs):
        if getattr(self, "_uses_directml", False):
            with _DML_EXEC_LOCK:
                return original_forward(self, *args, **kwargs)
        return original_forward(self, *args, **kwargs)

    ONNXBackend.load_model = load_model_with_dml
    ONNXBackend.forward = forward_with_dml_lock
    ONNXBackend._poultrysense_dml = True
    return True


def resolve_accelerated_model(pt_path, imgsz=640, precision="fp32"):
    """Exports and resolves the fastest hardware-accelerated model.

    1. ONNX for DirectML on AMD GPUs (RX 580) / DirectX 12.
    2. OpenVINO export directory (*_openvino_model) for high-speed AVX2 execution.
    3. Fallback: PyTorch model (*.pt)."""
    backend, _, model_format = get_inference_backend()
    if model_format == "onnx":
        return resolve_onnx(pt_path, imgsz=imgsz)
    return resolve_openvino(pt_path, imgsz=imgsz, precision=precision)


def _imgsz_marker_path(export_path):
    """Sidecar file recording the input size and precision an export was built for."""
    return export_path.rstrip("\\/") + ".poultysense_imgsz"


def _read_export_marker(export_path):
    """Return ``(imgsz, precision)`` from the sidecar, or ``(None, None)``.

    Legacy markers contain only the size (``"640"``); those were always FP32.
    """
    try:
        with open(_imgsz_marker_path(export_path), "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except Exception:
        return None, None
    size_s, _, prec = raw.partition(":")
    try:
        size = int(size_s)
    except ValueError:
        return None, None
    return size, (prec.strip().lower() or "fp32")


def _export_imgsz_matches(export_path, imgsz):
    """True only when the export was built for exactly this input size.

    Without this check a cached 224 export is silently reused for a 320
    request, which is how a model resize can appear to work and change nothing.
    """
    size, _ = _read_export_marker(export_path)
    return size == int(imgsz)


def _export_matches(export_path, imgsz, precision="fp32"):
    """True only when the export matches BOTH input size and precision.

    Size alone is not enough: an FP32 export silently reused for an INT8
    request (or the reverse) would make a benchmark measure the wrong model.
    """
    size, prec = _read_export_marker(export_path)
    return size == int(imgsz) and prec == precision.lower()


def _mark_export(export_path, imgsz, precision="fp32"):
    try:
        with open(_imgsz_marker_path(export_path), "w", encoding="utf-8") as fh:
            fh.write(f"{int(imgsz)}:{precision.lower()}")
    except Exception as exc:
        print(f"[OpenVINO] Notice writing export marker: {exc}")


def _mark_export_imgsz(export_path, imgsz):
    """Backwards-compatible wrapper that marks an FP32 export."""
    _mark_export(export_path, imgsz, "fp32")


def _write_calib_yaml(image_dir):
    """Wrap a folder of images in a minimal YOLO data.yaml for calibration.

    Unlabelled images are fine: INT8 calibration only needs input activations,
    and Ultralytics tolerates missing label files in a non-augmented split.
    """
    import tempfile
    abs_dir = os.path.abspath(image_dir).replace("\\", "/")
    fd, path = tempfile.mkstemp(prefix="poultysense_calib_", suffix=".yaml")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f'path: "{abs_dir}"\ntrain: .\nval: .\nnc: 1\nnames: [\'chicken\']\n')
    return path


def _resolve_calibration_data(calib_data=None, calib_dir=None, bundled=None):
    """Return a YOLO dataset YAML usable for INT8 calibration, or None.

    Resolution order:
      1. ``POULTRYSENSE_CALIB_DATA`` — an explicit YOLO data.yaml (recommended).
      2. ``POULTRYSENSE_CALIB_DIR``  — a folder of representative images.
      3. The bundled chicken dataset, which ships with real labels.
    """
    if calib_data is None:
        calib_data = CALIB_DATA
    if calib_dir is None:
        calib_dir = CALIB_DIR
    if bundled is None:
        bundled = os.path.join(SCRIPT_DIR, "datasets", "chicken_det", "data.yaml")

    if calib_data:
        return calib_data if os.path.isfile(calib_data) else None
    if calib_dir and os.path.isdir(calib_dir):
        return _write_calib_yaml(calib_dir)
    if bundled and os.path.isfile(bundled):
        return bundled
    return None


def _supports_quantize_kwarg():
    """True when the installed Ultralytics uses ``quantize=`` instead of ``int8=``."""
    try:
        from ultralytics.cfg import DEFAULT_CFG_DICT
        return "quantize" in DEFAULT_CFG_DICT
    except Exception:
        return False


def _nncf_available():
    """True when NNCF is installed; Ultralytics needs it for OpenVINO INT8.

    Without NNCF the export raises, and a raised export used to leave the app
    with no OpenVINO model at all. Check first so INT8 can degrade to FP32
    instead of failing.
    """
    try:
        import importlib.util
        return importlib.util.find_spec("nncf") is not None
    except Exception:
        return False


def _openvino_export_kwargs(imgsz, precision, calib_data, nncf_ok=None):
    """Build ``YOLO.export()`` kwargs for the requested precision.

    Returns ``(kwargs, effective_precision)``. INT8 degrades to FP32 when no
    calibration dataset is available or NNCF (the quantizer Ultralytics uses)
    is missing, rather than shipping an uncalibrated model or crashing.
    """
    if nncf_ok is None:
        nncf_ok = _nncf_available()
    kwargs = {"format": "openvino", "imgsz": imgsz}
    if precision != "int8" or not calib_data or not nncf_ok:
        return kwargs, "fp32"
    kwargs["data"] = calib_data
    if _supports_quantize_kwarg():
        kwargs["quantize"] = 8
    else:
        kwargs["int8"] = True
    return kwargs, "int8"


def _park_export(export_path):
    """Move a stale export aside instead of deleting it, then return nothing.

    Old IRs are kept (renamed) so they can be restored, per project policy.
    Returns the parked path (or None) so a failed rebuild can restore it.
    """
    import shutil
    n = 1
    while os.path.exists(f"{export_path}_backup{n}"):
        n += 1
    target = f"{export_path}_backup{n}"
    try:
        shutil.move(export_path, target)
        print(f"[OpenVINO] Parked stale export as {os.path.basename(target)} (kept, not deleted)")
        return target
    except Exception as exc:
        print(f"[OpenVINO] Notice parking stale export: {exc}")
        return None


def _restore_export(parked_path, export_path):
    """Put a parked export back after a failed rebuild.

    Without this, one bad export (e.g. INT8 without NNCF) leaves the app with
    no accelerated model and it silently drops to PyTorch.
    """
    import shutil
    if not parked_path or not os.path.isdir(parked_path):
        return False
    if os.path.exists(export_path):
        # A half-written export can be left behind by the failed attempt.
        failed = f"{export_path}_failed"
        try:
            shutil.move(export_path, failed)
            print(f"[OpenVINO] Kept failed partial export as {os.path.basename(failed)}")
        except Exception as exc:
            print(f"[OpenVINO] Notice removing partial export: {exc}")
            return False
    try:
        shutil.move(parked_path, export_path)
        print(f"[OpenVINO] Restored previous export: {export_path}")
        return True
    except Exception as exc:
        print(f"[OpenVINO] Notice restoring previous export: {exc}")
        return False


def resolve_openvino(pt_path, imgsz=640, precision="fp32"):
    """Resolves OpenVINO export format if supported, else returns PyTorch .pt path.

    The export cache is keyed by input size AND precision, so asking for INT8
    never silently returns a cached FP32 graph (or vice versa).
    """
    if not pt_path or not pt_path.endswith(".pt"):
        return pt_path

    if os.environ.get("DISABLE_OPENVINO", "").lower() in ["1", "true", "yes", "amd"]:
        print(f"[AI ENGINE] Native PyTorch mode requested for {os.path.basename(pt_path)}")
        return pt_path

    try:
        import openvino  # noqa: F401
    except ImportError:
        return pt_path

    import shutil
    calib_path = _resolve_calibration_data() if precision == "int8" else None
    # Decide the precision BEFORE touching the cache. A missing NNCF or
    # calibration set must degrade to FP32 quietly, not park a working export.
    export_kwargs, effective_precision = _openvino_export_kwargs(
        imgsz, precision, calib_path
    )
    if precision == "int8" and effective_precision != "int8":
        if not _nncf_available():
            print(
                "[OpenVINO] INT8 requested but 'nncf' is not installed; using FP32 "
                'instead. Install it with: venv\\Scripts\\pip install "nncf>=2.14.0,<3.0.0"'
            )
        else:
            print(
                "[OpenVINO] INT8 requested but no calibration dataset was found; "
                "using FP32 instead. Set POULTRYSENSE_CALIB_DATA or "
                "POULTRYSENSE_CALIB_DIR."
            )
    parked = None
    try:
        from ultralytics import YOLO
        abs_pt = os.path.abspath(pt_path)
        stem = os.path.splitext(os.path.basename(abs_pt))[0] + "_openvino_model"
        beside = os.path.join(os.path.dirname(abs_pt), stem)
        if os.path.isdir(beside):
            if _export_matches(beside, imgsz, effective_precision):
                print(
                    f"[OpenVINO] Using cached model export: {beside} "
                    f"(imgsz={imgsz}, precision={effective_precision})"
                )
                return beside
            print(
                f"[OpenVINO] Cached export {os.path.basename(beside)} was NOT built for "
                f"imgsz={imgsz} precision={effective_precision}; rebuilding."
            )
            parked = _park_export(beside)

        print(
            f"[OpenVINO] Exporting {os.path.basename(abs_pt)} "
            f"(imgsz={imgsz}, precision={effective_precision})..."
        )
        produced = YOLO(abs_pt).export(**export_kwargs)
        # Ultralytics names quantized exports <stem>_int8_openvino_model, so the
        # canonical path is not the only place the result can land. Trust the
        # returned path, then normalise whatever we find to `beside`.
        int8_stem = stem.replace("_openvino_model", "_int8_openvino_model")
        produced_dir = str(produced).rstrip("\\/") if produced else ""
        candidates = [
            beside,
            produced_dir,
            os.path.join(os.path.dirname(abs_pt), int8_stem),
            os.path.join(os.getcwd(), stem),
            os.path.join(os.getcwd(), int8_stem),
        ]
        for candidate in candidates:
            if candidate and os.path.isdir(candidate):
                if os.path.normpath(candidate) != os.path.normpath(beside):
                    if os.path.isdir(beside):
                        shutil.rmtree(beside)
                    shutil.move(candidate, beside)
                _mark_export(beside, imgsz, effective_precision)
                print(f"[OpenVINO] Export ready: {beside}")
                return beside
        raise RuntimeError(
            "export finished but produced no OpenVINO directory for "
            f"{os.path.basename(abs_pt)}"
        )
    except Exception as e:
        print(f"[AI ENGINE] OpenVINO notice ({e}); using native PyTorch .pt engine.")
        # Never leave the app worse off than before the attempt.
        if parked:
            _restore_export(parked, beside)
    finally:
        # A calibration YAML generated for a folder of images is throwaway.
        if calib_path and os.path.basename(calib_path).startswith("poultysense_calib_"):
            try:
                os.remove(calib_path)
            except OSError:
                pass
    return pt_path


def resolve_onnx(pt_path, imgsz=640):
    """Resolve an ONNX detector beside the .pt weights, exporting once if missing.

    DirectML needs an ONNX graph; PyTorch has no AMD GPU path on Windows.
    The export is keyed by input size for the same reason as OpenVINO.
    """
    if not pt_path or not pt_path.endswith(".pt"):
        return pt_path

    onnx_path = os.path.splitext(pt_path)[0] + ".onnx"
    if os.path.exists(onnx_path):
        if _export_imgsz_matches(onnx_path, imgsz):
            return onnx_path
        print(f"[ONNX] Cached graph was NOT built for imgsz={imgsz}; rebuilding.")
        _park_export(onnx_path)

    try:
        from ultralytics import YOLO
        print(f"[ONNX] Exporting {os.path.basename(pt_path)} (imgsz={imgsz})...")
        exported = YOLO(pt_path).export(
            format="onnx", imgsz=imgsz, dynamic=False, simplify=True, opset=12
        )
        exported = str(exported)
        if os.path.exists(exported):
            _mark_export_imgsz(exported, imgsz)
            print(f"[ONNX] Export ready: {exported}")
            return exported
    except Exception as e:
        print(f"[AI ENGINE] ONNX export notice ({e}); using native PyTorch .pt engine.")
    return pt_path


class OpenVINOReIDEncoder:
    """Appearance encoder on the Intel iGPU via OpenVINO.

    Drop-in replacement for ultralytics' ReID: same (img, dets_xywh) signature
    and the same RGB /255 / 224 bilinear preprocessing, so switching device
    cannot change association behaviour. Used when POULTRYSENSE_REID_DEVICE=gpu.
    """

    def __init__(self, model_path, imgsz=224, device="GPU", batch_size=16):
        import openvino as ov
        import torch
        from ultralytics.utils.ops import xywh2xyxy

        self.imgsz = int(imgsz)
        self.batch_size = int(batch_size)
        self._xywh2xyxy = xywh2xyxy
        self.device = device

        core = ov.Core()
        model = core.read_model(str(model_path))
        try:
            model.reshape([-1, 3, self.imgsz, self.imgsz])
        except Exception:
            pass
        self.compiled = core.compile_model(model, device)
        self.output = self.compiled.output(0)
        print(f"[ReID] OpenVINO encoder ready on {device} (imgsz={self.imgsz})")

    def __call__(self, img, dets):
        import torch
        import numpy as np
        import cv2

        dets = np.asarray(dets)
        if dets.size == 0:
            return []
        boxes = dets[:, :4]
        xyxy = self._xywh2xyxy(torch.from_numpy(boxes.astype(np.float32))).cpu()
        h, w = img.shape[:2]

        crops = []
        keep = []
        for b in xyxy:
            x1, y1, x2, y2 = [float(v) for v in b.tolist()]
            x1 = max(0, min(w - 1, int(round(x1))))
            y1 = max(0, min(h - 1, int(round(y1))))
            x2 = max(x1 + 1, min(w, int(round(x2))))
            y2 = max(y1 + 1, min(h, int(round(y2))))
            if x2 <= x1 or y2 <= y1:
                keep.append(False)
                crops.append(None)
                continue
            crop = img[y1:y2, x1:x2]
            if crop.size == 0:
                keep.append(False)
                crops.append(None)
                continue
            keep.append(True)
            crops.append(cv2.resize(crop, (self.imgsz, self.imgsz),
                                    interpolation=cv2.INTER_LINEAR))

        valid = [c for c, k in zip(crops, keep) if k]
        if not valid:
            return [None] * len(boxes)

        batch = np.zeros((len(valid), 3, self.imgsz, self.imgsz), dtype=np.float32)
        for i, c in enumerate(valid):
            rgb = cv2.cvtColor(c, cv2.COLOR_BGR2RGB)
            t = rgb.transpose(2, 0, 1).astype(np.float32) / 255.0
            batch[i] = t

        out = self.compiled(batch)[self.output]
        out = np.asarray(out)
        feats = iter(out)
        result = []
        for k in keep:
            if k:
                result.append(next(feats).astype(np.float32))
            else:
                result.append(None)
        return result


def install_reid_device(device, model_path=None):
    """Point BoT-SORT's appearance encoder at the requested device.

    Ultralytics builds the encoder with torch.device(...), which rejects
    OpenVINO device strings, so the GPU path is installed by replacing the
    build_encoder symbol that bot_sort.py already imported.
    """
    device = (device or "cpu").strip().lower()
    if device in ("cpu", "torch", ""):
        print("[ReID] Appearance encoder: CPU (PyTorch)")
        return "cpu"

    ov_device = "GPU.0" if device in ("gpu", "openvino") else device.upper()
    try:
        import openvino  # noqa: F401
        from ultralytics.trackers import bot_sort
    except Exception as exc:
        print(f"[ReID] OpenVINO unavailable ({exc}); using CPU encoder.")
        return "cpu"

    resolved = model_path
    if resolved is None:
        resolved = os.path.join(SCRIPT_DIR, "yolo26n-reid.onnx")
    if not os.path.exists(resolved):
        # fall back to whatever ultralytics ships
        try:
            from ultralytics.utils.downloads import attempt_download_asset
            resolved = attempt_download_asset("yolo26n-reid.onnx")
        except Exception:
            pass

    original = getattr(bot_sort, "build_encoder", None)

    def _factory(with_reid, model, _device=None):
        if not with_reid:
            return None
        path = resolved if (model is None or str(model).endswith(".onnx") is False) else model
        if not os.path.exists(str(path)):
            path = resolved
        try:
            enc = OpenVINOReIDEncoder(path, imgsz=224, device=ov_device)
            return enc
        except Exception as exc:
            print(f"[ReID] GPU encoder failed ({exc}); falling back to CPU.")
            if original is not None:
                return original(with_reid, model, "cpu")
            return None

    bot_sort.build_encoder = _factory
    print(f"[ReID] Appearance encoder routed to OpenVINO {ov_device}")
    return f"openvino:{ov_device}"


def _crop_is_frozen(frame, box, raw_id):
    # Disabled: cv2.resize/cvtColor in this gate was a crash source under
    # DirectML/OpenCV threading. Treat every crop as non-frozen.
    return False
    try:
        h, w = frame.shape[:2]
        x1, y1 = max(0, int(box[0])), max(0, int(box[1]))
        x2, y2 = min(w, int(box[2])), min(h, int(box[3]))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return False
        small = cv2.resize(frame[y1:y2, x1:x2], (16, 16), interpolation=cv2.INTER_AREA)
        sig = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
        prev = track_crop_sig.get(raw_id)
        track_crop_sig[raw_id] = sig
        if prev is None or prev.shape != sig.shape:
            return False
        return bool(np.mean(np.abs(sig - prev)) < CHURN_EPS)
    except Exception:
        return False


# --- Human / Face Veto (runs on its own thread) ---
# Shared between the veto worker and the detection loop. Kept tiny and
# copy-on-write: the worker replaces the lists, the loop reads them.
veto_state_lock = threading.Lock()
veto_state = {"person_boxes": [], "face_boxes": [], "updated_at": 0.0}
PERSON_CONTAINMENT_THRESH = float(os.environ.get("POULTRYSENSE_PERSON_CONTAINMENT", "0.60"))
FACE_CONTAINMENT_THRESH = float(os.environ.get("POULTRYSENSE_FACE_CONTAINMENT", "0.35"))


def box_is_human(box, person_boxes, face_boxes,
                 person_thresh=None, face_thresh=None):
    """True when a "chicken" box is really a person or a face.

    The old rule skipped the check entirely whenever the chicken box was larger
    than 10% of the person box, so a big false box on a person's torso was never
    vetoed. This compares containment in BOTH directions instead, so a box
    covering a person (inter/person_area) is rejected just like a small box
    sitting inside one (inter/chicken_area).
    """
    if person_thresh is None:
        person_thresh = PERSON_CONTAINMENT_THRESH
    if face_thresh is None:
        face_thresh = FACE_CONTAINMENT_THRESH

    bx1, by1, bx2, by2 = [float(v) for v in box[:4]]
    chicken_area = max(1.0, (bx2 - bx1) * (by2 - by1))
    bcx = (bx1 + bx2) / 2.0
    bcy = (by1 + by2) / 2.0

    for pbox in person_boxes or ():
        px1, py1, px2, py2 = [float(v) for v in pbox[:4]]
        person_area = max(1.0, (px2 - px1) * (py2 - py1))
        ix1, iy1 = max(bx1, px1), max(by1, py1)
        ix2, iy2 = min(bx2, px2), min(by2, py2)
        if ix2 <= ix1 or iy2 <= iy1:
            continue
        inter = (ix2 - ix1) * (iy2 - iy1)
        if (inter / chicken_area) >= person_thresh:
            return True
        if (inter / person_area) >= person_thresh:
            return True

    for fbox in face_boxes or ():
        fx1, fy1, fx2, fy2 = [float(v) for v in fbox[:4]]
        ix1, iy1 = max(bx1, fx1), max(by1, fy1)
        ix2, iy2 = min(bx2, fx2), min(by2, fy2)
        if ix2 > ix1 and iy2 > iy1:
            inter = (ix2 - ix1) * (iy2 - iy1)
            if (inter / chicken_area) >= face_thresh:
                return True
        # A face is small, so "centre inside" is a safe signal here.
        if fx1 <= bcx <= fx2 and fy1 <= bcy <= fy2:
            return True

    return False


def veto_worker(frame_source, stop_event, person_model=None, face_detector=None, person_device=None):
    """Detect people and faces off the detection thread.

    Runs at VETO_HZ against a downscaled copy so a CPU person/face model never
    delays a bounding box. Results are published to ``veto_state``.
    """
    interval = 1.0 / max(0.5, VETO_HZ)
    last_generation = 0
    print(
        f"[INFO] Human/Face veto worker started at {VETO_HZ:.1f} Hz "
        f"(person={'on' if person_model else 'off'}, face={'on' if face_detector else 'off'})"
    )

    while not stop_event.is_set():
        frame, generation = frame_source.wait_for_newer(last_generation, timeout=0.5)
        if frame is None:
            continue
        last_generation = generation

        h, w = frame.shape[:2]
        scale = min(1.0, 480.0 / max(1.0, float(w)))
        if scale < 1.0:
            small = cv2.resize(frame, (int(w * scale), int(h * scale)),
                               interpolation=cv2.INTER_AREA)
        else:
            small = frame

        person_boxes = []
        face_boxes = []

        if person_model is not None:
            try:
                predict_kwargs = {
                    "source": small,
                    "classes": [0],
                    "conf": 0.30,
                    "imgsz": 384,
                    "verbose": False,
                }
                if person_device is not None:
                    predict_kwargs["device"] = person_device
                p_res = person_model.predict(**predict_kwargs)[0]
                if p_res.boxes is not None and len(p_res.boxes) > 0:
                    raw = p_res.boxes.xyxy.cpu().numpy()
                    person_boxes = (raw / max(scale, 1e-6)).tolist()
            except Exception:
                pass

        if face_detector is not None:
            try:
                f_res = face_detector.process(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))
                if f_res.detections:
                    for det in f_res.detections:
                        rb = det.location_data.relative_bounding_box
                        face_boxes.append([
                            max(0.0, rb.xmin) * w,
                            max(0.0, rb.ymin) * h,
                            min(1.0, rb.xmin + rb.width) * w,
                            min(1.0, rb.ymin + rb.height) * h,
                        ])
            except Exception:
                pass

        with veto_state_lock:
            veto_state["person_boxes"] = person_boxes
            veto_state["face_boxes"] = face_boxes
            veto_state["updated_at"] = time.time()

        time.sleep(interval)


# --- Persistent Chicken ID Allocator with Motion-Predictive Spatial Re-Identification ---
def update_track_velocity(disp_id, cx, cy, curr_time):
    """Updates exponential moving average velocity vector (vx, vy) in px/sec for running chicken prediction."""
    if disp_id in display_id_last_positions:
        prev_cx, prev_cy, prev_t = display_id_last_positions[disp_id]
        dt_pos = max(0.01, min(1.0, curr_time - prev_t))
        inst_vx = (cx - prev_cx) / dt_pos
        inst_vy = (cy - prev_cy) / dt_pos

        old_vx, old_vy = track_velocities[disp_id]
        vx = 0.6 * old_vx + 0.4 * inst_vx
        vy = 0.6 * old_vy + 0.4 * inst_vy
        track_velocities[disp_id] = (vx, vy)

    display_id_last_positions[disp_id] = (cx, cy, curr_time)


def remember_immobility(disp_id, curr_time=None):
    """Save a slot's stationary clock before its track is discarded.

    Only stores a non-zero record; a later purge of the same slot must not
    erase it, so a zero reading is a no-op rather than a delete.
    """
    curr_time = time.time() if curr_time is None else float(curr_time)
    if IMMOBILITY_CARRYOVER_SLOTS and int(disp_id) not in IMMOBILITY_CARRYOVER_SLOTS:
        return
    stat = float(track_stationary_duration.get(disp_id, 0.0) or 0.0)
    if stat <= 0.0:
        return
    _immobility_carryover[disp_id] = {
        "stationary": stat,
        "first_seen": float(track_first_seen.get(disp_id, curr_time)),
        "saved_at": curr_time,
    }


def restore_immobility(disp_id, curr_time=None):
    """Resume a remembered stationary clock after the chicken is re-acquired.

    Returns True when a record was restored, so callers skip their
    "brand new chicken" initialisation (first_seen = now, stationary = 0).
    """
    curr_time = time.time() if curr_time is None else float(curr_time)
    if IMMOBILITY_CARRYOVER_SLOTS and int(disp_id) not in IMMOBILITY_CARRYOVER_SLOTS:
        return False
    saved = _immobility_carryover.get(disp_id)
    if not saved:
        return False
    _immobility_carryover.pop(disp_id, None)
    if curr_time - float(saved.get("saved_at", 0.0)) > IMMOBILITY_CARRYOVER_SEC:
        return False
    track_stationary_duration[disp_id] = float(saved.get("stationary", 0.0))
    track_first_seen.setdefault(disp_id, float(saved.get("first_seen", curr_time)))
    return True


def purge_display_id_data(disp_id):
    """Completely scrubs all historical tracking, behavioral stats, Gemini verdicts,
    and cooldowns for a specific display ID so a new bird never inherits stale data."""
    track_first_seen.pop(disp_id, None)
    track_stationary_duration.pop(disp_id, None)
    track_locomotion_duration.pop(disp_id, None)
    track_histories.pop(disp_id, None)
    track_motion_windows.pop(disp_id, None)
    track_last_hist_time.pop(disp_id, None)
    track_classifications.pop(disp_id, None)
    behavior_history_sample_times.pop(disp_id, None)
    behavior_stats_cache.pop(disp_id, None)
    behavior_baseline_cache.pop(disp_id, None)
    track_velocities.pop(disp_id, None)
    display_id_last_positions.pop(disp_id, None)
    display_coasting_boxes.pop(disp_id, None)
    track_appearance_profiles.pop(disp_id, None)
    track_behavior_smoothers.pop(disp_id, None)
    # Slots #1..#9 each belong to exactly one back-paint colour, so the colour
    # lock is a property of the slot, not of the current tracker. Keep it so a
    # chicken that turns away and is re-acquired keeps its ID/colour. The
    # unpainted fallback (#10) is not colour-bound and is still cleared.
    if not (1 <= int(disp_id) < 10):  # #1..#9 are fixed back-paint colour slots
        display_locked_color.pop(disp_id, None)
    if monitoring_service is not None:
        try:
            # A recycled display slot must not inherit the previous bird's
            # persistent identity; the next crop has to resolve again.
            monitoring_service.forget_display(disp_id)
        except Exception:
            pass
    if disp_id in behavior_history.records:
        del behavior_history.records[disp_id]
    if disp_id in behavior_history.baselines:
        del behavior_history.baselines[disp_id]
    gemini_escalator.verdicts.pop(disp_id, None)
    gemini_escalator.chicken_summaries.pop(disp_id, None)
    gemini_escalator.active_alerts.pop(disp_id, None)
    with _global_cooldown_lock:
        _last_alert_timestamp_by_id.pop(disp_id, None)
    with _scan_lock:
        _scan_state["chickens"].pop(disp_id, None)
        _scan_state["seen_ids"].discard(disp_id)
        _scan_state["warning_ids"].discard(disp_id)
        _scan_state["alert_ids"].discard(disp_id)
    if requests is not None:
        def _async_delete_alert(did):
            try:
                requests.delete(scoped_alert_child_url("active_alerts", f"chicken_{did}"), timeout=2)
            except Exception:
                pass
        threading.Thread(target=_async_delete_alert, args=(disp_id,), daemon=True).start()


def reset_all_tracking_state():
    """Wipes all tracking state, histories, baselines, Gemini verdicts, and active alerts."""
    global _persistent_alert_owner
    track_display_ids.clear()
    track_missed_counts.clear()
    track_histories.clear()
    track_first_seen.clear()
    track_stationary_duration.clear()
    track_locomotion_duration.clear()
    _immobility_carryover.clear()
    track_classifications.clear()
    track_last_positions.clear()
    track_motion_windows.clear()
    track_last_hist_time.clear()
    behavior_history_sample_times.clear()
    behavior_stats_cache.clear()
    behavior_baseline_cache.clear()
    inactive_tracks.clear()
    track_velocities.clear()
    display_id_last_positions.clear()
    track_hit_streaks.clear()
    track_confirmed_raw_ids.clear()
    display_coasting_boxes.clear()
    track_crop_sig.clear()
    track_frozen_streaks.clear()
    track_appearance_profiles.clear()
    track_behavior_smoothers.clear()
    track_color_votes.clear()
    track_locked_color.clear()
    display_locked_color.clear()
    track_last_color_sample.clear()
    track_uncertain_display_ids.clear()
    behavior_history.records.clear()
    behavior_history.baselines.clear()
    gemini_escalator.verdicts.clear()
    gemini_escalator.chicken_summaries.clear()
    gemini_escalator.active_alerts.clear()
    reset_global_cooldown()
    if monitoring_service is not None:
        try:
            monitoring_service.reset_session()
        except Exception as exc:
            print(f"[MONITOR] Notice resetting persistent session: {exc}")
    with _scan_lock:
        _scan_state["seen_ids"].clear()
        _scan_state["warning_ids"].clear()
        _scan_state["alert_ids"].clear()
        _scan_state["chickens"].clear()
    if requests is not None:
        def _async_clear_alerts():
            try:
                requests.delete(scoped_alert_url("active_alerts"), timeout=2)
                requests.delete(scoped_alert_url("persistent_alerts"), timeout=2)
                requests.delete(
                    scoped_alert_child_url("diagnostic_verdicts", "latest"),
                    timeout=2,
                )
            except Exception:
                pass
        threading.Thread(target=_async_clear_alerts, daemon=True).start()
    with _persistent_alert_sync_lock:
        _persistent_alert_synced_ids.clear()
        _persistent_alert_payload_cache.clear()
        _persistent_alert_owner = ""


# --- Visual Biometric Appearance Profiler (Plumage Color, Wings, Size & Feather Pattern) ---
def extract_chicken_appearance(crop, box):
    """Extracts lightweight visual biometric fingerprint: plumage luminance, color saturation,
    characteristic size/area, aspect ratio, and 16x16 normalized feather texture gradient."""
    x1, y1, x2, y2 = box[:4]
    w = max(1.0, float(x2 - x1))
    h = max(1.0, float(y2 - y1))
    aspect = w / h
    area = w * h

    if crop is None or crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 8:
        return {
            "lum": 160.0,
            "sat": 50.0,
            "aspect": aspect,
            "area": area,
            "tex": np.zeros((16, 16), dtype=np.float32)
        }

    try:
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)
        lum = float(lab[:, :, 0].mean())
        sat = float(hsv[:, :, 1].mean())

        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (16, 16), interpolation=cv2.INTER_AREA).astype(np.float32)
        s_std = small.std()
        tex = (small - small.mean()) / (s_std if s_std > 1e-4 else 1.0)
    except Exception:
        lum = 160.0
        sat = 50.0
        tex = np.zeros((16, 16), dtype=np.float32)

    return {
        "lum": lum,
        "sat": sat,
        "aspect": aspect,
        "area": area,
        "tex": tex
    }


def compute_appearance_distance(app1, app2):
    """Computes normalized dissimilarity between two chicken visual profiles."""
    d_lum = min(2.0, abs(app1["lum"] - app2["lum"]) / 35.0)
    d_sat = min(2.0, abs(app1["sat"] - app2["sat"]) / 25.0)
    d_aspect = min(2.0, abs(app1["aspect"] - app2["aspect"]) / 0.35)

    area1 = max(1.0, app1.get("area", 1.0))
    area2 = max(1.0, app2.get("area", 1.0))
    area_ratio = max(area1, area2) / min(area1, area2)
    d_area = min(2.0, (area_ratio - 1.0) / 0.60)

    t1 = app1.get("tex")
    t2 = app2.get("tex")
    if t1 is not None and t2 is not None and t1.shape == t2.shape:
        d_tex = min(2.0, float(np.mean(np.abs(t1 - t2))))
    else:
        d_tex = 0.5

    return float(0.28 * d_lum + 0.24 * d_sat + 0.24 * d_tex + 0.14 * d_aspect + 0.10 * d_area)


def update_chicken_appearance_profile(disp_id, app_info):
    """Updates exponential moving average appearance profile for a display ID."""
    if disp_id not in track_appearance_profiles:
        track_appearance_profiles[disp_id] = {
            "lum": app_info["lum"],
            "sat": app_info["sat"],
            "aspect": app_info["aspect"],
            "area": app_info["area"],
            "tex": app_info["tex"].copy()
        }
    else:
        prof = track_appearance_profiles[disp_id]
        prof["lum"] = 0.88 * prof["lum"] + 0.12 * app_info["lum"]
        prof["sat"] = 0.88 * prof["sat"] + 0.12 * app_info["sat"]
        prof["aspect"] = 0.88 * prof["aspect"] + 0.12 * app_info["aspect"]
        prof["area"] = 0.88 * prof["area"] + 0.12 * app_info["area"]
        prof["tex"] = 0.88 * prof["tex"] + 0.12 * app_info["tex"]


# --- Temporal Behavior Filter with Biological Locomotion & Posture Hysteresis ---
class TemporalBehaviorFilter:
    """Maintains a rolling window of behavioral classifications with biological hysteresis,
    eliminating rapid HUD flickering, distinguishing standing/looking-around from pecking
    (requires head dip pattern to ground), verifying true leg-driven walking vs standing,
    and identifying calm lying / resting (never emitting 'recumbent')."""
    def __init__(self, window_sec=2.0):
        self.window_sec = window_sec
        self.history = deque()  # (timestamp, instant_beh)
        self.current_state = "stand"
        self.last_state_change = 0.0
        self.head_y_history = deque()  # (timestamp, top_y, box_h)
        self.centroid_history = deque()  # (timestamp, cx, cy)
        self.max_box_h = 0.0

    def update(self, raw_beh, speed, aspect_ratio, stationary_sec, curr_time, motion=0.0,
               top_y=None, cy=None, cx=None, box_h=None):
        if self.last_state_change == 0.0:
            self.last_state_change = curr_time

        raw_norm = str(raw_beh or "stand").strip().lower()
        raw_is_rest = raw_norm in ("rest", "resting", "sleep", "sleeping", "sit", "sitting", "recumbent")

        if box_h is not None and box_h > 15:
            bh = float(box_h)
            if bh > self.max_box_h:
                self.max_box_h = bh
            else:
                self.max_box_h = max(bh, self.max_box_h * 0.998)
        height_crouched = bool(
            box_h is not None and self.max_box_h > 30.0 and float(box_h) <= (0.82 * self.max_box_h)
        )

        # 1. Track spatial displacement for true leg-driven walking
        if cx is not None and cy is not None:
            self.centroid_history.append((curr_time, float(cx), float(cy)))
            while self.centroid_history and curr_time - self.centroid_history[0][0] > 1.5:
                self.centroid_history.popleft()

        displacement = 0.0
        if len(self.centroid_history) >= 2:
            dt_disp = self.centroid_history[-1][0] - self.centroid_history[0][0]
            if dt_disp >= 0.35:
                dx = cx - self.centroid_history[0][1]
                dy = cy - self.centroid_history[0][2]
                displacement = float(np.hypot(dx, dy))

        # 2. Track head vertical movement to detect ground-directed peck dip pattern (1-2 dips)
        peck_dip_detected = False
        if top_y is not None and box_h is not None and box_h > 15:
            self.head_y_history.append((curr_time, float(top_y), float(box_h)))
            while self.head_y_history and curr_time - self.head_y_history[0][0] > 2.0:
                self.head_y_history.popleft()

            if len(self.head_y_history) >= 4:
                y_vals = [y for _, y, _ in self.head_y_history]
                baseline_y = min(y_vals)
                max_dip_y = max(y_vals)
                dip_amplitude = max_dip_y - baseline_y
                if dip_amplitude >= (0.08 * box_h):
                    peck_dip_detected = True

        # 3. Biological override rules:
        # A. True Walking: Legs moving across space. Requires centroid displacement
        is_true_walking = (displacement >= 10.0 and speed >= 6.0) or speed >= 16.0 or (raw_norm == "walk" and displacement >= 8.0 and speed >= 5.0)
        # B. Planted Legs: Centroid barely displacing (tolerates minor detector box jitter)
        is_planted_standing = (displacement < 6.5 and speed < 5.5 and motion < 2.2)

        if is_true_walking and not is_planted_standing:
            instant_beh = "walk"
        # C. Lying down / Resting:
        #   - classifier explicitly reports rest/sleep/recumbent and bird is not walking
        #   - low/wide lying profile (aspect >= 1.30 after >= 1.0s, or >= 1.12 / crouched height after >= 2.0s)
        #   - sustained calm stationary bird in any camera angle (front/top-down aspect < 1.12 after >= 4.0s)
        elif raw_is_rest and displacement < 8.0 and speed < 7.0:
            instant_beh = "rest"
        elif aspect_ratio >= 1.30 and stationary_sec >= 1.0 and displacement < 7.5 and speed < 6.0 and motion < 1.8 and not peck_dip_detected:
            instant_beh = "rest"
        elif (aspect_ratio >= 1.12 or height_crouched) and stationary_sec >= 2.0 and displacement < 7.5 and speed < 6.0 and motion < 1.8 and not peck_dip_detected:
            instant_beh = "rest"
        elif stationary_sec >= 4.0 and displacement < 6.5 and speed < 5.5 and motion < 1.8 and not is_true_walking and not peck_dip_detected:
            instant_beh = "rest"
        # D. Feeding / Pecking: Valid when ground peck dip is detected
        elif raw_norm == "peck" and peck_dip_detected and speed < 12.0 and aspect_ratio >= 0.70:
            instant_beh = "peck"
        # E. Default upright posture: Chicken is standing alert on its feet
        else:
            instant_beh = "stand"

        self.history.append((curr_time, instant_beh))

        while self.history and curr_time - self.history[0][0] > self.window_sec:
            self.history.popleft()

        total = len(self.history)
        if total == 0:
            return self.current_state

        counts = Counter([b for _, b in self.history])

        # 4. Hysteresis State Transition Logic:
        if instant_beh == "walk" and (displacement >= 12.0 or speed >= 18.0):
            self.current_state = "walk"
            self.last_state_change = curr_time
            return self.current_state

        if self.current_state == "walk":
            if is_planted_standing or speed < 6.0 or (counts["walk"] / total < 0.40 and speed < 10.0):
                if counts["peck"] / total >= 0.50 and peck_dip_detected:
                    self.current_state = "peck"
                elif counts["rest"] / total >= 0.45:
                    self.current_state = "rest"
                else:
                    self.current_state = "stand"
                self.last_state_change = curr_time
            return self.current_state

        if counts["peck"] / total >= 0.50 and speed < 12.0 and peck_dip_detected:
            if self.current_state != "peck":
                self.current_state = "peck"
                self.last_state_change = curr_time
            return self.current_state

        if counts["rest"] / total >= 0.45 and speed < 6.0 and not is_true_walking:
            if self.current_state != "rest":
                self.current_state = "rest"
                self.last_state_change = curr_time
            return self.current_state

        if self.current_state != "stand" and (curr_time - self.last_state_change >= 0.6):
            if counts["stand"] / total >= 0.40 or (counts.get(self.current_state, 0) / total < 0.40):
                self.current_state = "stand"
                self.last_state_change = curr_time

        return self.current_state


def make_display_item(display_id, box, conf, raw_id, cx, cy, crop=None, is_coasting=False, color_match=None, identity_meta=None):
    """Build one display item with its own crop and optional identity metadata."""
    return {
        "display_id": display_id,
        "box": box,
        "conf": conf,
        "raw_id": raw_id,
        "cx": cx,
        "cy": cy,
        "crop": crop,
        "is_coasting": is_coasting,
        "color_match": color_match,
        "identity_meta": identity_meta,
    }


def _crop_from_box(frame, box, min_side=24):
    if frame is None or box is None:
        return None
    try:
        bx1 = max(0, int(box[0]))
        by1 = max(0, int(box[1]))
        bx2 = min(frame.shape[1], int(box[2]))
        by2 = min(frame.shape[0], int(box[3]))
        if (bx2 - bx1) >= min_side and (by2 - by1) >= min_side:
            return frame[by1:by2, bx1:bx2]
    except Exception:
        return None
    return None


def detect_track_color_vote(raw_id, crop, curr_time=None):
    """Vote on a track's back-paint color and lock once consistent across frames.

    The lock is per raw tracker ID, so a tracker handoff would otherwise forget
    the colour for a couple of frames and briefly show a fallback Chicken ID.
    A high-confidence first reading locks immediately; an existing lock is kept
    when the detector cannot read the moving/blurred back.
    """
    curr_time = time.time() if curr_time is None else float(curr_time)
    locked = track_locked_color.get(raw_id)
    if crop is None:
        return locked

    # Once locked, re-check only occasionally: the paint is physically fixed to
    # the bird, so a blurry frame must not make its ID flicker.
    sample_interval = 0.5 if locked is not None else 0.15
    if (curr_time - track_last_color_sample.get(raw_id, 0.0)) < sample_interval:
        return locked
    track_last_color_sample[raw_id] = curr_time

    detector = get_color_detector()
    detected = detector.detect(crop)
    if detected is None:
        return locked

    color_key = detected["color"]
    slot_id = int(detected["slot_id"])
    conf = float(detected.get("confidence", 0.0))

    # A single detection at or above the detector's minimum confidence locks
    # the colour immediately. The paint is physically fixed to the bird, so the
    # first reliable reading should assign the Chicken ID/colour right away
    # instead of waiting through multiple votes while the chicken shows
    # "Confirming ID..." on screen.
    if locked is None and conf >= 0.35:
        lock_entry = {
            "color": color_key,
            "display_name": detected.get("display_name", color_key.title()),
            "slot_id": slot_id,
            "confidence": round(conf, 4),
            "votes": 1,
        }
        track_locked_color[raw_id] = lock_entry
        track_color_votes[raw_id].append((color_key, slot_id, conf))
        return lock_entry

    votes = track_color_votes[raw_id]
    votes.append((color_key, slot_id, conf))

    counts = Counter((c, s) for c, s, _ in votes)
    (top_color, top_slot), top_count = counts.most_common(1)[0]
    total_votes = len(votes)
    top_confs = [cf for c, _, cf in votes if c == top_color]
    avg_conf = float(sum(top_confs) / max(1, len(top_confs)))

    # Only two agreeing votes are needed, and they only need 50% agreement.
    min_votes = 2
    if top_count >= min_votes and (top_count / max(1, total_votes)) >= 0.50:
        lock_entry = {
            "color": top_color,
            "display_name": detected.get("display_name", top_color.title()),
            "slot_id": int(top_slot),
            "confidence": round(avg_conf, 4),
            "votes": int(top_count),
        }
        track_locked_color[raw_id] = lock_entry
        return lock_entry
    return locked


def inherit_track_color_state(old_raw_id, new_raw_id):
    """Carry a locked back-paint colour across a tracker ID handoff.

    YOLO/BoT-SORT raw IDs are ephemeral. The paint mark is not, so a handoff
    must not restart colour voting and show a different ID for a few frames.
    """
    if old_raw_id is None or new_raw_id is None:
        return
    lock = track_locked_color.get(old_raw_id)
    if lock is not None and new_raw_id not in track_locked_color:
        track_locked_color[new_raw_id] = dict(lock)
    old_votes = track_color_votes.get(old_raw_id)
    if old_votes and not track_color_votes.get(new_raw_id):
        track_color_votes[new_raw_id].extend(list(old_votes)[-4:])


def seed_track_color_from_display(raw_id, display_id):
    """Reuse a display slot's remembered paint colour for a new raw track."""
    lock = display_locked_color.get(display_id)
    if not isinstance(lock, dict) or not lock.get("color"):
        return None
    if raw_id not in track_locked_color:
        track_locked_color[raw_id] = dict(lock)
    if not track_color_votes.get(raw_id):
        track_color_votes[raw_id].append(
            (
                lock.get("color"),
                int(lock.get("slot_id") or display_id),
                float(lock.get("confidence", 0.0) or 0.0),
            )
        )
    return dict(lock)


# Hard-wired identity for the two painted chickens: red is always #1, blue #2.
# A color class naming one of these (with reasonable confidence) is
# authoritative over a conflicting measured paint reading.
AUTHORITATIVE_COLOR_CLASSES = {"red": 1, "blue": 2}
AUTHORITATIVE_MIN_CONF = 0.6


def build_color_class_map(names):
    """Map detector class ids to paint-slot matches.

    A model fine-tuned on colored chickens exposes classes named after the
    paint colors (e.g. ``{0: 'red', 1: 'blue'}``). Such a class carries the
    same identity signal as a measured back-paint mark, so it is fed into the
    same 1-to-1 slot arbitration - as a fallback behind the paint detector.
    """
    from monitoring.color_tag import UNPAINTED_COLOR_KEY, normalize_color_key, slot_for_color

    result = {}
    for cid, cname in (names or {}).items():
        key = normalize_color_key(cname)
        if key is None or key == UNPAINTED_COLOR_KEY:
            continue
        slot = slot_for_color(key)
        if slot is None:
            continue
        result[int(cid)] = {
            "color": key,
            "display_name": str(cname).strip().title(),
            "slot_id": int(slot),
            "confidence": 1.0,
            "votes": 1,
        }
    return result


def resolve_frame_paint_assignments(confirmed_candidates, frame, curr_time):
    """Run color detection for each confirmed bird in the frame with 1-to-1 slot exclusivity.

    Two sources can name a bird's color: the measured back-paint and a color
    class from a fine-tuned detector. When they disagree the more confident
    one wins (the paint can misread a patch, the class can be a guess), then
    slots are arbitrated 1-to-1.
    """
    raw_matches = {}
    class_matches = {}
    for cand in confirmed_candidates:
        r_id = cand["raw_id"]
        cls_match = cand.get("class_color")
        if cls_match is not None:
            class_matches[r_id] = dict(cls_match)
        crop_slice = _crop_from_box(frame, cand["box"], min_side=24)
        match = detect_track_color_vote(r_id, crop_slice, curr_time)
        if match is not None:
            raw_matches[r_id] = dict(match)

    # Arbitrate collisions: at most one track per frame may hold each paint slot
    def arbitrate(matches, resolved, taken_slots):
        by_slot = defaultdict(list)
        for r_id, m in matches.items():
            by_slot[int(m["slot_id"])].append((r_id, m))
        for slot_id, claimants in by_slot.items():
            if slot_id in taken_slots:
                continue
            claimants.sort(
                key=lambda item: (
                    1 if display_locked_color.get(slot_id, {}).get("color") == item[1]["color"] and track_display_ids.get(item[0]) == slot_id else 0,
                    1 if item[0] in track_locked_color else 0,
                    float(item[1].get("confidence", 0.0)),
                    int(item[1].get("votes", 1)),
                ),
                reverse=True,
            )
            winner_raw, winner_match = claimants[0]
            if winner_raw in resolved:
                continue
            resolved[winner_raw] = winner_match
            taken_slots.add(slot_id)

    # Same bird named by both sources: red/blue classes are hard-wired
    # (red=#1, blue=#2); otherwise keep the more confident one.
    merged = dict(raw_matches)
    for r_id, m in class_matches.items():
        hard_slot = AUTHORITATIVE_COLOR_CLASSES.get(str(m.get("color", "")).lower())
        if hard_slot is not None and float(m.get("confidence", 0.0)) >= AUTHORITATIVE_MIN_CONF:
            merged[r_id] = dict(m, slot_id=int(hard_slot))
        elif r_id not in merged or float(m.get("confidence", 0.0)) > float(merged[r_id].get("confidence", 0.0)):
            merged[r_id] = m

    resolved = {}
    arbitrate(merged, resolved, set())
    return resolved


def assign_display_id(raw_id, cx=None, cy=None, box=None, crop=None, color_match=None):
    """Assign persistent Chicken IDs (#1..#9 by back-paint color, #10 unpainted fallback).

    When a paint color is confirmed on the chicken's back, that color deterministically
    claims its slot (#1 Red .. #9 Black) across sessions and server restarts.
    Unpainted birds fall back to spatial/appearance ReID on non-reserved slots (#10 first).
    """
    curr_time = time.time()
    max_slots = MAX_TRACKED_CHICKENS

    app_info = extract_chicken_appearance(crop, box) if (crop is not None and box is not None) else None

    # Use any existing colour lock for this raw track first. The paint is
    # physically fixed to the bird, so a previous lock survives sampling gaps
    # and tracker handoffs — no need to re-detect or re-vote every frame.
    if color_match is None:
        existing_lock = track_locked_color.get(raw_id)
        if isinstance(existing_lock, dict) and existing_lock.get("color"):
            color_match = dict(existing_lock)

    # Allow direct crop color voting when assign_display_id is called directly (e.g. unit tests)
    if color_match is None and crop is not None:
        color_match = detect_track_color_vote(raw_id, crop, curr_time)

    # A raw tracker ID that is already bound to a display keeps that slot's
    # colour identity even if this frame's paint reading is inconclusive.
    prev_disp_for_color = track_display_ids.get(raw_id)
    if color_match is None and prev_disp_for_color is not None:
        color_match = seed_track_color_from_display(raw_id, prev_disp_for_color)

    # 0. Color-First Deterministic Assignment (solves cross-session & crossing ReID)
    if isinstance(color_match, dict):
        target_slot = int(color_match.get("slot_id") or 0)
        if 1 <= target_slot <= max_slots:
            prev_disp = track_display_ids.get(raw_id)
            if prev_disp == target_slot:
                track_missed_counts[raw_id] = 0
                display_locked_color[target_slot] = dict(color_match)
                if cx is not None and cy is not None:
                    track_last_positions[raw_id] = (cx, cy, curr_time)
                    update_track_velocity(target_slot, cx, cy, curr_time)
                if app_info is not None:
                    update_chicken_appearance_profile(target_slot, app_info)
                return target_slot

            # Check if target_slot is currently held by another raw_id
            conflict_raw = next(
                (r_id for r_id, d_id in list(track_display_ids.items()) if d_id == target_slot and r_id != raw_id),
                None,
            )
            can_claim = True
            if conflict_raw is not None:
                is_missed = track_missed_counts.get(conflict_raw, 0) > 0
                conflict_locked = conflict_raw in track_locked_color and track_locked_color[conflict_raw].get("slot_id") == target_slot
                if is_missed or not conflict_locked:
                    track_display_ids.pop(conflict_raw, None)
                    track_missed_counts.pop(conflict_raw, None)
                    track_last_positions.pop(conflict_raw, None)
                    track_hit_streaks.pop(conflict_raw, None)
                    track_confirmed_raw_ids.discard(conflict_raw)
                else:
                    can_claim = False

            if can_claim:
                if prev_disp is not None and prev_disp != target_slot:
                    # Release temporary fallback slot held before paint was confirmed
                    if prev_disp not in track_display_ids.values() or all(
                        d != prev_disp for r, d in track_display_ids.items() if r != raw_id
                    ):
                        purge_display_id_data(prev_disp)
                inactive_tracks.pop(target_slot, None)
                display_coasting_boxes.pop(target_slot, None)
                track_display_ids[raw_id] = target_slot
                track_missed_counts[raw_id] = 0
                track_confirmed_raw_ids.add(raw_id)
                track_hit_streaks[raw_id] = max(2, track_hit_streaks.get(raw_id, 0))
                display_locked_color[target_slot] = dict(color_match)
                if cx is not None and cy is not None:
                    track_last_positions[raw_id] = (cx, cy, curr_time)
                    update_track_velocity(target_slot, cx, cy, curr_time)
                if app_info is not None:
                    update_chicken_appearance_profile(target_slot, app_info)
                if target_slot not in track_first_seen and not restore_immobility(target_slot, curr_time):
                    track_first_seen[target_slot] = curr_time
                    track_stationary_duration[target_slot] = 0.0
                return target_slot

    # 1. If this raw tracker ID is already mapped, verify bounds, update position/velocity, and return
    if raw_id in track_display_ids:
        disp_id = track_display_ids[raw_id]
        if disp_id <= max_slots:
            track_missed_counts[raw_id] = 0
            if cx is not None and cy is not None:
                track_last_positions[raw_id] = (cx, cy, curr_time)
                update_track_velocity(disp_id, cx, cy, curr_time)
            if app_info is not None:
                update_chicken_appearance_profile(disp_id, app_info)
            return disp_id
        else:
            track_display_ids.pop(raw_id, None)

    # 2. Spatial & Biometric Appearance-Predictive Re-Identification:
    # Check candidates from BOTH:
    #   A) Active tracks that were missed in current frame (raw ID handoff during running)
    #   B) Inactive archived tracks
    best_match_id = None
    best_cost = float("inf")
    matched_from_active_raw = None

    if cx is not None and cy is not None:
        # Candidate source A: missed active display IDs
        missed_active_candidates = []
        for r_id, d_id in list(track_display_ids.items()):
            if d_id > max_slots:
                continue
            m_cnt = track_missed_counts.get(r_id, 0)
            if m_cnt > 0:  # Currently un-matched in this frame
                last_pos = track_last_positions.get(r_id)
                if last_pos:
                    missed_active_candidates.append((d_id, last_pos[0], last_pos[1], last_pos[2], r_id))

        # Candidate source B: inactive archived tracks
        inactive_candidates = []
        for d_id, info in list(inactive_tracks.items()):
            if d_id <= max_slots:
                inactive_candidates.append((d_id, info["cx"], info["cy"], info["time"], None))

        all_candidates = missed_active_candidates + inactive_candidates

        for disp_id, last_cx, last_cy, last_t, old_raw_id in all_candidates:
            elapsed = curr_time - last_t
            if elapsed > 8.0:
                continue

            # Linear motion extrapolation: predict where running chicken moved to
            vx, vy = track_velocities.get(disp_id, (0.0, 0.0))
            pred_cx = last_cx + vx * elapsed
            pred_cy = last_cy + vy * elapsed
            speed = float(np.hypot(vx, vy))

            dist_pred = float(np.hypot(cx - pred_cx, cy - pred_cy))
            dist_last = float(np.hypot(cx - last_cx, cy - last_cy))
            dist = min(dist_pred, dist_last)

            # Dynamic velocity-expanded matching radius (tightened for crowded pens)
            if len(all_candidates) == 1:
                match_radius = 300.0
            elif old_raw_id is not None:
                match_radius = min(350.0, max(160.0, 120.0 + (speed * 0.50) + (150.0 * elapsed)))
            else:
                match_radius = min(300.0, max(120.0, 90.0 + (speed * 0.25) + (80.0 * elapsed)))

            # Biometric appearance cost (wings, plumage, size, feather pattern)
            app_cost = 0.0
            if app_info is not None and disp_id in track_appearance_profiles:
                app_cost = compute_appearance_distance(app_info, track_appearance_profiles[disp_id])

            norm_spatial = min(2.0, dist / max(50.0, match_radius))
            combined_cost = 0.60 * norm_spatial + 0.40 * app_cost

            if dist < match_radius and combined_cost < best_cost:
                best_cost = combined_cost
                best_match_id = disp_id
                matched_from_active_raw = old_raw_id

    if best_match_id is not None:
        # Seamless ID handoff
        if matched_from_active_raw is not None:
            old_raw = matched_from_active_raw
            # Keep the back-paint colour lock across the tracker ID change.
            inherit_track_color_state(old_raw, raw_id)
            track_display_ids.pop(old_raw, None)
            track_missed_counts.pop(old_raw, None)
            track_last_positions.pop(old_raw, None)
            track_hit_streaks.pop(old_raw, None)
            track_confirmed_raw_ids.discard(old_raw)
        else:
            inactive_tracks.pop(best_match_id, None)

        # Instantly remove stale box from coasting so no stuck ghost box is emitted
        display_coasting_boxes.pop(best_match_id, None)

        # Reuse the slot's remembered paint colour so the badge/ID cannot flip
        # while the new tracker waits for its first clean paint reading.
        seed_track_color_from_display(raw_id, best_match_id)

        track_display_ids[raw_id] = best_match_id
        track_missed_counts[raw_id] = 0
        track_confirmed_raw_ids.add(raw_id)  # Preserved confirmation for seamless handoff
        track_hit_streaks[raw_id] = 2
        if cx is not None and cy is not None:
            track_last_positions[raw_id] = (cx, cy, curr_time)
            update_track_velocity(best_match_id, cx, cy, curr_time)
        if app_info is not None:
            update_chicken_appearance_profile(best_match_id, app_info)

        if best_match_id not in track_first_seen:
            track_first_seen[best_match_id] = curr_time
        return best_match_id

    # 3. New Chicken Allocation (unpainted fallback prefers #10 + non-reserved slots first):
    active_display_ids = set(track_display_ids.values())
    detector = get_color_detector()
    preferred_slots = detector.get_fallback_slots(max_slots) + [
        s for s in range(1, max_slots + 1)
    ]
    seen_pref = set()
    ordered_candidates = []
    for s in preferred_slots:
        if 1 <= s <= max_slots and s not in seen_pref:
            seen_pref.add(s)
            ordered_candidates.append(s)

    for cand in ordered_candidates:
        if cand not in active_display_ids:
            purge_display_id_data(cand)
            display_coasting_boxes.pop(cand, None)
            seed_track_color_from_display(raw_id, cand)
            track_display_ids[raw_id] = cand
            track_missed_counts[raw_id] = 0
            if cx is not None and cy is not None:
                track_last_positions[raw_id] = (cx, cy, curr_time)
                update_track_velocity(cand, cx, cy, curr_time)
            if app_info is not None:
                update_chicken_appearance_profile(cand, app_info)
            if not restore_immobility(cand, curr_time):
                track_first_seen[cand] = curr_time
                track_stationary_duration[cand] = 0.0
            return cand

    # Second: Recycle the slot of the chicken that has been absent the longest (highest missed count > 0).
    stale_candidates = []
    for r_id, d_id in list(track_display_ids.items()):
        if d_id <= max_slots:
            m_cnt = track_missed_counts.get(r_id, 0)
            if m_cnt > 0:
                stale_candidates.append((m_cnt, r_id, d_id))

    if stale_candidates:
        stale_candidates.sort(key=lambda x: x[0], reverse=True)
        _, victim_raw_id, recycled_disp_id = stale_candidates[0]

        track_display_ids.pop(victim_raw_id, None)
        track_missed_counts.pop(victim_raw_id, None)
        track_last_positions.pop(victim_raw_id, None)
        track_hit_streaks.pop(victim_raw_id, None)
        track_confirmed_raw_ids.discard(victim_raw_id)
        display_coasting_boxes.pop(recycled_disp_id, None)

        purge_display_id_data(recycled_disp_id)
        seed_track_color_from_display(raw_id, recycled_disp_id)

        track_display_ids[raw_id] = recycled_disp_id
        track_missed_counts[raw_id] = 0
        track_confirmed_raw_ids.add(raw_id)
        track_hit_streaks[raw_id] = 2
        if cx is not None and cy is not None:
            track_last_positions[raw_id] = (cx, cy, curr_time)
            update_track_velocity(recycled_disp_id, cx, cy, curr_time)
        if app_info is not None:
            update_chicken_appearance_profile(recycled_disp_id, app_info)
        if not restore_immobility(recycled_disp_id, curr_time):
            track_first_seen[recycled_disp_id] = curr_time
            track_stationary_duration[recycled_disp_id] = 0.0
        return recycled_disp_id

    # All slots (1..max_slots) actively seen in this exact frame; suppress extra phantom detections
    return None


def cleanup_stale_ids(active_raw_ids, max_missed=25):
    """Keeps tracks alive through brief occlusions / fast movement (25 frames = ~0.8 seconds)
    and archives inactive chickens for seamless spatial re-identification."""
    curr_time = time.time()

    for raw_id in list(track_display_ids.keys()):
        if raw_id not in active_raw_ids:
            cnt = track_missed_counts.get(raw_id, 0) + 1
            track_missed_counts[raw_id] = cnt
            if raw_id not in track_confirmed_raw_ids:
                track_hit_streaks[raw_id] = max(0, track_hit_streaks.get(raw_id, 0) - 1)
            if cnt > max_missed:
                disp_id = track_display_ids.get(raw_id)
                last_pos = track_last_positions.get(raw_id)
                if disp_id is not None and last_pos is not None:
                    inactive_tracks[disp_id] = {
                        "cx": last_pos[0],
                        "cy": last_pos[1],
                        "time": curr_time,
                        "first_seen": track_first_seen.get(disp_id, curr_time)
                    }
                track_display_ids.pop(raw_id, None)
                track_missed_counts.pop(raw_id, None)
                track_last_positions.pop(raw_id, None)
                track_hit_streaks.pop(raw_id, None)
                track_crop_sig.pop(raw_id, None)
                track_frozen_streaks.pop(raw_id, None)
                track_color_votes.pop(raw_id, None)
                track_locked_color.pop(raw_id, None)
                track_last_color_sample.pop(raw_id, None)
                anomaly_cache.pop(disp_id, None)
                anomaly_cache_time.pop(disp_id, None)
                track_confirmed_raw_ids.discard(raw_id)

    # Clean up inactive tracks older than 8.0 seconds (persists identity through brief occlusions, blinks, and head-turns so a returning bird reclaims its ID)
    for disp_id in list(inactive_tracks.keys()):
        if curr_time - inactive_tracks[disp_id]["time"] > 8.0:
            remember_immobility(disp_id, curr_time)
            del inactive_tracks[disp_id]
            purge_display_id_data(disp_id)



# --- Color Palette for Chicken HUD Badges ---
ID_COLORS = [
    (0, 230, 118),   # Vibrant Emerald Green
    (0, 215, 255),   # Bright Cyan
    (255, 170, 0),   # Amber
    (235, 100, 255), # Magenta/Purple
    (255, 120, 0),   # Deep Orange
    (100, 255, 200), # Mint
    (180, 255, 100), # Lime
    (255, 100, 100), # Coral Red
]


def _hex_to_bgr(hex_str, fallback=(0, 230, 118)):
    if not isinstance(hex_str, str):
        return fallback
    cleaned = hex_str.strip().lstrip("#")
    if len(cleaned) != 6:
        return fallback
    try:
        r = int(cleaned[0:2], 16)
        g = int(cleaned[2:4], 16)
        b = int(cleaned[4:6], 16)
        return (b, g, r)
    except ValueError:
        return fallback


def get_id_color(track_id):
    return ID_COLORS[(track_id - 1) % len(ID_COLORS)]


def build_badge_reason(elapsed_obs, behavior_label, stationary_sec, is_isolated,
                       unhealthy_prob, anomaly_score, anomaly_tier="Normal", deviations=None):
    """Short, factual reason for the on-video badge.

    The box colour already encodes the anomaly tier, so the badge text does not
    repeat the tier name. It says what is actually being observed and, when a
    baseline deviation exists, which behavioral evidence supports it. Stationary
    duration is never used as the reason on its own.
    """
    if elapsed_obs < OBSERVATION_WINDOW:
        return ""
    if deviations:
        return str(deviations[0])
    if is_isolated and anomaly_score >= 30:
        return "isolated"
    # Never label a bird 'unwell' when the overall anomaly tier is Normal / Healthy
    if anomaly_tier != "Normal" and unhealthy_prob >= 0.50:
        return "unwell"
    if anomaly_score >= 60:
        return "unusual"
    return behavior_label or ""


def draw_hud_box(img, pt1, pt2, color, thickness=2):
    x1, y1 = max(0, int(pt1[0])), max(0, int(pt1[1]))
    x2, y2 = min(img.shape[1], int(pt2[0])), min(img.shape[0], int(pt2[1]))

    # Full rectangle; the badge above the box carries the chicken ID.
    cv2.rectangle(img, (x1, y1), (x2, y2), color, thickness)




# --- Flask Application ---
flask_app = Flask(__name__)


@flask_app.before_request
def _verify_optional_api_token():
    """Enforce bearer / X-API-Key authentication whenever POULTRYSENSE_API_TOKEN is configured."""
    if not POULTRYSENSE_API_TOKEN:
        return None
    if request.path in ('/', '/api/discover'):
        return None
    supplied = (request.headers.get('X-API-Key') or '').strip()
    if not supplied:
        auth_header = (request.headers.get('Authorization') or '').strip()
        if auth_header.lower().startswith('bearer '):
            supplied = auth_header[7:].strip()
    if not supplied:
        supplied = (request.args.get('token') or '').strip()
    if not supplied or not hmac.compare_digest(supplied, POULTRYSENSE_API_TOKEN):
        return jsonify({"status": "unauthorized", "error": "Invalid or missing API token"}), 401
    return None


def _encode_frame_for_query(target_bytes):
    """Optionally downscale & recompress a JPEG snapshot when ?w= or ?q= is requested."""
    raw_w = request.args.get('w') or request.args.get('width')
    raw_q = request.args.get('q') or request.args.get('quality')
    if not raw_w and not raw_q:
        return target_bytes
    try:
        target_w = int(raw_w) if raw_w else 0
        target_q = int(raw_q) if raw_q else STREAM_JPEG_QUALITY
        target_w = max(160, min(1920, target_w)) if target_w > 0 else 0
        target_q = max(20, min(95, target_q))
        arr = np.frombuffer(target_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return target_bytes
        h, w = img.shape[:2]
        if target_w > 0 and w > target_w:
            new_h = max(1, int(round(h * (target_w / float(w)))))
            img = cv2.resize(img, (target_w, new_h), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, target_q])
        if ok:
            return buf.tobytes()
    except Exception:
        pass
    return target_bytes


@flask_app.route('/api/zones', methods=['GET', 'POST', 'DELETE'])
def api_zones():
    from pipeline.zones import clear_zones, get_zones_state, set_zone
    if request.method == 'GET':
        return jsonify(get_zones_state())
    if request.method == 'DELETE':
        cleared_at = None
        data = request.get_json(silent=True) or {}
        if 'cleared_at' in data:
            try:
                cleared_at = int(data['cleared_at'])
            except (TypeError, ValueError):
                cleared_at = None
        clear_zones(cleared_at=cleared_at)
        state = get_zones_state()
        threading.Thread(target=sync_zones_to_firebase, args=(state,), daemon=True).start()
        return jsonify(state)
    data = request.get_json(silent=True) or {}
    zone_name = str(data.get('zone', '')).strip().lower()
    if zone_name not in {'feeder', 'waterer'}:
        return jsonify({"error": "zone must be 'feeder' or 'waterer'"}), 400
    try:
        x = float(data['x'])
        y = float(data['y'])
        radius = float(data.get('radius', 0.10))
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "x and y floats required"}), 400
    updated_at = None
    if 'updated_at' in data:
        try:
            updated_at = int(data['updated_at'])
        except (TypeError, ValueError):
            updated_at = None
    set_zone(zone_name, x, y, radius=radius, updated_at=updated_at)
    state = get_zones_state()
    threading.Thread(target=sync_zones_to_firebase, args=(state,), daemon=True).start()
    return jsonify(state)


@flask_app.route('/video_feed')
def video_feed():
    mode = request.args.get('mode', 'annotated').lower()
    def generate():
        last_sent = None
        while True:
            with frame_cond:
                deadline = time.monotonic() + 0.5
                while True:
                    frame_bytes = latest_raw_jpeg_bytes if mode == 'raw' else latest_jpeg_bytes
                    if frame_bytes is None:
                        frame_bytes = latest_jpeg_bytes or latest_raw_jpeg_bytes
                    if frame_bytes is not None and frame_bytes is not last_sent:
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    frame_cond.wait(rem)
            if frame_bytes is None or frame_bytes is last_sent:
                continue
            last_sent = frame_bytes
            yield (
                b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '
                + str(len(frame_bytes)).encode('ascii')
                + b'\r\n\r\n'
                + frame_bytes
                + b'\r\n'
            )
    return Response(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')


@flask_app.route('/raw_video_feed')
def raw_video_feed():
    """Multipart MJPEG clean raw video stream (zero AI overlays). Supports optional ?w=<px>&q=<quality>."""
    w_param = request.args.get('w', '')
    q_param = request.args.get('q', '')
    has_eco = bool(w_param or q_param)
    try:
        target_w = max(160, min(1280, int(w_param))) if w_param else None
    except ValueError:
        target_w = None
    try:
        target_q = max(20, min(95, int(q_param))) if q_param else 45
    except ValueError:
        target_q = 45
    min_eco_interval = 0.045 if has_eco else 0.0

    def generate():
        last_sent = None
        last_eco_send = 0.0
        while True:
            with frame_cond:
                deadline = time.monotonic() + 0.5
                while True:
                    frame_bytes = latest_raw_jpeg_bytes or latest_jpeg_bytes
                    if frame_bytes is not None and frame_bytes is not last_sent:
                        break
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    frame_cond.wait(rem)
            if frame_bytes is None or frame_bytes is last_sent:
                continue
            if has_eco:
                now_m = time.monotonic()
                wait_eco = min_eco_interval - (now_m - last_eco_send)
                if wait_eco > 0:
                    time.sleep(wait_eco)
                last_eco_send = time.monotonic()
            last_sent = frame_bytes
            if has_eco and (target_w is not None or q_param):
                arr = np.frombuffer(frame_bytes, dtype=np.uint8)
                img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if img is not None:
                    if target_w and img.shape[1] > target_w:
                        scale = target_w / float(img.shape[1])
                        img = cv2.resize(img, (target_w, max(1, int(img.shape[0] * scale))), interpolation=cv2.INTER_AREA)
                    ok, enc = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, target_q])
                    if ok:
                        frame_bytes = enc.tobytes()
            yield (
                b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '
                + str(len(frame_bytes)).encode('ascii')
                + b'\r\n\r\n'
                + frame_bytes
                + b'\r\n'
            )
    return Response(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')


@flask_app.route('/frame.jpg')
def frame_jpg():
    """Single JPEG snapshot endpoint. Supports ?mode=raw|annotated and optional ?w=<px>&q=<quality>."""
    mode = request.args.get('mode', 'annotated').lower()
    with frame_lock:
        target_bytes = latest_raw_jpeg_bytes if mode == 'raw' else latest_jpeg_bytes
        if target_bytes is None:
            target_bytes = latest_jpeg_bytes or latest_raw_jpeg_bytes
    if target_bytes is None:
        return "No frame available", 404
    return Response(_encode_frame_for_query(target_bytes), mimetype='image/jpeg')


@flask_app.route('/raw_frame.jpg')
def raw_frame_jpg():
    """Single clean raw camera frame without boxes. Supports optional ?w=<px>&q=<quality> for remote mode."""
    with frame_lock:
        target_bytes = latest_raw_jpeg_bytes
    if target_bytes is None:
        return "No frame available", 404
    return Response(_encode_frame_for_query(target_bytes), mimetype='image/jpeg')


@flask_app.route('/flagged_chicken.jpg')
def flagged_chicken_jpg():
    """Returns the most recent flagged recumbent chicken crop snapshot."""
    snapshot_path = os.path.join(SCRIPT_DIR, "flagged_chicken.jpg")
    if os.path.exists(snapshot_path):
        try:
            with open(snapshot_path, "rb") as f:
                img_data = f.read()
            return Response(img_data, mimetype='image/jpeg')
        except Exception:
            pass
    return "No flagged chicken snapshot available", 404


@flask_app.route('/status')
def status():
    """Real-time JSON telemetry endpoint for PoultrySense."""
    with frame_lock:
        latest_status["paused"] = server_paused.is_set()
        if server_paused.is_set():
            latest_status["active"] = False
            latest_status["detection_fps"] = 0.0
            latest_status["detections"] = []
        return jsonify(latest_status)


@flask_app.route('/detections')
def detections():
    """Lightweight AI box metadata for client-side overlay on the raw preview.

    The preview runs at camera FPS; this payload only changes at the detection
    rate (2-3 Hz), so clients can poll it cheaply and redraw boxes without
    re-encoding or re-fetching the video.
    """
    with frame_lock:
        if server_paused.is_set():
            payload = {
                "frame_generation": latest_status.get("detection_frame_generation", 0),
                "updated_at": latest_status.get("detections_updated_at", 0),
                "frame_width": latest_status.get("frame_width", 640),
                "frame_height": latest_status.get("frame_height", 480),
                "detection_fps": 0.0,
                "detections": [],
                "paused": True
            }
            return jsonify(payload)
        payload = {
            "frame_generation": latest_status.get("detection_frame_generation", 0),
            "updated_at": latest_status.get("detections_updated_at", 0),
            "frame_width": latest_status.get("frame_width", 640),
            "frame_height": latest_status.get("frame_height", 480),
            "detection_fps": latest_status.get("detection_fps", 0.0),
            "detections": latest_status.get("detections", []),
            "paused": False
        }
    return jsonify(payload)



@flask_app.route('/scan/start', methods=['POST'])
def scan_start_route():
    """App signals that a diagnostic scan has begun (with optional batch/day/duration)."""
    batch_id = ""
    day_number = 1
    duration_hours = 4
    prev_baseline = None
    try:
        data = request.get_json(force=True, silent=True) or {}
        batch_id = str(data.get("batch_id") or "").strip()
        day_number = int(data.get("day_number") or 1)
        duration_hours = int(data.get("duration_hours") or 4)
        if isinstance(data.get("prev_baseline"), dict):
            prev_baseline = data.get("prev_baseline")
    except (TypeError, ValueError, Exception):
        pass
    scan_start(batch_id=batch_id, day_number=day_number, duration_hours=duration_hours, prev_baseline=prev_baseline)
    return jsonify({
        "status": "success",
        "scan_active": True,
        "batch_id": _scan_state.get("batch_id", ""),
        "day_number": day_number,
        "video_path": _scan_state.get("video_rel_path", "")
    }), 200


@flask_app.route('/recordings/<path:filename>')
def serve_recording(filename):
    """Serve locally recorded daily monitoring MP4 videos."""
    from flask import send_from_directory
    return send_from_directory(RECORDINGS_DIR, filename)


@flask_app.route('/api/remote_info')
def api_remote_info():
    """Return local LAN URL and remote public tunnel URL (if active)."""
    local_ip = get_local_ip()
    return jsonify({
        "local_url": f"http://{local_ip}:5000",
        "public_url": _remote_public_url or ""
    })


@flask_app.route('/scan/stop', methods=['POST'])
def scan_stop_route():
    """App signals that a scan has finished. Sends one summary SMS."""
    barn_name = ""
    try:
        data = request.get_json(force=True, silent=True) or {}
        barn_name = str(data.get("barn_name") or "").strip()
    except Exception:
        pass
    summary = scan_stop(barn_name)
    return jsonify({"status": "success", **summary}), 200


@flask_app.route('/monitoring/status')
def monitoring_status_route():
    """Persistent identity, baseline, and active-alert summary."""
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    return jsonify({"status": "success", **monitoring_service.get_status()})


@flask_app.route('/monitoring/identities')
def monitoring_identities_route():
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    return jsonify({"status": "success", "identities": monitoring_service.get_identities()})


@flask_app.route('/monitoring/profiles')
def monitoring_profiles_route():
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    return jsonify({
        "status": "success",
        "identities": monitoring_service.get_identities(),
        "baselines": monitoring_service.get_baselines(),
        "daily_records": monitoring_service.get_daily_records(),
        "combined_summaries": monitoring_service.get_combined_summaries(),
    })


@flask_app.route('/monitoring/combined')
def monitoring_combined_route():
    """Cumulative Day 1, Days 1-2, ... behavioral evidence reports."""
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    return jsonify({
        "status": "success",
        "combined_summaries": monitoring_service.get_combined_summaries(),
    })


@flask_app.route('/monitoring/identities/verify', methods=['POST'])
def monitoring_verify_identity_route():
    """Confirm an uncertain chicken detection as an existing Chicken #N or a new chicken."""
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    try:
        data = request.get_json(force=True, silent=True) or {}
        raw_id = data.get("raw_id")
        track_id = data.get("track_id")
        target_identity_id = str(data.get("target_identity_id") or "").strip() or None
        confirm_new = bool(data.get("confirm_new", False))

        eff_raw_id = int(raw_id) if raw_id is not None else None
        crop = None
        box = None
        with frame_lock:
            snap_frame = latest_frame.copy() if latest_frame is not None else None
            det_match = next(
                (
                    d for d in (latest_status.get("detections") or [])
                    if (track_id is not None and int(d.get("track_id") or 0) == int(track_id))
                    or (eff_raw_id is not None and int(d.get("raw_id") or -1) == eff_raw_id)
                ),
                None,
            )
        if det_match is not None:
            if eff_raw_id is None and det_match.get("raw_id") is not None:
                eff_raw_id = int(det_match["raw_id"])
            if snap_frame is not None and det_match.get("bbox"):
                box = det_match["bbox"]
                crop = _crop_from_box(snap_frame, box, min_side=24)

        res = monitoring_service.confirm_uncertain_identity(
            eff_raw_id,
            target_identity_id=target_identity_id,
            confirm_new=confirm_new,
            crop=crop,
            box=box,
        )
        if eff_raw_id is not None and not res.get("uncertain"):
            track_uncertain_display_ids.pop(eff_raw_id, None)
        threading.Thread(
            target=sync_monitoring_state_to_firebase, args=(True,), daemon=True
        ).start()
        return jsonify({"status": "success", "result": res, "identities": monitoring_service.get_identities()}), 200
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 400


@flask_app.route('/monitoring/baseline')
def monitoring_baseline_route():
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    return jsonify({"status": "success", "baselines": monitoring_service.get_baselines()})


@flask_app.route('/monitoring/alerts')
def monitoring_alerts_route():
    if monitoring_service is None:
        return jsonify({"status": "disabled", "error": "persistent monitoring is disabled"}), 503
    return jsonify({"status": "success", "alerts": monitoring_service.get_alerts()})


@flask_app.route('/api/alerts')
def api_alerts():
    """Returns active chicken health alerts generated by the vision engine and Gemini."""
    with frame_lock:
        return jsonify({
            "status": "success",
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "global_cooldown_active": is_global_cooldown_active(),
            "global_cooldown_remaining_sec": int(get_global_cooldown_remaining()),
            "gemini_min_query_gap_sec": int(GEMINI_MIN_QUERY_GAP_SEC),
            "gemini_per_bird_cooldown_sec": int(GLOBAL_ALERT_COOLDOWN_SEC),
            "alerts": gemini_escalator.get_active_alerts()
        })


@flask_app.route('/api/reid/colors', methods=['GET', 'POST'])
def api_reid_colors():
    """Get or update active back-paint colors used for persistent chicken ReID."""
    detector = get_color_detector()
    if request.method == 'POST':
        try:
            data = request.get_json(force=True, silent=True) or {}
            if "enabled_colors" in data and isinstance(data["enabled_colors"], list):
                detector.set_enabled_colors(data["enabled_colors"])
        except Exception as exc:
            return jsonify({"status": "error", "error": str(exc)}), 400
    cfg = detector.get_config()
    active_bindings = {
        str(disp_id): dict(info)
        for disp_id, info in display_locked_color.items()
    }
    return jsonify({"status": "success", **cfg, "active_bindings": active_bindings})


@flask_app.route('/api/reid/calibrate', methods=['POST'])
def api_reid_calibrate():
    """Calibrate HSV color bounds for a paint color from a currently tracked bird."""
    detector = get_color_detector()
    try:
        data = request.get_json(force=True, silent=True) or {}
        if data.get("reset"):
            detector.clear_calibration(data.get("color"))
            return jsonify({"status": "success", **detector.get_config()})

        color_name = str(data.get("color") or "").strip().lower()
        track_id = int(data.get("track_id") or 0)
        if not color_name or track_id <= 0:
            return jsonify({"status": "error", "error": "color and track_id are required"}), 400

        with frame_lock:
            snap_frame = latest_frame.copy() if latest_frame is not None else None
            det_match = next(
                (d for d in (latest_status.get("detections") or []) if int(d.get("track_id") or 0) == track_id),
                None,
            )
        if snap_frame is None or det_match is None or not det_match.get("bbox"):
            return jsonify({"status": "error", "error": "Target chicken not currently visible"}), 404

        crop = _crop_from_box(snap_frame, det_match["bbox"], min_side=24)
        cal = detector.calibrate_from_crop(color_name, crop)
        if cal is None:
            return jsonify({"status": "error", "error": "Could not extract a clear paint mark from that chicken"}), 422
        return jsonify({"status": "success", "calibration": cal, **detector.get_config()})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 400


@flask_app.route('/api/discover')
def api_discover():
    """Lightweight endpoint for app auto-discovery."""
    return jsonify({
        "service": "poultrysense_ai",
        "name": "PoultrySense AI Vision Hub",
        "version": "2.0",
        "status": "online"
    })


@flask_app.route('/power/shutdown', methods=['POST'])
def power_shutdown():
    """Remote desktop computer shutdown endpoint triggered by PoultrySense app."""
    print("[POWER] Remote shutdown signal received from PoultrySense App!")

    def execute_shutdown():
        time.sleep(1)
        if sys.platform.startswith('win'):
            os.system('shutdown /s /t 5 /c "PoultrySense Remote Shutdown"')
        else:
            os.system('shutdown -h +1 "PoultrySense Remote Shutdown"')

    threading.Thread(target=execute_shutdown, daemon=True).start()
    return jsonify({
        "status": "success",
        "message": "Desktop computer shutdown sequence initiated. PC will turn off in 5 seconds."
    })


@flask_app.route('/server/stop', methods=['GET', 'POST'])
def server_stop():
    """Gracefully stop the AI server (detection loop) via app toggle."""
    print("[SERVER] Stop requested by PoultrySense App.")
    server_stop_event.set()
    with frame_lock:
        latest_status["active"] = False
        latest_status["detection_fps"] = 0.0
        latest_status["detections"] = []
    return jsonify({"status": "stopping", "message": "AI server is shutting down."})


@flask_app.route('/server/pause', methods=['GET', 'POST'])
def server_pause():
    """Pause detection via app toggle (server stays alive)."""
    server_paused.set()
    with frame_lock:
        latest_status["active"] = False
        latest_status["paused"] = True
        latest_status["detection_fps"] = 0.0
        latest_status["detections"] = []
    if requests is not None:
        def _sync_fb_pause():
            try:
                requests.put(f"{FIREBASE_DATABASE_URL}/system_control/ai_server.json", json="off", timeout=2)
            except Exception:
                pass
        threading.Thread(target=_sync_fb_pause, daemon=True).start()
    print("[SERVER] Paused by PoultrySense App.")
    return jsonify({"status": "paused", "running": False})


@flask_app.route('/server/resume', methods=['GET', 'POST'])
def server_resume():
    """Resume detection via app toggle."""
    server_paused.clear()
    with frame_lock:
        latest_status["paused"] = False
        latest_status["active"] = True
    if requests is not None:
        def _sync_fb_resume():
            try:
                requests.put(f"{FIREBASE_DATABASE_URL}/system_control/ai_server.json", json="on", timeout=2)
            except Exception:
                pass
        threading.Thread(target=_sync_fb_resume, daemon=True).start()
    print("[SERVER] Resumed by PoultrySense App.")
    return jsonify({"status": "running", "running": True})


@flask_app.route('/server/status', methods=['GET'])
def server_status():
    """Report whether the AI server loop is running/active/paused."""
    is_paused = server_paused.is_set()
    is_stopped = server_stop_event.is_set()
    running = not is_stopped and not is_paused
    return jsonify({
        "status": "stopped" if is_stopped else ("paused" if is_paused else "running"),
        "running": running,
        "paused": is_paused,
        "stopped": is_stopped,
        "active": running
    })


@flask_app.route('/api/sensor', methods=['GET', 'POST'])
def handle_sensor():
    """Receive or retrieve live environmental sensor data from ESP32."""
    global latest_sensor_data
    if request.method == 'POST':
        try:
            data = request.get_json(force=True)
            if data:
                with frame_lock:
                    if "temperature" in data:
                        latest_sensor_data["temperature"] = float(data["temperature"])
                        latest_status["temperature"] = latest_sensor_data["temperature"]
                    if "humidity" in data:
                        latest_sensor_data["humidity"] = float(data["humidity"])
                        latest_status["humidity"] = latest_sensor_data["humidity"]
                    latest_sensor_data["last_updated"] = time.time()
                print(f"[ESP32] Live Sensor: Temp={latest_sensor_data['temperature']:.1f}°C, "
                      f"Hum={latest_sensor_data['humidity']:.1f}%")
                return jsonify({"status": "success", "received": latest_sensor_data}), 200
        except Exception as e:
            return jsonify({"status": "error", "message": str(e)}), 400
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400
    else:
        with frame_lock:
            return jsonify(latest_sensor_data), 200


@flask_app.route('/reset_ids')
def reset_ids():
    """Reset persistent chicken IDs, track histories, baselines, Gemini verdicts, and alert cooldown."""
    reset_all_tracking_state()
    return jsonify({"status": "success", "message": "Chicken tracking IDs, histories, verdicts, and alert cooldown reset successfully."})


@flask_app.route('/api/camera/select', methods=['GET', 'POST'])
@flask_app.route('/api/camera/set', methods=['GET', 'POST'])
def select_camera():
    global active_cam
    target = request.args.get('camera_index') or request.args.get('camera_id') or request.args.get('index')
    if not target and request.is_json:
        data = request.get_json(silent=True) or {}
        target = data.get('camera_index', data.get('camera_id', data.get('index')))

    if target is None:
        return jsonify({"success": False, "error": "Missing camera_index"}), 400

    try:
        target_idx = int(target)
        if request.args.get('camera_id') is not None and target_idx in (1, 2, 3):
            target_idx = target_idx - 1
    except Exception as e:
        return jsonify({"success": False, "error": f"Invalid camera parameter: {e}"}), 400

    if active_cam is None:
        return jsonify({"success": False, "error": "Camera engine not active"}), 503

    if getattr(active_cam, "index", None) == target_idx and active_cam.isOpened():
        return jsonify({
            "success": True,
            "active_camera_index": target_idx,
            "camera_name": f"Camera {target_idx + 1}",
            "status": "already_active"
        })

    ok = active_cam.switch_camera(target_idx)
    if ok:
        reset_all_tracking_state()
        def _sync_fb_cam(idx):
            try:
                requests.put(f"{FIREBASE_DATABASE_URL}/system_control/active_camera.json", json=idx, timeout=3)
            except Exception:
                pass
        threading.Thread(target=_sync_fb_cam, args=(target_idx,), daemon=True).start()
        return jsonify({
            "success": True,
            "active_camera_index": target_idx,
            "camera_name": f"Camera {target_idx + 1}",
            "status": "switched"
        })
    else:
        return jsonify({
            "success": False,
            "error": f"Failed to switch to camera {target_idx}"
        }), 500


@flask_app.route('/api/cameras', methods=['GET'])
def list_cameras():
    global active_cam
    cameras = []
    current_idx = active_cam.index if active_cam else 0
    for idx in range(3):
        is_current = (idx == current_idx and active_cam and active_cam.cap and active_cam.cap.isOpened())
        if is_current:
            cameras.append({
                "id": idx + 1,
                "index": idx,
                "name": f"Camera {idx + 1}",
                "available": True,
                "active": True
            })
        else:
            test_cap = cv2.VideoCapture(idx, cv2.CAP_DSHOW)
            avail = test_cap.isOpened()
            if not avail:
                test_cap.release()
                test_cap = cv2.VideoCapture(idx, cv2.CAP_MSMF)
                avail = test_cap.isOpened()
            test_cap.release()
            cameras.append({
                "id": idx + 1,
                "index": idx,
                "name": f"Camera {idx + 1}",
                "available": avail,
                "active": False
            })
    return jsonify({"cameras": cameras, "active_camera_index": current_idx})


@flask_app.route('/')
def index():
    return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>PoultrySense AI — Chicken Health & Behavior Stream</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;600;700;800&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg: #070D08;
            --surface: #0E1A11;
            --surface-elevated: #162B1D;
            --border: #1E3B27;
            --primary: #00E676;
            --primary-glow: rgba(0, 230, 118, 0.25);
            --text-main: #F0FDF4;
            --text-muted: #86A789;
            --warn: #FFB300;
            --danger: #FF5252;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            background-color: var(--bg);
            color: var(--text-main);
            font-family: 'Outfit', -apple-system, sans-serif;
            min-height: 100vh;
            padding: 24px 16px;
            display: flex;
            flex-direction: column;
            align-items: center;
        }
        .container {
            width: 100%;
            max-width: 960px;
            display: flex;
            flex-direction: column;
            gap: 20px;
        }
        header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            flex-wrap: wrap;
            gap: 12px;
            border-bottom: 1px solid var(--border);
            padding-bottom: 16px;
        }
        .logo-group {
            display: flex;
            align-items: center;
            gap: 12px;
        }
        .logo-icon {
            font-size: 28px;
            background: var(--surface-elevated);
            padding: 8px 12px;
            border-radius: 12px;
            border: 1px solid var(--border);
        }
        h1 {
            font-size: 24px;
            font-weight: 800;
            letter-spacing: -0.5px;
            color: var(--text-main);
        }
        .status-pill {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: rgba(0, 230, 118, 0.12);
            color: var(--primary);
            border: 1px solid rgba(0, 230, 118, 0.3);
            padding: 6px 14px;
            border-radius: 999px;
            font-size: 13px;
            font-weight: 700;
        }
        .pulse-dot {
            width: 8px;
            height: 8px;
            border-radius: 50%;
            background: var(--primary);
            box-shadow: 0 0 10px var(--primary);
            animation: pulse 1.8s infinite;
        }
        @keyframes pulse {
            0%, 100% { opacity: 1; transform: scale(1); }
            50% { opacity: 0.4; transform: scale(0.85); }
        }
        .video-card {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 20px;
            overflow: hidden;
            box-shadow: 0 12px 36px rgba(0,0,0,0.5);
            position: relative;
        }
        .video-feed {
            width: 100%;
            display: block;
            border-radius: 20px;
            min-height: 380px;
            background: #000;
            object-fit: cover;
        }
        #detection-overlay {
            position: absolute;
            inset: 0;
            width: 100%;
            height: 100%;
            border-radius: 20px;
            pointer-events: none;
        }
        .metrics-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 14px;
        }
        .metric-card {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 16px;
            padding: 16px;
            display: flex;
            flex-direction: column;
            gap: 4px;
        }
        .metric-title {
            font-size: 13px;
            color: var(--text-muted);
            text-transform: uppercase;
            letter-spacing: 0.5px;
            font-weight: 600;
        }
        .metric-value {
            font-size: 26px;
            font-weight: 800;
            color: var(--text-main);
            font-family: 'JetBrains Mono', monospace;
        }
        .metric-value.highlight {
            color: var(--primary);
        }
        .nav-actions {
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
        }
        .btn {
            background: var(--surface-elevated);
            color: var(--text-main);
            border: 1px solid var(--border);
            padding: 10px 18px;
            border-radius: 12px;
            font-weight: 700;
            font-size: 14px;
            text-decoration: none;
            cursor: pointer;
            transition: all 0.2s ease;
            display: inline-flex;
            align-items: center;
            gap: 8px;
        }
        .btn:hover {
            border-color: var(--primary);
            color: var(--primary);
            box-shadow: 0 0 12px var(--primary-glow);
        }
    </style>
</head>
<body>
    <div class="container">
        <header>
            <div class="logo-group">
                <div class="logo-icon">🐔</div>
                <div>
                    <h1>PoultrySense AI Vision</h1>
                    <div style="font-size: 13px; color: var(--text-muted);">YOLO26n Chicken Health & Behavior Engine</div>
                </div>
            </div>
            <div class="status-pill">
                <div class="pulse-dot"></div>
                <span id="live-indicator">AI ENGINE ACTIVE</span>
            </div>
        </header>

        <div class="video-card">
            <img class="video-feed" src="/video_feed" alt="PoultrySense Live AI Stream">
            <canvas id="detection-overlay"></canvas>
        </div>

        <div class="metrics-grid">
            <div class="metric-card">
                <span class="metric-title">Flock Count</span>
                <span class="metric-value highlight" id="metric-flock">-</span>
            </div>
            <div class="metric-card">
                <span class="metric-title">Health Vitality</span>
                <span class="metric-value" id="metric-vitality">100%</span>
            </div>
            <div class="metric-card">
                <span class="metric-title">Detection FPS</span>
                <span class="metric-value highlight" id="metric-fps">-</span>
            </div>
            <div class="metric-card">
                <span class="metric-title">Spatial Warnings</span>
                <span class="metric-value" id="metric-isolated">0</span>
            </div>
        </div>

        <div class="nav-actions">
            <a class="btn" href="/video_feed" target="_blank">📺 Detection Feed</a>
            <a class="btn" href="/raw_video_feed" target="_blank">📹 Streaming Feed</a>
            <button class="btn" onclick="toggleFeedMode()" id="btn-toggle-feed">Switch to Clean Stream</button>
            <a class="btn" href="/status" target="_blank">📊 JSON Telemetry</a>
            <button class="btn" onclick="fetch('/reset_ids').then(() => alert('IDs Reset!'));">🔄 Reset Tracking IDs</button>
        </div>
    </div>

    <script>
        let isStreaming = false; // Detection mode by default: smooth stream + AI overlay
        const overlayCanvas = document.getElementById('detection-overlay');
        const overlayCtx = overlayCanvas.getContext('2d');

        function clearOverlay() {
            overlayCtx.setTransform(1, 0, 0, 1, 0, 0);
            overlayCtx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);
        }

        function toggleFeedMode() {
            isStreaming = !isStreaming;
            const img = document.querySelector('.video-feed');
            if (isStreaming) {
                if (img) img.src = '/raw_video_feed';
                document.getElementById('btn-toggle-feed').innerText = 'Switch to Detection Feed';
                clearOverlay();
            } else {
                if (img) img.src = '/video_feed';
                document.getElementById('btn-toggle-feed').innerText = 'Switch to Clean Stream';
                clearOverlay();
            }
        }

        // The server publishes detections at ~9 Hz. Instead of snapping boxes on
        // each poll, keep the newest target and ease the drawn box toward it on
        // every animation frame so motion reads as continuous.
        const trackedBoxes = new Map();
        let overlayLoopRunning = false;

        function startOverlayLoop() {
            if (overlayLoopRunning) return;
            overlayLoopRunning = true;
            let last = performance.now();

            function frame(now) {
                const dt = Math.min(0.1, (now - last) / 1000);
                last = now;

                if (isStreaming) {
                    overlayCtx.setTransform(1, 0, 0, 1, 0, 0);
                    overlayCtx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);
                    trackedBoxes.clear();
                    overlayLoopRunning = false;
                    return;
                }

                const dpr = window.devicePixelRatio || 1;
                overlayCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
                overlayCtx.clearRect(0, 0, overlayCanvas.width, overlayCanvas.height);

                // Responsive real-time tracking (immediate snap, zero float/lag).
                const posFactor = 1 - Math.exp(-35 * dt);
                const alphaFactor = 1 - Math.exp(-25 * dt);
                let stillAnimating = false;

                trackedBoxes.forEach((box, key) => {
                    box.current.x += (box.target.x - box.current.x) * posFactor;
                    box.current.y += (box.target.y - box.current.y) * posFactor;
                    box.current.w += (box.target.w - box.current.w) * posFactor;
                    box.current.h += (box.target.h - box.current.h) * posFactor;
                    box.alpha += (box.targetAlpha - box.alpha) * alphaFactor;

                    const posDiff = Math.abs(box.current.x - box.target.x) +
                                    Math.abs(box.current.y - box.target.y);
                    if (posDiff > 0.5 || Math.abs(box.alpha - box.targetAlpha) > 0.01) {
                        stillAnimating = true;
                    }

                    // Fade out then drop tracks that are no longer detected.
                    if (!box.alive && box.alpha < 0.03) {
                        trackedBoxes.delete(key);
                        return;
                    }
                    if (box.alpha <= 0.01) return;

                    const x = box.current.x;
                    const y = box.current.y;
                    const w = box.current.w;
                    const h = box.current.h;

                    overlayCtx.globalAlpha = box.alpha;
                    overlayCtx.strokeStyle = box.color;
                    overlayCtx.lineWidth = 3;
                    overlayCtx.strokeRect(x, y, w, h);

                    overlayCtx.font = 'bold 13px system-ui, sans-serif';
                    const textWidth = overlayCtx.measureText(box.label).width;
                    const labelY = Math.max(0, y - 20);
                    overlayCtx.fillStyle = 'rgba(15,23,42,0.82)';
                    overlayCtx.fillRect(x, labelY, textWidth + 12, 20);
                    overlayCtx.fillStyle = box.color;
                    overlayCtx.fillText(box.label, x + 6, labelY + 14);
                    overlayCtx.globalAlpha = 1;
                });

                if (trackedBoxes.size > 0 || stillAnimating) {
                    requestAnimationFrame(frame);
                } else {
                    overlayLoopRunning = false;
                }
            }

            requestAnimationFrame(frame);
        }

        function drawDetections(payload) {
            const img = document.querySelector('.video-feed');
            if (isStreaming || (img && img.src.includes('video_feed') && !img.src.includes('raw_video_feed'))) {
                clearOverlay();
                return;
            }

            const img = document.querySelector('.video-feed');
            const rect = img.getBoundingClientRect();
            const dpr = window.devicePixelRatio || 1;
            const viewW = Math.max(1, Math.round(rect.width));
            const viewH = Math.max(1, Math.round(rect.height));

            if (overlayCanvas.width !== Math.round(viewW * dpr) ||
                overlayCanvas.height !== Math.round(viewH * dpr)) {
                overlayCanvas.width = Math.round(viewW * dpr);
                overlayCanvas.height = Math.round(viewH * dpr);
            }

            overlayCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
            overlayCtx.clearRect(0, 0, viewW, viewH);

            const srcW = payload.frame_width || 640;
            const srcH = payload.frame_height || 480;
            // Match the preview's object-fit: cover transform.
            const scale = Math.max(viewW / srcW, viewH / srcH);
            const offsetX = (viewW - srcW * scale) / 2;
            const offsetY = (viewH - srcH * scale) / 2;

            const seen = new Set();
            (payload.detections || []).forEach((det, index) => {
                const bbox = det.bbox;
                if (!bbox || bbox.length < 4) return;

                const trackId = det.track_id || 0;
                const key = trackId > 0 ? trackId : -(index + 1000);
                seen.add(key);

                const tier = det.anomaly_tier || 'Normal';
                const color = tier === 'High Concern' ? '#ff4646'
                    : tier === 'Suspicious' ? '#ff8c00'
                    : tier === 'Monitor' ? '#00d7ff' : '#00e676';

                const reason = String(det.reason || '').trim();
                const label = '#' + trackId +
                    (reason ? ' ' + reason : '') +
                    (det.gemini_verified ? ' \u2713' : '');

                const target = {
                    x: bbox[0] * scale + offsetX,
                    y: bbox[1] * scale + offsetY,
                    w: (bbox[2] - bbox[0]) * scale,
                    h: (bbox[3] - bbox[1]) * scale
                };

                const existing = trackedBoxes.get(key);
                if (existing) {
                    existing.target = target;
                    existing.color = color;
                    existing.label = label;
                    existing.targetAlpha = 1;
                    existing.alive = true;
                } else {
                    // New bird: fade in where it was detected instead of flying in.
                    trackedBoxes.set(key, {
                        current: { ...target },
                        target: target,
                        color: color,
                        label: label,
                        alpha: 0,
                        targetAlpha: 1,
                        alive: true
                    });
                }
            });

            trackedBoxes.forEach((box, key) => {
                if (!seen.has(key)) {
                    trackedBoxes.delete(key);
                }
            });

            startOverlayLoop();
        }

        let detectionsFetchInFlight = false;
        setInterval(() => {
            if (detectionsFetchInFlight) return;
            detectionsFetchInFlight = true;
            fetch('/detections')
                .then(res => res.json())
                .then(drawDetections)
                .catch(() => {})
                .finally(() => { detectionsFetchInFlight = false; });
        }, 40);

        setInterval(() => {
            fetch('/status')
                .then(res => res.json())
                .then(data => {
                    document.getElementById('metric-flock').innerText = data.flock_count || data.person_count || 0;
                    document.getElementById('metric-fps').innerText = (data.detection_fps || 0).toFixed(1);
                    document.getElementById('metric-vitality').innerText = (data.health_index || 100) + '%';
                    document.getElementById('metric-isolated').innerText = data.isolated_count || 0;
                })
                .catch(() => {});
        }, 1000);
    </script>
</body>
</html>"""


# --- Decoupled Camera Preview Publisher ---
def stream_publisher(cam, frame_buffer, stop_event):
    """Publish clean camera frames at the camera's own frame rate.

    This thread never runs YOLO. It keeps the preview smooth even while the
    detection worker is busy, and only the newest frame is retained so the
    detection worker can never build a latency backlog.
    """
    global latest_frame, latest_raw_jpeg_bytes, latest_status

    inv_gamma = 1.0 / 1.5
    low_light_lut = np.array(
        [((i / 255.0) ** inv_gamma) * 255 for i in range(256)]
    ).astype("uint8")

    prev_encode_time = time.monotonic()
    smooth_fps = 30.0
    min_encode_interval = 1.0 / max(1.0, STREAM_MAX_FPS)
    last_encode = 0.0
    last_cam_generation = 0
    last_cam_info = 0.0

    while not stop_event.is_set():
        ret, frame, last_cam_generation = cam.read_newer(
            last_cam_generation, timeout=0.5
        )
        if not ret or frame is None:
            continue

        # Fast 8x sub-sampled luminance check (~0.05 ms)
        if frame[::8, ::8].mean() < 45:
            frame = cv2.LUT(frame, low_light_lut)

        # Always hand the freshest frame to the detection worker. Publishing is
        # cheap; only JPEG encoding is rate-limited to avoid wasting CPU when a
        # camera delivers far more frames than the preview needs.
        frame_buffer.publish(frame)

        now = time.monotonic()
        if now - last_encode < min_encode_interval:
            continue
        last_encode = now

        inst_fps = 1.0 / max(1e-5, now - prev_encode_time)
        prev_encode_time = now
        smooth_fps = 0.85 * smooth_fps + 0.15 * min(inst_fps, 120.0)

        ok, clean_jpeg = cv2.imencode(
            '.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, STREAM_JPEG_QUALITY]
        )
        if not ok:
            continue

        with frame_cond:
            latest_frame = frame
            latest_raw_jpeg_bytes = clean_jpeg.tobytes()
            latest_status["active"] = True
            latest_status["fps"] = round(smooth_fps, 1)
            latest_status["stream_fps"] = round(smooth_fps, 1)
            # Surface the negotiated camera mode and reader health ~1 Hz so a
            # silent MJPG/buffer downgrade is visible in /status instead of
            # only in the startup log.
            if now - last_cam_info >= 1.0:
                last_cam_info = now
                latest_status["camera"] = cam.info()
            frame_cond.notify_all()


# --- Main Inference & Camera Loop ---
def _track_device(exec_device, model_path):
    """Return a device string Ultralytics/torch can actually accept.

    ``intel:gpu`` and friends are OpenVINO-only names. ``select_device()``
    passes them straight through, so handing one to a PyTorch/ONNX model
    crashes inside ``torch.device()`` with "Invalid device string". When the
    OpenVINO export is missing and we fall back to ``.pt``, the device has to
    fall back too.
    """
    dev = str(exec_device or "")
    path = str(model_path or "").rstrip("\\/").lower()
    if dev.startswith(("intel", "tpu", "vulkan")) and not path.endswith("_openvino_model"):
        return "cpu"
    return dev


def camera_loop():
    global latest_frame, latest_jpeg_bytes, latest_raw_jpeg_bytes, latest_status, _last_cooldown_log_time, active_cam

    print("[INFO] Initializing PoultrySense AI Engine...")

    backend, exec_device, model_format = get_inference_backend()
    print(f"[AI ENGINE] Backend={backend} device={exec_device} format={model_format}")
    if INT8_ENABLED and model_format != "openvino":
        print(
            f"[WARN] POULTRYSENSE_INT8 is set but the detector backend is "
            f"'{model_format}'. INT8 quantization is only wired for the OpenVINO "
            f"path, so the detector stays FP32."
        )
    if backend == "directml":
        enable_directml_providers()

    det_model = None
    behavior_model = None
    health_model = None
    chicken_classes = [0]
    # Detector class id -> paint slot match (for color-class fine-tunes).
    chicken_color_classes = {}
    person_model = None
    person_device = None
    face_detector = None
    actual_det_imgsz = DETECTOR_IMGSZ

    if HAS_YOLO:
        # 1. Chicken Detection Model
        det_path = get_model_path(DET_MODELS)
        resolved_det = det_path
        if det_path:
            try:
                if model_format == "onnx":
                    resolved_det = resolve_onnx(det_path, imgsz=DETECTOR_IMGSZ)
                elif model_format == "openvino":
                    print(f"[INFO] Detector precision: {DETECTOR_PRECISION}")
                    resolved_det = resolve_accelerated_model(
                        det_path, imgsz=DETECTOR_IMGSZ, precision=DETECTOR_PRECISION
                    )
                else:
                    resolved_det = det_path
                print(f"[INFO] Loading Detection Model from: {resolved_det}")
                if _track_device(exec_device, resolved_det) != exec_device:
                    print(
                        "[WARN] Accelerated OpenVINO model unavailable; the detector "
                        "will run on CPU via PyTorch (slower). Check the [OpenVINO] "
                        "lines above for the export error."
                    )
                try:
                    det_model = YOLO(resolved_det, task='detect')
                except Exception as ex_ov:
                    print(f"[WARN] Accelerated load notice ({ex_ov}); falling back to native PyTorch .pt: {det_path}")
                    det_model = YOLO(det_path, task='detect')
                    resolved_det = det_path

                actual_det_imgsz = DETECTOR_IMGSZ
                metadata_names = None
                meta_file = os.path.join(resolved_det, "metadata.yaml") if (isinstance(resolved_det, str) and os.path.isdir(resolved_det)) else None
                if meta_file and os.path.exists(meta_file):
                    try:
                        import yaml
                        with open(meta_file, "r") as mf:
                            mdata = yaml.safe_load(mf)
                            if "imgsz" in mdata and isinstance(mdata["imgsz"], (list, tuple)):
                                actual_det_imgsz = int(mdata["imgsz"][0])
                                print(f"[OpenVINO] Detector compiled input matches metadata imgsz={actual_det_imgsz}")
                            if isinstance(mdata.get("names"), dict):
                                metadata_names = {int(k): str(v) for k, v in mdata["names"].items()}
                    except Exception:
                        pass

                print("[INFO] YOLO Detection Model loaded successfully!")

                # Determine strict chicken class ID(s). Avoid touching .names on
                # OpenVINO exports: it triggers a ~25s lazy weight load, so the
                # export's metadata.yaml names are used there instead.
                det_names = {}
                resolved_is_openvino = (
                    isinstance(resolved_det, str)
                    and resolved_det.rstrip("\\/").lower().endswith("_openvino_model")
                )
                if not resolved_is_openvino and hasattr(det_model, 'names') and det_model.names:
                    det_names = {int(k): str(v) for k, v in det_model.names.items()}
                elif metadata_names:
                    det_names = metadata_names

                found_classes = []
                for cid, cname in det_names.items():
                    name_str = str(cname).lower()
                    if any(k in name_str for k in ["chicken", "poultry", "hen", "rooster", "bird"]):
                        found_classes.append(int(cid))

                # If using standard COCO model (like yolo26n.pt), class 14 is bird.
                if not found_classes and 14 in det_names:
                    found_classes = [14]
                elif not found_classes and len(det_names) == 1:
                    found_classes = [0]

                if found_classes:
                    chicken_classes = found_classes
                else:
                    chicken_classes = [0]

                # A detector fine-tuned with color class names (red/blue/...)
                # supplies identity directly from its class output.
                chicken_color_classes = build_color_class_map(det_names)
                if chicken_color_classes:
                    chicken_classes = sorted(set(chicken_classes) | set(chicken_color_classes))
                    color_desc = {cid: m["color"] for cid, m in chicken_color_classes.items()}
                    print(f"[INFO] Detector color classes: {color_desc} -> paint slots (paint detector stays the fallback)")

                class_labels = [str(c) for c in chicken_classes]
                print(f"[INFO] STRICT CHICKEN FILTER: Tracking only class IDs {chicken_classes} -> {class_labels}")
            except Exception as e:
                print(f"[WARN] Failed to load Detection Model: {e}")

        # Human / Person Veto Filter (prevents hands, arms, and people from false-triggering chicken tracks)
        person_model = None
        yolo_person_path = os.path.join(SCRIPT_DIR, "yolo26n.pt")
        try:
            if not os.path.exists(yolo_person_path):
                print("[INFO] Human Veto Model missing. Downloading yolo26n.pt...")
                import urllib.request
                urllib.request.urlretrieve(
                    "https://github.com/ultralytics/assets/releases/download/v8.4.0/yolo26n.pt",
                    yolo_person_path
                )
            if os.path.exists(yolo_person_path):
                # With _DML_EXEC_LOCK serializing ONNX Runtime DirectML calls,
                # offload person veto to GPU (3.4x faster than Ryzen CPU) unless forced to CPU.
                dml_veto = os.environ.get("POULTRYSENSE_VETO_ONNX", "1").strip().lower() not in {"0", "false", "no"}
                if model_format == "onnx" and (backend != "directml" or dml_veto):
                    resolved_person = resolve_onnx(yolo_person_path, imgsz=384)
                elif model_format == "openvino":
                    resolved_person = resolve_accelerated_model(yolo_person_path, imgsz=384)
                else:
                    resolved_person = yolo_person_path
                    if backend == "directml":
                        person_device = "cpu"
                person_model = YOLO(resolved_person, task='detect')
                if backend == "directml" and str(resolved_person).lower().endswith(".onnx"):
                    try:
                        import numpy as _np
                        person_model.predict(source=_np.zeros((384, 384, 3), dtype=_np.uint8), imgsz=384, verbose=False)
                    except Exception:
                        pass
                dev_note = f", device={person_device}" if person_device else (" (DirectML)" if str(resolved_person).lower().endswith(".onnx") else "")
                print(f"[INFO] Human & Hand Veto Filter active ({os.path.basename(resolved_person)}{dev_note})")
        except Exception as ex_p:
            print(f"[WARN] Human Veto Filter initialization warning: {ex_p}")

        # Face detector (MediaPipe) for the human/face veto, off the detection thread.
        try:
            import mediapipe as mp
            face_detector = mp.solutions.face_detection.FaceDetection(
                model_selection=1, min_detection_confidence=0.5
            )
            print("[INFO] MediaPipe face veto active")
        except Exception as ex_fd:
            print(f"[WARN] MediaPipe face veto unavailable: {ex_fd}")

        # Pin the device once so Ultralytics does not rebuild the predictor (and
        # recompile OpenVINO) on every track() call, and warm it up.
        if det_model is not None:
            try:
                det_model.overrides["device"] = exec_device
                import numpy as _np
                _dummy = _np.zeros((actual_det_imgsz, actual_det_imgsz, 3), dtype=_np.uint8)
                det_model.predict(source=_dummy, imgsz=actual_det_imgsz, verbose=False)
                print(f"[INFO] Detector pinned to device={exec_device} and warmed up")
            except Exception as ex_wu:
                print(f"[WARN] Detector warm-up notice: {ex_wu}")

        # 2. Behavior Classification Model
        beh_path = get_model_path(BEHAVIOR_MODELS)
        if beh_path:
            try:
                resolved_beh = resolve_onnx(beh_path, imgsz=CLASSIFIER_IMGSZ) if model_format == "onnx" else beh_path
                beh_tag = "DirectML" if (backend == "directml" and str(resolved_beh).lower().endswith(".onnx")) else "CPU"
                print(f"[INFO] Loading Behavior Model ({beh_tag}) from: {resolved_beh}")
                behavior_model = YOLO(resolved_beh, task='classify')
                if beh_tag == "DirectML":
                    try:
                        import numpy as _np
                        behavior_model.predict(source=_np.zeros((CLASSIFIER_IMGSZ, CLASSIFIER_IMGSZ, 3), dtype=_np.uint8), imgsz=CLASSIFIER_IMGSZ, verbose=False)
                    except Exception:
                        pass
                print("[INFO] Behavior Classification Model loaded successfully!")
            except Exception as e:
                print(f"[WARN] Could not load Behavior Model: {e}")

        # 3. Health Classifier Model
        hlth_path = get_model_path(HEALTH_MODELS)
        if hlth_path:
            try:
                resolved_hlth = resolve_onnx(hlth_path, imgsz=HEALTH_CLASSIFIER_IMGSZ) if model_format == "onnx" else hlth_path
                hlth_tag = "DirectML" if (backend == "directml" and str(resolved_hlth).lower().endswith(".onnx")) else "CPU"
                print(f"[INFO] Loading Health Classifier Model ({hlth_tag}) from: {resolved_hlth}")
                health_model = YOLO(resolved_hlth, task='classify')
                if hlth_tag == "DirectML":
                    try:
                        import numpy as _np
                        health_model.predict(source=_np.zeros((HEALTH_CLASSIFIER_IMGSZ, HEALTH_CLASSIFIER_IMGSZ, 3), dtype=_np.uint8), imgsz=HEALTH_CLASSIFIER_IMGSZ, verbose=False)
                    except Exception:
                        pass
                print("[INFO] Health Classifier Model loaded successfully!")
            except Exception as e:
                print(f"[WARN] Could not load Health Model: {e}")

        # Start asynchronous classification worker thread (0 latency impact on video)
        if behavior_model is not None or health_model is not None:
            c_thread = threading.Thread(
                target=classification_worker,
                args=(behavior_model, health_model, CLASSIFIER_IMGSZ, HEALTH_CLASSIFIER_IMGSZ),
                daemon=True
            )
            c_thread.start()
            print("[INFO] Background AI Health & Behavior Worker started on dedicated core.")

        # Route the BoT-SORT appearance (ReID) encoder to the requested device.
        reid_status = install_reid_device(REID_DEVICE)
        print(f"[INFO] ReID device: {reid_status}")

    # Initialize Threaded Camera Capture (external USB camera, index 1)
    cam = ThreadedCamera(EXTERNAL_CAMERA_INDEX)
    if not cam.isOpened():
        print("[ERROR] Cannot open any camera. Exiting camera loop.")
        return
    active_cam = cam
    cam.start()
    print("[INFO] Threaded camera reader started at 30 FPS target")

    # Decoupled preview publisher: the clean camera stream runs at the camera's
    # own frame rate regardless of how long inference takes.
    frame_buffer = FrameBuffer()
    stream_stop = threading.Event()
    publisher_thread = threading.Thread(
        target=stream_publisher,
        args=(cam, frame_buffer, stream_stop),
        daemon=True,
    )
    publisher_thread.start()
    print(
        f"[INFO] Clean stream publisher started at camera FPS "
        f"(detection capped at {DETECTION_MAX_RATE_HZ:.1f}/s, conf={DETECTION_CONF:.2f})"
    )

    # Human/face veto runs on its own thread at VETO_HZ against a downscaled copy.
    veto_stop = threading.Event()
    veto_thread = None
    if (VETO_HZ > 0) and (person_model is not None or face_detector is not None):
        veto_thread = threading.Thread(
            target=veto_worker,
            args=(frame_buffer, veto_stop, person_model, face_detector, person_device),
            daemon=True,
        )
        veto_thread.start()

    rate_gate = RateGate(DETECTION_MAX_RATE_HZ)
    # Keep tracks alive for ~1.5 seconds of wall-clock time so brief dropout doesn't flicker,
    # but panning the camera drops stale tracks promptly.
    max_missed_detections = max(3, int(round(1.5 * DETECTION_MAX_RATE_HZ)))
    consecutive_empty_frames = 0

    cached_display_items = []
    cached_person_boxes = []
    last_generation = 0
    prev_det_time = time.time()
    smooth_det_fps = 0.0
    _last_trackdbg_print = 0.0
    _prev_raw_id_set = set()
    _raw_id_switches = 0
    _person_check_counter = 0
    _gc_counter = 0

    while True:
        if server_stop_event.is_set():
            print("[SERVER] Stop requested via app. Shutting down gracefully...")
            break
        if server_paused.is_set():
            # Paused via app toggle: keep publishing frames but skip detection
            with frame_lock:
                latest_status["active"] = False
                latest_status["paused"] = True
                latest_status["detection_fps"] = 0.0
                latest_status["detections"] = []
            cached_display_items = []
            time.sleep(0.1)
            continue
        # High-FPS frame consumption: short wait bounds latency without stalling video
        wait = rate_gate.remaining()
        if wait > 0:
            time.sleep(min(wait, 0.015))
            continue

        frame, generation = frame_buffer.wait_for_newer(last_generation, timeout=0.5)
        if frame is None:
            continue
        last_generation = generation
        rate_gate.mark()
        _gc_counter += 1
        if _gc_counter % 100 == 0:
            import gc
            # Periodic cleanup to prevent inference creep over long monitoring
            track_crop_sig.clear()
            behavior_stats_cache.clear()
            behavior_baseline_cache.clear()
            gc.collect()

        # Handle simulation video loop rewind: reset all tracking and tracker state
        # so frame 0 starts fresh with Chickens #1, #2, #3 instead of incrementing IDs
        if getattr(cam, "was_rewound", False):
            cam.was_rewound = False
            reset_all_tracking_state()
            cached_display_items = []
            if hasattr(det_model, "predictor") and getattr(det_model.predictor, "trackers", None):
                for trk in det_model.predictor.trackers:
                    try:
                        trk.reset()
                    except Exception:
                        pass

        # Detection draws HUD boxes on its own copy; the preview stays clean.
        frame = frame.copy()
        h_frame, w_frame, _ = frame.shape

        curr_time = time.time()
        det_interval = max(1e-3, curr_time - prev_det_time)
        prev_det_time = curr_time
        dt = max(0.001, min(2.0, det_interval))
        inst_det_fps = min(1.0 / det_interval, DETECTION_MAX_RATE_HZ * 1.5)
        smooth_det_fps = (
            inst_det_fps if smooth_det_fps <= 0.0
            else 0.8 * smooth_det_fps + 0.2 * inst_det_fps
        )

        # Human / face veto comes from a dedicated thread running at VETO_HZ, so it
        # never delays a bounding box. Copy the shared lists (cheap) and use them.
        with veto_state_lock:
            person_boxes = list(veto_state.get("person_boxes", []))
            face_boxes = list(veto_state.get("face_boxes", []))

        display_items = cached_display_items
        if det_model is not None:
            active_raw_ids = []
            raw_boxes = []
            raw_confs = []
            raw_class_ids = []
            raw_seen = 0
            person_vetoed = 0
            size_dropped = 0
            no_slot_dropped = 0
            lowconf_dropped = 0
            frozen_dropped = 0
            unconfirmed_dropped = 0
            detection_error = None
            tracking_unavailable = False
            min_box_side = max(MIN_BOX_PX_FLOOR, int(round(MIN_BOX_FRACTION * w_frame)))

            try:
                tracker_cfg = TRACKER_YAML if os.path.exists(TRACKER_YAML) else "botsort.yaml"
                results = det_model.track(
                    source=frame,
                    persist=True,
                    tracker=tracker_cfg,
                    classes=chicken_classes,
                    conf=DETECTOR_CONF,  # Low: lets BoT-SORT's 2nd association stage keep fast/blurry/turned chickens
                    iou=0.45,  # Standard NMS IoU threshold: suppresses duplicate boxes on the same chicken
                    agnostic_nms=True,  # Suppress overlapping multi-class boxes on the same physical bird
                    imgsz=actual_det_imgsz,
                    max_det=min(MAX_TRACKED_CHICKENS, int(os.environ.get("POULTRYSENSE_MAX_DET", str(MAX_TRACKED_CHICKENS)))),
                    device=_track_device(exec_device, resolved_det),
                    verbose=False
                )[0]

                boxes = results.boxes
                det_boxes = 0 if boxes is None else len(boxes)
                tracked_boxes = 0
                if boxes is not None and len(boxes) > 0:
                    xyxys = boxes.xyxy.cpu().numpy()
                    confs = boxes.conf.cpu().numpy()
                    if boxes.id is not None:
                        ids = boxes.id.cpu().numpy()
                        tracked_boxes = len(ids)
                    else:
                        # No tracker IDs this frame: coast on cached boxes instead of
                        # inventing sequential IDs (which caused ID switching).
                        tracking_unavailable = True
                        ids = np.array([], dtype=int)
                    cls_ids = boxes.cls.cpu().numpy() if boxes.cls is not None else np.zeros(len(xyxys))

                    for box, conf, raw_id, c_id in zip(xyxys, confs, ids, cls_ids):
                        if int(c_id) not in chicken_classes:
                            continue
                        raw_seen += 1

                        # Human / face veto: reject boxes that are really a
                        # person or a face (see box_is_human).
                        if box_is_human(box, person_boxes, face_boxes):
                            person_vetoed += 1
                            continue

                        # Minimum Box Dimensions (detect small/distant chickens while rejecting single-pixel noise)
                        box_w = abs(box[2] - box[0])
                        box_h = abs(box[3] - box[1])
                        aspect = box_w / max(1.0, box_h)
                        if (box_w < 12 and box_h < 12) or max(box_w, box_h) < 18 or aspect < 0.20 or aspect > 5.0:
                            size_dropped += 1
                            continue

                        # Adaptive confidence gate with hysteresis:
                        # Existing confirmed chickens keep tracking down to 0.20 (covers turned-away poses, pecking, and motion blur).
                        # Brand new candidate tracks (potential new chicken) require full DETECTION_CONF (0.38).
                        r_id_int = int(raw_id)
                        cx_cand = (box[0] + box[2]) / 2.0
                        cy_cand = (box[1] + box[3]) / 2.0
                        is_existing_track = (
                            r_id_int in track_confirmed_raw_ids
                            or r_id_int in track_display_ids
                            or (
                                len(display_coasting_boxes) > 0
                                and any(
                                    np.hypot(cx_cand - c["cx"], cy_cand - c["cy"]) < 90.0
                                    for c in display_coasting_boxes.values()
                                    if c.get("missed", 0) > 0
                                )
                            )
                        )
                        effective_conf_thresh = 0.20 if is_existing_track else DETECTION_CONF
                        if float(conf) < effective_conf_thresh:
                            lowconf_dropped += 1
                            continue

                        # Comprehensive duplicate suppression on the exact same bird:
                        # Rejects sub-boxes, nested boxes, and double-detections on a single chicken.
                        is_dup = False
                        bArea = max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
                        min_dim = min(box[2] - box[0], box[3] - box[1])

                        for idx, existing_box in enumerate(raw_boxes):
                            if active_raw_ids[idx] == r_id_int and r_id_int > 0:
                                is_dup = True
                                break
                            xA = max(box[0], existing_box[0])
                            yA = max(box[1], existing_box[1])
                            xB = min(box[2], existing_box[2])
                            yB = min(box[3], existing_box[3])
                            interArea = max(0.0, xB - xA) * max(0.0, yB - yA)
                            if interArea <= 0.0:
                                continue

                            ebArea = max(1.0, (existing_box[2] - existing_box[0]) * (existing_box[3] - existing_box[1]))
                            unionArea = float(bArea + ebArea - interArea)
                            iou_val = interArea / unionArea
                            iomin_val = interArea / float(min(bArea, ebArea))

                            ecx = (existing_box[0] + existing_box[2]) / 2.0
                            ecy = (existing_box[1] + existing_box[3]) / 2.0
                            cent_dist = np.hypot(cx_cand - ecx, cy_cand - ecy)

                            # 1. Standard overlap duplicate (IoU > 0.48)
                            # 2. Nested box duplicate (one box is >= 60% inside the other)
                            # 3. Concentric duplicate (centers separated by < 35% of bird size with overlap > 0.30)
                            if iou_val > 0.48 or iomin_val > 0.50 or (cent_dist < (min_dim * 0.35) and iou_val > 0.30):
                                is_dup = True
                                # Keep the higher confidence detection
                                if float(conf) > raw_confs[idx]:
                                    raw_boxes[idx] = box
                                    raw_confs[idx] = float(conf)
                                    active_raw_ids[idx] = r_id_int
                                    raw_class_ids[idx] = int(c_id)
                                break

                        if is_dup:
                            continue

                        raw_boxes.append(box)
                        raw_confs.append(float(conf))
                        active_raw_ids.append(r_id_int)
                        raw_class_ids.append(int(c_id))
            except Exception as det_ex:
                detection_error = f"{type(det_ex).__name__}: {det_ex}"
                print(f"[DETECTION] Exception: {detection_error}")
                if "incompatible" in str(det_ex).lower() or "shape" in str(det_ex).lower():
                    print(f"[AI ENGINE] Shape mismatch detected; reloading native PyTorch detector {det_path}")
                    try:
                        det_model = YOLO(det_path, task='detect')
                        actual_det_imgsz = DETECTOR_IMGSZ
                    except Exception:
                        pass
                tracking_unavailable = True

            # Collect display items (both active detections and motion-extrapolated coasting tracks)
            display_items = []
            seen_display_ids = set()

            if tracking_unavailable:
                display_items = list(cached_display_items)
                seen_display_ids = {item["display_id"] for item in display_items if "display_id" in item}
            else:
                cleanup_stale_ids(active_raw_ids, max_missed=max_missed_detections)

            is_sim = getattr(cam, "is_video_file", False)

            confirmed_candidates = []
            for box, conf, raw_id, det_class_id in zip(raw_boxes, raw_confs, active_raw_ids, raw_class_ids):
                cx = (box[0] + box[2]) / 2.0
                cy = (box[1] + box[3]) / 2.0

                # Crop for visual biometric appearance profiling. Always sample when
                # this raw track is not yet resolved to a persistent Chicken ID.
                c_crop = None
                needs_initial_id = (
                    monitoring_service is not None
                    and AUTO_IDENTITY_ENABLED
                    and raw_id not in getattr(monitoring_service.identities, "_raw_bindings", {})
                )
                if monitoring_service is not None and (
                    needs_initial_id
                    or monitoring_service.should_sample_appearance(raw_id, timestamp=curr_time)
                ):
                    sliced = _crop_from_box(frame, box, min_side=32)
                    if sliced is not None:
                        c_crop = sliced.copy()

                # 1. Debounce & Spatial Re-ID Check
                # If this candidate is near an existing chicken, it inherits confirmed status immediately
                # so running/turning chickens NEVER lose their box for 1 second!
                is_spatial_reid = any(
                    np.hypot(cx - pos[0], cy - pos[1]) < 130.0
                    for pos in track_last_positions.values()
                )

                if raw_id not in track_confirmed_raw_ids and not is_sim:
                    if is_spatial_reid:
                        track_confirmed_raw_ids.add(raw_id)
                        track_hit_streaks[raw_id] = 2
                    else:
                        if _crop_is_frozen(frame, box, raw_id):
                            track_frozen_streaks[raw_id] += 1
                            if track_frozen_streaks[raw_id] >= CHURN_MAX_FROZEN:
                                frozen_dropped += 1
                                continue
                        else:
                            track_frozen_streaks[raw_id] = 0
                        track_hit_streaks[raw_id] = track_hit_streaks.get(raw_id, 0) + 1
                        required_hits = 2  # 2 consecutive hits (~150ms) to confirm a brand new chicken
                        if track_hit_streaks[raw_id] >= required_hits:
                            track_confirmed_raw_ids.add(raw_id)
                        else:
                            unconfirmed_dropped += 1
                            continue
                else:
                    track_hit_streaks[raw_id] = track_hit_streaks.get(raw_id, 0) + 1

                confirmed_candidates.append({
                    "box": box,
                    "conf": conf,
                    "raw_id": raw_id,
                    "hit_streak": track_hit_streaks.get(raw_id, 1),
                    "cx": cx,
                    "cy": cy,
                    "crop": c_crop,
                    # Color identity from the detector class (None for 1-class models).
                    # Its confidence is the box confidence so it can compete with
                    # a measured paint reading on equal terms.
                    "class_color": (
                        dict(chicken_color_classes[det_class_id], confidence=float(conf))
                        if det_class_id in chicken_color_classes else None
                    ),
                })

            # 2. Persistent Visual Identification & 1-to-1 Frame Assignment (auto-assigned colors)
            if AUTO_IDENTITY_ENABLED and monitoring_service is not None:
                # Back-paint colour is the stable physical identity. Feed the
                # per-track colour lock into frame resolution so a moving
                # chicken keeps the same Chicken ID and colour.
                for cand in confirmed_candidates:
                    # Measured back-paint wins; the fine-tuned detector class
                    # (red/blue) is the fallback while the paint is unreadable.
                    paint_match = track_locked_color.get(cand["raw_id"])
                    if paint_match is None and cand.get("crop") is not None:
                        paint_match = detect_track_color_vote(
                            cand["raw_id"], cand["crop"], curr_time
                        )
                    if paint_match is None:
                        paint_match = cand.get("class_color")
                    if isinstance(paint_match, dict):
                        cand["paint_color"] = paint_match.get("color")
                        cand["paint_confidence"] = float(
                            paint_match.get("confidence", 0.0) or 0.0
                        )
                id_resolutions = monitoring_service.resolve_frame_identities(
                    confirmed_candidates,
                    timestamp=curr_time,
                    allow_auto_register=True,
                    max_identities=MAX_TRACKED_CHICKENS,
                )
                for cand in confirmed_candidates:
                    raw_id = cand["raw_id"]
                    box = cand["box"]
                    conf = cand["conf"]
                    cx = cand["cx"]
                    cy = cand["cy"]
                    c_crop = cand["crop"]
                    res = id_resolutions.get(raw_id) or {}
                    chicken_num = res.get("chicken_number")

                    if chicken_num is not None and not res.get("uncertain", False):
                        display_id = int(chicken_num)
                        track_uncertain_display_ids.pop(raw_id, None)
                        # Enforce 1-to-1 raw_id -> display_id ownership
                        for other_raw, other_disp in list(track_display_ids.items()):
                            if other_raw != raw_id and other_disp == display_id:
                                track_display_ids.pop(other_raw, None)
                                track_missed_counts.pop(other_raw, None)
                        track_display_ids[raw_id] = display_id
                        track_missed_counts[raw_id] = 0
                        track_last_positions[raw_id] = (cx, cy, curr_time)
                        update_track_velocity(display_id, cx, cy, curr_time)
                        if display_id not in track_first_seen and not restore_immobility(display_id, curr_time):
                            track_first_seen[display_id] = curr_time
                            track_stationary_duration[display_id] = 0.0
                    else:
                        # Uncertain identity: assign ephemeral slot >= 101 so registered Chicken #N is never overwritten
                        display_id = track_uncertain_display_ids.get(raw_id)
                        if display_id is None:
                            used_unc = set(track_uncertain_display_ids.values()) | seen_display_ids
                            cand_slot = 101
                            while cand_slot in used_unc:
                                cand_slot += 1
                            display_id = cand_slot
                            track_uncertain_display_ids[raw_id] = display_id
                        track_last_positions[raw_id] = (cx, cy, curr_time)
                        update_track_velocity(display_id, cx, cy, curr_time)
                        if display_id not in track_first_seen and not restore_immobility(display_id, curr_time):
                            track_first_seen[display_id] = curr_time
                            track_stationary_duration[display_id] = 0.0

                    seen_display_ids.add(display_id)
                    display_coasting_boxes[display_id] = {
                        "box": box,
                        "conf": conf,
                        "missed": 0,
                        "hits": track_hit_streaks.get(raw_id, 1),
                        "cx": cx,
                        "cy": cy,
                        "raw_id": raw_id,
                        "identity_meta": res,
                    }
                    display_items.append(make_display_item(
                        display_id, box, conf, raw_id, cx, cy,
                        crop=c_crop, is_coasting=False, color_match=None, identity_meta=res,
                    ))
            else:
                frame_paint_matches = resolve_frame_paint_assignments(confirmed_candidates, frame, curr_time)
                for cand in confirmed_candidates:
                    if len(seen_display_ids) >= MAX_TRACKED_CHICKENS:
                        no_slot_dropped += 1
                        continue
                    raw_id = cand["raw_id"]
                    box = cand["box"]
                    conf = cand["conf"]
                    cx = cand["cx"]
                    cy = cand["cy"]
                    c_crop = cand["crop"]
                    paint_match = frame_paint_matches.get(raw_id)

                    # When scan/detection sees a brand-new track, wait briefly for back-color
                    # voting to confirm its paint color before committing an ID slot (#10 unpainted).
                    has_nearby_missed = any(
                        track_missed_counts.get(r_id, 0) > 0
                        and np.hypot(cx - pos[0], cy - pos[1]) < 160.0
                        for r_id, pos in track_last_positions.items()
                    ) or any(
                        np.hypot(cx - info["cx"], cy - info["cy"]) < 160.0
                        for info in inactive_tracks.values()
                    )
                    if (
                        not is_sim
                        and raw_id not in track_display_ids
                        and paint_match is None
                        and not has_nearby_missed
                        and track_hit_streaks.get(raw_id, 0) < COLOR_CONFIRM_WAIT_FRAMES
                    ):
                        unconfirmed_dropped += 1
                        continue

                    display_id = assign_display_id(
                        raw_id,
                        cx=cx,
                        cy=cy,
                        box=box,
                        crop=c_crop,
                        color_match=paint_match,
                    )
                    if display_id is None:
                        no_slot_dropped += 1
                        continue

                    if paint_match is None and display_id in display_locked_color:
                        paint_match = display_locked_color.get(display_id)

                    # 3. Box tracking: register confirmed box
                    seen_display_ids.add(display_id)
                    display_coasting_boxes[display_id] = {
                        "box": box,
                        "conf": conf,
                        "missed": 0,
                        "hits": track_hit_streaks.get(raw_id, 1),
                        "cx": cx,
                        "cy": cy,
                        "raw_id": raw_id
                    }
                    display_items.append(make_display_item(
                        display_id, box, conf, raw_id, cx, cy,
                        crop=c_crop, is_coasting=False, color_match=paint_match
                    ))

            # Anti-blink motion coasting: hold confirmed tracks for up to COAST_MAX_FRAMES missed frames
            flock_limit = MAX_TRACKED_CHICKENS
            if getattr(cam, "is_video_file", False) and "POULTRYSENSE_MAX_TRACKED_CHICKENS" not in os.environ:
                flock_limit = 3

            if not tracking_unavailable:
                if len(seen_display_ids) < flock_limit and COAST_MAX_FRAMES > 0:
                    for disp_id in list(display_coasting_boxes.keys()):
                        if disp_id not in seen_display_ids:
                            c_info = display_coasting_boxes[disp_id]
                            # Only coast established chickens (seen for >= 3 hits) so short noise blips never coast
                            if c_info.get("hits", 0) < 3:
                                del display_coasting_boxes[disp_id]
                                continue
                            c_info["missed"] += 1
                            if c_info["missed"] <= COAST_MAX_FRAMES:
                                # Occlusion recovery: allow crossing/occluded chickens to smoothly coast!
                                # Only suppress ghost coasting if an active detection has IoU > 0.80 with the coasting box
                                is_absorbed = False
                                c_box = c_info["box"]
                                for item in display_items:
                                    if not item.get("is_coasting", False):
                                        ib = item["box"]
                                        xA = max(c_box[0], ib[0])
                                        yA = max(c_box[1], ib[1])
                                        xB = min(c_box[2], ib[2])
                                        yB = min(c_box[3], ib[3])
                                        interArea = max(0.0, xB - xA) * max(0.0, yB - yA)
                                        cArea = max(1.0, (c_box[2] - c_box[0]) * (c_box[3] - c_box[1]))
                                        ibArea = max(1.0, (ib[2] - ib[0]) * (ib[3] - ib[1]))
                                        iou_val = interArea / float(cArea + ibArea - interArea)
                                        iomin_val = interArea / float(min(cArea, ibArea))
                                        if iou_val > 0.45 or iomin_val > 0.55:
                                            is_absorbed = True
                                            break
                                if is_absorbed:
                                    del display_coasting_boxes[disp_id]
                                    continue

                                vx, vy = track_velocities.get(disp_id, (0.0, 0.0))
                                # Extrapolate box position along running velocity vector
                                shift_x = float(vx * dt)
                                shift_y = float(vy * dt)
                                old_box = c_info["box"]
                                new_box = np.array([
                                    max(0.0, float(old_box[0] + shift_x)),
                                    max(0.0, float(old_box[1] + shift_y)),
                                    min(float(w_frame), float(old_box[2] + shift_x)),
                                    min(float(h_frame), float(old_box[3] + shift_y))
                                ], dtype=np.float32)

                                c_info["box"] = new_box
                                c_info["cx"] += shift_x
                                c_info["cy"] += shift_y
                                display_items.append(make_display_item(
                                    disp_id, c_info["box"], c_info["conf"],
                                    c_info["raw_id"], c_info["cx"], c_info["cy"],
                                    crop=None, is_coasting=True,
                                    identity_meta=c_info.get("identity_meta"),
                                ))
                            else:
                                del display_coasting_boxes[disp_id]
                elif len(seen_display_ids) >= flock_limit:
                    # All flock members are actively visible; clear any leftover coasting boxes
                    # so no phantom/stuck boxes can linger
                    for disp_id in list(display_coasting_boxes.keys()):
                        if disp_id not in seen_display_ids:
                            del display_coasting_boxes[disp_id]

            cap_limit = (
                min(MAX_TRACKED_CHICKENS, MAX_DISPLAY_BOXES)
                if MAX_DISPLAY_BOXES > 0
                else MAX_TRACKED_CHICKENS
            )
            if len(display_items) > cap_limit:
                display_items.sort(key=lambda it: (0 if it.get("is_coasting") else 1, float(it.get("conf", 0.0))), reverse=True)
                display_items = display_items[:cap_limit]
            cached_display_items = display_items

            if DEBUG_TRACK:
                _new_raw_id_set = set(active_raw_ids)
                if _new_raw_id_set != _prev_raw_id_set:
                    _raw_id_switches += 1
                _prev_raw_id_set = _new_raw_id_set
                if curr_time - _last_trackdbg_print >= 1.0:
                    _last_trackdbg_print = curr_time
                    print(
                        f"[TRACKDBG] det={det_boxes} tracked={tracked_boxes} "
                        f"raw={raw_seen} veto={person_vetoed} "
                        f"size={size_dropped} noslot={no_slot_dropped} "
                        f"lowconf={lowconf_dropped} frozen={frozen_dropped} "
                        f"unconf={unconfirmed_dropped} shown={len(display_items)} "
                        f"id_switches/s={_raw_id_switches} "
                        f"raw_ids={active_raw_ids} "
                        f"disp_ids={[d['display_id'] for d in display_items]}"
                    )
                    _raw_id_switches = 0

        detection_list = []
        healthy_count = 0
        warning_count = 0
        unhealthy_count = 0
        isolated_count = 0
        observing_count = 0

        # Body-size-normalized spatial grouping & isolation (cKDTree + connected_components)
        from pipeline.social_grouping import compute_flock_grouping
        grouping_info = compute_flock_grouping(display_items, frame_width=w_frame)
        isolated_flags = [g["is_alone"] for g in grouping_info]
        isolated_count = sum(1 for flag in isolated_flags if flag)

        # 2. Process each detected chicken with High-FPS throttled classification
        classified_this_frame = 0
        for idx, item in enumerate(display_items):
            display_id = item["display_id"]
            box = item["box"]
            conf = item["conf"]
            raw_id = item["raw_id"]
            cx = item["cx"]
            cy = item["cy"]
            is_coasting = item["is_coasting"]
            # Own crop only. Never fall back to another bird's sampled crop.
            item_crop = item.get("crop")
            identity_meta = item.get("identity_meta") if isinstance(item.get("identity_meta"), dict) else None
            is_uncertain_id = bool(identity_meta.get("uncertain", False)) if identity_meta else False
            assigned_color_name = identity_meta.get("assigned_color_name") if identity_meta else None
            assigned_color_hex = identity_meta.get("assigned_color_hex") if identity_meta else None
            visual_chars = (identity_meta.get("visual_characteristics") or {}) if identity_meta else {}
            visual_summary = visual_chars.get("summary", "") if isinstance(visual_chars, dict) else ""

            if AUTO_IDENTITY_ENABLED and identity_meta is not None:
                paint_color_name = identity_meta.get("color_tag")
                paint_color_conf = float(identity_meta.get("confidence", 0.0) or 0.0)
                reid_source = identity_meta.get("decision", "auto_visual")
            else:
                item_color_match = item.get("color_match") or display_locked_color.get(display_id)
                paint_color_name = (
                    item_color_match.get("color")
                    if isinstance(item_color_match, dict)
                    else ("unpainted" if display_id == 10 else None)
                )
                paint_color_conf = (
                    float(item_color_match.get("confidence", 0.0) or 0.0)
                    if isinstance(item_color_match, dict)
                    else 0.0
                )
                reid_source = (
                    "color_paint"
                    if isinstance(item_color_match, dict)
                    else ("unpainted_slot" if display_id == 10 else "tracker")
                )
                if paint_color_name:
                    try:
                        from monitoring.color_tag import DEFAULT_COLOR_SPECS, UNPAINTED_COLOR_KEY
                        if paint_color_name == UNPAINTED_COLOR_KEY:
                            assigned_color_name = "Unpainted"
                            assigned_color_hex = "#64748B"
                        elif paint_color_name in DEFAULT_COLOR_SPECS:
                            spec = DEFAULT_COLOR_SPECS[paint_color_name]
                            assigned_color_name = spec.get("display_name", paint_color_name.title())
                            assigned_color_hex = spec.get("hex", "#10B981")
                    except Exception:
                        pass
            is_isolated = isolated_flags[idx]
            group_size = grouping_info[idx]["group_size"]
            nearest_neighbor_dist = grouping_info[idx]["nearest_neighbor_dist"]

            x1, y1, x2, y2 = map(int, box)
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(w_frame, x2), min(h_frame, y2)

            # Motion Calculation (centroid tracking per chicken ID). Detection runs
            # at 2-3 Hz, so normalise displacement to the old 30 FPS units that
            # the behaviour thresholds below were tuned for.
            hist = track_histories[display_id]
            if is_coasting:
                motion = 0.0
            else:
                motion = 0.0
                last_hist_t = track_last_hist_time.get(display_id)
                motion_dt = dt if last_hist_t is None else max(1e-3, min(2.0, curr_time - last_hist_t))
                if len(hist) > 0:
                    prev_c = hist[-1]
                    delta_px = float(np.hypot(cx - prev_c[0], cy - prev_c[1]))
                    motion = normalize_motion(delta_px, motion_dt)
                hist.append((int(cx), int(cy)))
                track_last_hist_time[display_id] = curr_time

            # Record rolling temporal motion history
            track_motion_windows[display_id].append(motion)

            # Track continuous stationary duration (tolerant of minor detector jitter/head turns).
            # Fast motion only decays the clock here; the full reset happens below only
            # after SUSTAINED locomotion, so one noisy frame cannot erase hours of
            # immobility evidence for an injured bird.
            if motion < 2.2:
                track_stationary_duration[display_id] = track_stationary_duration.get(display_id, 0.0) + dt
            elif motion >= 4.5:
                track_stationary_duration[display_id] = max(0.0, track_stationary_duration.get(display_id, 0.0) - (dt * 1.5))
            else:
                track_stationary_duration[display_id] = max(0.0, track_stationary_duration.get(display_id, 0.0) - (dt * 0.5))

            first_seen = track_first_seen.get(display_id, curr_time)
            elapsed_obs = curr_time - first_seen
            stationary_sec = track_stationary_duration.get(display_id, 0.0)

            # Crop for Behavior & Health Classification
            crop = frame[y1:y2, x1:x2]

            # Read non-blocking classification from background worker thread (0ms latency on video!)
            with classification_lock:
                cached = track_classifications.get(display_id)
                if cached:
                    behavior_label = cached.get("behavior", "stand")
                    behavior_time = cached.get("behavior_time", cached.get("time", 0))
                    health_time = cached.get("health_time", 0)
                    unhealthy_prob = (
                        cached.get("unhealthy_prob", 0.0)
                        if curr_time - health_time <= HEALTH_CLASSIFICATION_MAX_AGE_SEC
                        else 0.0
                    )
                else:
                    behavior_label = "stand"
                    unhealthy_prob = 0.0
                    behavior_time = 0
                    health_time = 0

            # Resting/lying is a normal behaviour, never pathology on its own.
            # It is used by the monitoring logic to avoid treating a relaxed
            # bird as a health anomaly; it does not change detection/tracking.
            resting_posture = behavior_label in (
                "rest", "recumbent", "sleep", "resting", "sleeping"
            )

            # Queue crop to background worker if expired without blocking video stream.
            run_behavior = (curr_time - behavior_time >= CLASSIFIER_INTERVAL_SEC)
            run_health = (curr_time - health_time >= HEALTH_CLASSIFIER_INTERVAL_SEC)
            if not is_coasting and (run_behavior or run_health) and crop is not None and crop.size > 0 and crop.shape[0] >= 24 and crop.shape[1] >= 24:
                try:
                    classification_queue.put_nowait((display_id, crop.copy(), run_behavior, run_health))
                except queue.Full:
                    try:
                        classification_queue.get_nowait()
                    except Exception:
                        pass
                    try:
                        classification_queue.put_nowait((display_id, crop.copy(), run_behavior, run_health))
                    except Exception:
                        pass
                except Exception:
                    pass

            # Temporal Behavior Smoothing with Biological Posture & Locomotion Gating
            vx, vy = track_velocities.get(display_id, (0.0, 0.0))
            centroid_speed = float(np.hypot(vx, vy))
            aspect_ratio = float(box_w / max(1.0, box_h))
            cx = int((x1 + x2) / 2)
            cy = int((y1 + y2) / 2)

            if display_id not in track_behavior_smoothers:
                track_behavior_smoothers[display_id] = TemporalBehaviorFilter(window_sec=2.0)

            behavior_label = track_behavior_smoothers[display_id].update(
                raw_beh=behavior_label,
                speed=centroid_speed,
                aspect_ratio=aspect_ratio,
                stationary_sec=stationary_sec,
                curr_time=curr_time,
                motion=motion,
                top_y=y1,
                cy=cy,
                cx=cx,
                box_h=box_h
            )
            try:
                from pipeline.zones import check_zone_overlap, estimate_chicken_head_point, load_zones
                active_zones = load_zones()
                if active_zones:
                    head_xy = estimate_chicken_head_point(crop, (x1, y1, x2, y2))
                    zone_beh = check_zone_overlap(
                        (x1, y1, x2, y2),
                        frame.shape[1],
                        frame.shape[0],
                        active_zones,
                        head_xy=head_xy,
                    )
                    if zone_beh:
                        behavior_label = zone_beh
            except Exception:
                pass

            # Locomotion Recovery: only SUSTAINED locomotion clears the stationary
            # clock. A single misclassified frame (e.g. one "walk" on a resting or
            # injured chicken) must not erase a long immobility record that feeds
            # the 20-minute prolonged-immobility check.
            is_active_locomotion = (
                behavior_label in ("walk", "peck", "Eating", "Drinking") or motion >= 4.5
            )
            if is_active_locomotion:
                track_locomotion_duration[display_id] = track_locomotion_duration.get(display_id, 0.0) + dt
            else:
                track_locomotion_duration[display_id] = 0.0

            if track_locomotion_duration.get(display_id, 0.0) >= LOCOMOTION_RESET_SEC:
                track_stationary_duration[display_id] = 0.0
                stationary_sec = 0.0
                if display_id in gemini_escalator.verdicts:
                    old_v = gemini_escalator.verdicts[display_id]
                    if old_v.get("tier") in ("Suspicious", "High Concern"):
                        print(f"[AI Vision] Chicken #{display_id} resumed active locomotion ({behavior_label}) for {LOCOMOTION_RESET_SEC:.0f}s+ — resetting alert to Normal.")
                        gemini_escalator.verdicts.pop(display_id, None)
                        gemini_escalator.active_alerts.pop(display_id, None)

            # Re-evaluate resting_posture AFTER TemporalBehaviorFilter + zone checks so resting
            # detections properly benefit from resting posture thresholds and never show recumbent.
            if (behavior_label or "").lower() == "recumbent":
                behavior_label = "rest"
            resting_posture = (behavior_label or "").lower() in (
                "rest", "sleep", "resting", "sleeping"
            )

            # 1. Sample behavior history at 2 Hz. Recomputing a 180-second
            # history on every detection tick is expensive and adds no useful
            # signal for a farm-health alert.
            cx = int((x1 + x2) / 2)
            cy = int((y1 + y2) / 2)
            last_sample_time = behavior_history_sample_times.get(display_id, 0.0)
            if curr_time - last_sample_time >= BEHAVIOR_HISTORY_SAMPLE_SEC:
                behavior_history.record(display_id, curr_time, behavior_label, motion, is_isolated, (cx, cy))
                behavior_history_sample_times[display_id] = curr_time
                behavior_stats_cache[display_id] = behavior_history.get_stats(display_id, curr_time)
                behavior_baseline_cache[display_id] = behavior_history.get_baseline(display_id)

            stats = behavior_stats_cache.get(display_id)
            if stats is None:
                behavior_history.record(display_id, curr_time, behavior_label, motion, is_isolated, (cx, cy))
                behavior_history_sample_times[display_id] = curr_time
                stats = behavior_history.get_stats(display_id, curr_time)
                behavior_stats_cache[display_id] = stats
                behavior_baseline_cache[display_id] = behavior_history.get_baseline(display_id)
            baseline = behavior_baseline_cache.get(display_id, behavior_history.get_baseline(display_id))

            # 2. Calibration vs 5-Component Weighted Anomaly Evaluation
            anomaly_info = {}
            live_baseline_anomaly = False
            live_baseline_summary = ""
            # Live anomaly tiers may be scoped to specific chicken slots (the blue
            # test subject). Other chickens keep baseline-only evaluation.
            live_alerts_here = ALLOW_LIVE_SHORT_TERM_ALERTS or (
                bool(ANOMALY_SLOTS) and int(display_id) in ANOMALY_SLOTS
            )
            if not evaluation_window_open(elapsed_obs, unhealthy_prob, is_sim=is_sim):
                health_label = "Observing"
                anomaly_score = 0
                anomaly_tier = "Normal"
                gemini_summary = ""
                gemini_verified = False
                health_detail = f"Checking health... {elapsed_obs:.0f}/{OBSERVATION_WINDOW:.0f}s"
                color = (
                    (0, 191, 255) if is_uncertain_id
                    else (_hex_to_bgr(assigned_color_hex) if assigned_color_hex else get_id_color(display_id))
                )
                healthy_count += 1
            else:
                # 3. Compute 5-Component Weighted Anomaly Score (throttled to every 2s)
                now_anom = time.time()
                # Primary reference: this chicken's own multi-day baseline.
                # Fixed stationary durations are supporting context only.
                live_baseline = {}
                baseline_trusted = False
                live_identity_id = (
                    (identity_meta.get("identity_id") if isinstance(identity_meta, dict) else None)
                    or (f"color_{paint_color_name}" if paint_color_name else None)
                )
                if not live_identity_id and monitoring_service is not None:
                    live_identity_id = monitoring_service.identities._bindings.get(int(display_id))
                if monitoring_service is not None and live_identity_id:
                    try:
                        live_baseline = monitoring_service.get_live_baseline(live_identity_id)
                        baseline_trusted = bool(live_baseline.get("trusted", False))
                    except Exception:
                        live_baseline = {}
                        baseline_trusted = False

                if not baseline_trusted and isinstance(_scan_state.get("prev_baseline"), dict):
                    pb = _scan_state["prev_baseline"]
                    if int(pb.get("days_count", 0) or 0) >= 1:
                        live_baseline = {
                            "trusted": True,
                            "clean_days": int(pb.get("days_count", 1) or 1),
                            "consecutive_days": int(pb.get("days_count", 1) or 1),
                            "required_days": 1,
                            "aggregate": {
                                "walk": float(pb.get("walk_pct", 0.0) or 0.0),
                                "peck": float(pb.get("peck_pct", 0.0) or 0.0),
                                "rest": float(pb.get("rest_pct", 0.0) or 0.0),
                                "stand": float(pb.get("stand_pct", 0.0) or 0.0),
                                "recumbent": float(pb.get("recumbent_pct", 0.0) or 0.0),
                                "rest_lying_pct": float(pb.get("rest_pct", 0.0) or 0.0) + float(pb.get("recumbent_pct", 0.0) or 0.0),
                                "avg_motion": float(pb.get("avg_motion", 0.0) or 0.0),
                            },
                            "last_day": {},
                            "last_day_comparison": {},
                        }
                        baseline_trusted = True

                live_baseline_anomaly = False
                live_baseline_summary = ""
                if not live_alerts_here:
                    # Never raise Needs Attention or Critical in short live time slices.
                    # Continuously record behavior into the day accumulator and evaluate
                    # health anomalies from completed monitoring days vs learned baselines.
                    consec_days = int(live_baseline.get("consecutive_days", live_baseline.get("clean_days", 0)) or 0)
                    req_days = int(live_baseline.get("required_days", 1) or 1)
                    anomaly_score = 0
                    anomaly_tier = "Normal"
                    if baseline_trusted:
                        health_label = "Healthy"
                        health_detail = f"Baseline Ready ({consec_days}d) • Recording {behavior_label}"
                        cls_state = "Healthy"
                        basis_state = "baseline_consistent"
                    else:
                        health_label = "Learning Baseline"
                        health_detail = f"Learning Baseline ({consec_days}/{req_days}d) • Recording {behavior_label}"
                        cls_state = "Establishing"
                        basis_state = "establishing"
                    color = (
                        (0, 191, 255) if is_uncertain_id
                        else (_hex_to_bgr(assigned_color_hex) if assigned_color_hex else get_id_color(display_id))
                    )
                    healthy_count += 1
                    anomaly_info = {
                        "anomaly_score": 0,
                        "anomaly_tier": "Normal",
                        "classification": cls_state,
                        "anomaly_basis": basis_state,
                        "baseline_trusted": baseline_trusted,
                        "deviations": [],
                        "explanation": health_detail,
                    }
                    gemini_summary = ""
                    gemini_verified = False
                    gemini_severity = "Low"
                else:
                    if display_id not in anomaly_cache or (now_anom - anomaly_cache_time.get(display_id, 0.0)) >= 2.0:
                        anomaly_info = anomaly_engine.compute_anomaly(
                            stats=stats,
                            baseline=baseline,
                            unhealthy_prob=unhealthy_prob,
                            is_isolated=is_isolated,
                            stationary_sec=stationary_sec,
                            behavior_label=behavior_label,
                            individual_baseline=live_baseline.get("aggregate") or None,
                            baseline_trusted=baseline_trusted,
                            last_day_baseline=live_baseline.get("last_day") or None,
                        )
                        anomaly_cache[display_id] = anomaly_info
                        anomaly_cache_time[display_id] = now_anom
                    else:
                        anomaly_info = anomaly_cache[display_id]
                    anomaly_score = anomaly_info["anomaly_score"]
                    anomaly_tier = anomaly_info["anomaly_tier"]

                    # 4. Map to 4-tier decision hierarchy (LOCAL PRELIMINARY — Gemini overrides below)
                    if anomaly_tier == "Normal":
                        health_label = "Healthy"
                        if behavior_label == "walk":
                            health_detail = "Normal Locomotion (Gait Score 0-1)"
                        elif behavior_label == "peck":
                            health_detail = "Active Foraging Behavior"
                        elif behavior_label in ("rest", "sleep", "recumbent", "resting", "sleeping") or stationary_sec >= 15.0:
                            health_detail = f"Normal Resting / Sleeping ({stationary_sec:.0f}s)"
                        elif behavior_label == "stand":
                            health_detail = "Normal Standing Posture"
                        else:
                            health_detail = "Adequate Movement Detected"
                        color = (
                            (0, 191, 255) if is_uncertain_id
                            else (_hex_to_bgr(assigned_color_hex) if assigned_color_hex else get_id_color(display_id))
                        )
                        healthy_count += 1
                    elif anomaly_tier == "Monitor":
                        health_label = "Monitor"
                        if resting_posture:
                            health_detail = f"Resting / Low Activity ({stationary_sec:.0f}s)"
                        elif behavior_label == "stand":
                            health_detail = f"Standing Upright ({stationary_sec:.0f}s)"
                        elif is_isolated:
                            health_detail = "Flock Edge / Moderate Separation"
                        elif stationary_sec >= 25.0:
                            health_detail = f"Extended Resting Pause ({stationary_sec:.0f}s)"
                        else:
                            health_detail = "Mild Activity Deviation"
                        color = (0, 215, 255)  # Amber-Yellow
                        observing_count += 1
                    elif anomaly_tier == "Suspicious":
                        health_label = "Needs Attention"
                        if resting_posture:
                            health_detail = f"Resting / Low Activity ({int(unhealthy_prob * 100)}% visual severity)"
                        elif behavior_label == "stand":
                            health_detail = f"Stationary Standing ({stationary_sec:.0f}s)"
                        elif is_isolated and stats["isolation_pct"] >= 50.0:
                            health_detail = "Persistent Isolation & Inactivity"
                        elif stationary_sec >= 45.0:
                            health_detail = f"Prolonged Immobility ({stationary_sec:.0f}s)"
                        else:
                            health_detail = f"Suspicious Activity ({anomaly_score}%)"
                        color = (0, 140, 255)  # Bright Amber-Orange
                        warning_count += 1
                    else:  # High Concern (>= 80)
                        health_label = "High Concern"
                        if resting_posture:
                            health_detail = f"Resting on Ground ({int(unhealthy_prob * 100)}%)"
                        elif behavior_label == "stand":
                            health_detail = f"Immobile Standing ({stationary_sec:.0f}s)"
                        else:
                            health_detail = f"Severe Lethargy Marker ({stationary_sec:.0f}s immobile)"
                        # Prior to Gemini confirmation, hold at Amber-Orange (Suspicious/Evaluating) instead of Red
                        color = (0, 140, 255)  # Bright Amber-Orange
                        unhealthy_count += 1

                    # Explain the evidence. The individual baseline deviation, not a
                    # fixed duration, is what makes a bird's badge meaningful.
                    if anomaly_info.get("deviations"):
                        health_detail = anomaly_info.get("explanation", health_detail)
                    elif not anomaly_info.get("baseline_trusted", False):
                        progress_days = int(live_baseline.get("consecutive_days", 0) or 0)
                        required_days = int(live_baseline.get("required_days", 1) or 1)
                        health_detail = (
                            f"Learning baseline ({progress_days}/{required_days}); {health_detail}"
                        )

                    # 5. Multimodal abnormal-behavior and sensor-stress analysis with Gemini.
                    abnormal_triggers = []
                    baseline_deviations = list(anomaly_info.get("deviations") or [])
                    posture_sub = float(anomaly_info.get("sub_scores", {}).get("posture", 0.0) or 0.0)
                    visual_threshold = 0.92 if resting_posture else 0.80
                    visual_sub_threshold = 90.0 if resting_posture else 75.0
                    has_visual_evidence = bool(
                        unhealthy_prob >= visual_threshold
                        or posture_sub >= visual_sub_threshold
                    )
                    has_baseline_evidence = bool(baseline_deviations) and bool(
                        anomaly_info.get("baseline_trusted", False)
                    )
                    has_isolation_evidence = (
                        is_isolated
                        and stats.get("isolation_pct", 0.0) >= 40.0
                        and elapsed_obs >= OBSERVATION_WINDOW
                    )
                    curr_t_check, _, _ = get_current_climate()
                    has_thermal_evidence = bool(
                        curr_t_check is not None
                        and (curr_t_check > 30.0 or curr_t_check < 18.0)
                        and (stationary_sec >= GEMINI_TRIGGER_STATIONARY_SEC or motion < 1.6)
                    )
                    primary_evidence = bool(
                        has_visual_evidence
                        or has_baseline_evidence
                        or has_isolation_evidence
                        or has_thermal_evidence
                    )

                    if baseline_deviations:
                        abnormal_triggers.append(
                            "Individual baseline deviation: " + "; ".join(baseline_deviations)
                        )
                    if resting_posture and has_visual_evidence:
                        abnormal_triggers.append(
                            f"Resting posture with high visual anomaly score ({unhealthy_prob:.2f})"
                        )
                    elif has_visual_evidence:
                        abnormal_triggers.append(f"Visual posture/plumage anomaly ({unhealthy_prob:.2f})")

                    if has_isolation_evidence:
                        abnormal_triggers.append(f"Spatial isolation away from flock ({stats.get('isolation_pct', 0):.0f}%)")

                    if has_thermal_evidence:
                        if curr_t_check > 30.0:
                            abnormal_triggers.append(
                                f"Heat stress condition ({curr_t_check:.1f}°C > 30°C with reduced activity)"
                            )
                        else:
                            abnormal_triggers.append(
                                f"Cold stress condition ({curr_t_check:.1f}°C < 18°C with huddled inactivity)"
                            )

                    if (anomaly_tier in ("Suspicious", "High Concern") or anomaly_score >= 65) and primary_evidence:
                        abnormal_triggers.append(f"High anomaly score ({anomaly_tier} {anomaly_score}%)")

                    if primary_evidence and stationary_sec >= GEMINI_TRIGGER_STATIONARY_SEC:
                        abnormal_triggers.append(
                            f"Stationary duration ({stationary_sec:.0f}s) is supporting context only"
                        )

                    high_risk = unhealthy_prob >= EARLY_HIGH_RISK_UNHEALTHY_PROB
                    obs_threshold = 4.0 if is_sim else (
                        EARLY_HIGH_RISK_OBS_WINDOW if high_risk else OBSERVATION_WINDOW
                    )
                    stat_trigger_sec = 4.0 if is_sim else (
                        EARLY_HIGH_RISK_OBS_WINDOW if high_risk else GEMINI_TRIGGER_STATIONARY_SEC
                    )
                    daytime_threshold = 12.0 if is_sim else DAYTIME_RECUMBENT_THRESHOLD_SEC

                    is_sustained_recumbency = (
                        resting_posture
                        and (stationary_sec >= stat_trigger_sec or stationary_sec >= (4.0 if is_sim else 15.0))
                        and elapsed_obs >= obs_threshold
                        and (has_visual_evidence or has_baseline_evidence)
                    )
                    is_prolonged_immobility = (
                        stationary_sec >= daytime_threshold
                        and elapsed_obs >= obs_threshold
                        and (primary_evidence or stationary_sec >= 1200.0)
                    )
                    is_sustained_anomaly = (
                        (anomaly_tier in ("Suspicious", "High Concern") or anomaly_score >= 65)
                        and elapsed_obs >= obs_threshold
                        and primary_evidence
                    )

                    is_abnormal_flagged = (
                        is_sustained_recumbency
                        or is_prolonged_immobility
                        or is_sustained_anomaly
                    )

                    if is_abnormal_flagged and crop.size > 0 and crop.shape[0] >= 20 and crop.shape[1] >= 20:
                        snapshot_file = os.path.join(SCRIPT_DIR, "flagged_chicken.jpg")

                        try:
                            if is_track_cooldown_active(display_id, curr_time):
                                if curr_time - _last_cooldown_log_time >= 30.0:
                                    _last_cooldown_log_time = curr_time
                                    rem = int(get_track_cooldown_remaining(display_id, curr_time))
                                    print(f"[COOLDOWN] Chicken #{display_id} cooling down ({rem}s remaining / {GLOBAL_ALERT_COOLDOWN_SEC:.0f}s). Skipping Gemini query.")
                            elif is_global_cooldown_active(curr_time):
                                pass
                            else:
                                gemini_escalator.request_verdict_async(
                                    track_id=display_id,
                                    stats=stats,
                                    baseline=baseline,
                                    anomaly_info=anomaly_info,
                                    crop=crop,
                                    curr_time=curr_time,
                                    is_isolated=is_isolated,
                                    stationary_sec=stationary_sec,
                                    snapshot_path=snapshot_file,
                                    abnormal_flags=abnormal_triggers,
                                    behavior_label=behavior_label
                                )
                        except Exception as ex_cd:
                            print(f"[COOLDOWN] Warning during alert cooldown check: {ex_cd}")

                    # 6. GEMINI VERDICT OVERRIDE — Gemini is the definitive authority.
                    gemini_verdict = gemini_escalator.get_verdict(display_id)
                    gemini_summary = ""
                    gemini_verified = False
                    gemini_severity = "Low"

                    is_condition_collapsed = bool(
                        (not resting_posture and unhealthy_prob >= 0.90)
                        or has_baseline_evidence
                    )
                    if gemini_verdict and gemini_verdict.get("tier") == "Normal" and is_condition_collapsed:
                        gemini_escalator.verdicts.pop(display_id, None)
                        gemini_verdict = None
                        with _global_cooldown_lock:
                            _last_alert_timestamp_by_id.pop(display_id, None)

                    if gemini_verdict and gemini_verdict.get("gemini_evaluated", False):
                        gemini_verified = True
                        gemini_tier = gemini_verdict["tier"]
                        gemini_label = gemini_verdict["label"]
                        gemini_severity = gemini_verdict.get("severity", "Low")
                        gemini_reason = gemini_verdict["reason"]
                        gemini_summary = f"Gemini: {gemini_reason}"

                        if anomaly_tier == "Normal":
                            healthy_count -= 1
                        elif anomaly_tier == "Monitor":
                            observing_count -= 1
                        elif anomaly_tier == "Suspicious":
                            warning_count -= 1
                        elif anomaly_tier == "High Concern":
                            unhealthy_count -= 1

                        anomaly_tier = gemini_tier
                        health_detail = gemini_reason

                        if gemini_tier == "Normal":
                            anomaly_score = gemini_verdict.get("anomaly_score", min(anomaly_score, 15))
                            health_label = "Healthy"
                            color = (
                                (0, 191, 255) if is_uncertain_id
                                else (_hex_to_bgr(assigned_color_hex) if assigned_color_hex else get_id_color(display_id))
                            )
                            healthy_count += 1
                        elif gemini_tier == "Monitor":
                            anomaly_score = gemini_verdict.get("anomaly_score", 40)
                            health_label = "Monitor"
                            color = (0, 215, 255)
                            observing_count += 1
                        elif gemini_tier == "Suspicious":
                            anomaly_score = gemini_verdict.get("anomaly_score", max(65, min(anomaly_score, 79)))
                            health_label = "Needs Attention"
                            color = (0, 140, 255)
                            warning_count += 1
                        else:  # High Concern
                            anomaly_score = gemini_verdict.get("anomaly_score", max(85, anomaly_score))
                            health_label = "Critical Alert"
                            color = (70, 70, 255)
                            unhealthy_count += 1
                    else:
                        gemini_summary = gemini_escalator.get_chicken_summary(display_id)

            # Draw HUD Box
            draw_hud_box(frame, (x1, y1), (x2, y2), color, thickness=2)

            # Clean minimal badge with ID number and behavior only.
            # Paint color runs in the background for consistent ID tracking
            # but is not shown on the HUD badge.
            if is_uncertain_id:
                color_badge_prefix = "? UNCERTAIN"
            else:
                color_badge_prefix = f"#{display_id}"
            gemini_check = " \u2713" if gemini_verified else ""
            behavior_badge = "RESTING" if resting_posture else behavior_label.upper()
            if elapsed_obs < OBSERVATION_WINDOW and unhealthy_prob < 0.45:
                badge_text = f"{color_badge_prefix} {behavior_badge}"
            elif gemini_verified:
                if anomaly_tier == "Normal":
                    badge_text = f"{color_badge_prefix} {behavior_badge}{gemini_check}"
                elif anomaly_tier == "Monitor":
                    badge_text = f"{color_badge_prefix} WATCH{gemini_check}"
                elif anomaly_tier == "Suspicious":
                    badge_text = f"{color_badge_prefix} ATTENTION{gemini_check}"
                else:
                    badge_text = f"{color_badge_prefix} CRITICAL ALERT{gemini_check}"
            elif resting_posture:
                badge_text = f"{color_badge_prefix} RESTING"
            elif behavior_label in ("walk", "peck", "Eating", "Drinking") or stationary_sec < 5.0:
                badge_text = f"{color_badge_prefix} {behavior_badge}"
            elif anomaly_tier == "Normal":
                badge_text = f"{color_badge_prefix} {behavior_badge}"
            elif anomaly_tier in ("Monitor", "Suspicious"):
                badge_text = f"{color_badge_prefix} WATCH"
            elif anomaly_tier == "High Concern":
                badge_text = f"{color_badge_prefix} EVALUATING..."
            else:
                badge_text = f"{color_badge_prefix} WATCH"

            font = cv2.FONT_HERSHEY_SIMPLEX
            font_scale = 0.45
            (text_w, text_h), baseline_y = cv2.getTextSize(badge_text, font, font_scale, 1)
            label_y = max(y1 - 6, text_h + 6)

            # Small semi-transparent pill background
            pad_x, pad_y = 6, 4
            bg_x1 = max(0, x1)
            bg_y1 = max(0, label_y - text_h - pad_y)
            bg_x2 = min(frame.shape[1], x1 + text_w + pad_x * 2)
            bg_y2 = min(frame.shape[0], label_y + pad_y)

            if bg_x2 > bg_x1 and bg_y2 > bg_y1:
                roi = frame[bg_y1:bg_y2, bg_x1:bg_x2]
                dark = (roi * 0.4).astype(np.uint8)
                frame[bg_y1:bg_y2, bg_x1:bg_x2] = dark
            cv2.putText(frame, badge_text, (x1 + pad_x, label_y - 1), font, font_scale, color, 1, cv2.LINE_AA)


            # Centroid velocity in source px/sec. Clients use it to glide the
            # box between detection frames; coasting boxes report zero so the
            # client holds position exactly like the server does.
            if is_coasting:
                _vx, _vy = 0.0, 0.0
            else:
                _vx, _vy = track_velocities.get(display_id, (0.0, 0.0))

            # Immediate critical immobility / unable-to-walk check.
            # Critical is NEVER inferred from elapsed minutes/seconds. It needs
            # the visual authority (Gemini High/Critical) or a genuine acute
            # collapse on a non-resting posture. A chicken that is simply
            # resting/recumbent stays at Watch at most.
            gemini_lower = (gemini_summary or "").lower()
            gemini_critical_keywords = any(
                kw in gemini_lower
                for kw in ("unable to walk", "cannot walk", "paralyz", "dead", "moribund", "immobile", "collapse")
            )
            gemini_acute = bool(
                gemini_verified
                and anomaly_tier == "High Concern"
                and (
                    gemini_severity in ("High", "Critical")
                    or gemini_critical_keywords
                )
            )
            visual_collapse = bool(
                live_alerts_here
                and (not resting_posture)
                and unhealthy_prob >= 0.92
                and stationary_sec >= CRITICAL_IMMOBILE_SEC
                and motion < 0.25
            )
            is_critically_immobile = (gemini_acute and live_alerts_here) or visual_collapse
            if is_critically_immobile:
                anomaly_tier = "High Concern"
                anomaly_score = max(anomaly_score, 95)
                health_label = "Critical Alert"
                if not gemini_summary:
                    gemini_summary = (
                        f"CRITICAL: Chicken #{display_id} immobile/unable to walk for "
                        f"{int(stationary_sec)}s (motion {motion:.2f}). Immediate inspection required!"
                    )

            det_entry = {
                "track_id": display_id,
                "class": "chicken",
                "confidence": round(conf, 2),
                "velocity": [round(float(_vx), 1), round(float(_vy), 1)],
                "coasting": bool(is_coasting),
                "behavior": behavior_label,
                "health": health_label,
                "health_detail": health_detail,
                "anomaly_score": anomaly_score,
                "anomaly_tier": anomaly_tier,
                "classification": anomaly_info.get("classification") or (
                    "Healthy" if anomaly_tier == "Normal" else ("Warning" if anomaly_tier in ("Monitor", "Suspicious") else "Critical")
                ),
                "anomaly_basis": anomaly_info.get("anomaly_basis", ""),
                "baseline_trusted": bool(anomaly_info.get("baseline_trusted", False)),
                "deviations": list(anomaly_info.get("deviations") or []),
                "explanation": anomaly_info.get("explanation", health_detail),
                "severity": "Critical" if is_critically_immobile else (gemini_severity if gemini_verified else ("Low" if anomaly_tier == "Normal" else ("Medium" if anomaly_tier == "Monitor" else ("High" if anomaly_tier == "Suspicious" else "Critical")))),
                "gemini_summary": gemini_summary,
                "gemini_verified": gemini_verified,
                "critical_immobility": is_critically_immobile,
                "reason": "IMMOBILE / UNABLE TO WALK" if is_critically_immobile else (behavior_label.upper() if anomaly_tier == "Normal" else anomaly_tier),

                "isolated": is_isolated,
                "group_size": group_size,
                "nearest_neighbor_dist": nearest_neighbor_dist,
                "motion": round(motion, 1),
                # Per-chicken baseline (this bird's own rolling behavior, 2 Hz
                # samples over 3 min). Stored in History so each chicken's
                # baseline can be shown separately instead of only the average.
                "walk_pct": round(float(stats.get("walk_pct", 0.0) or 0.0), 1),
                "peck_pct": round(float(stats.get("feed_pct", 0.0) or 0.0), 1),
                "rest_pct": round(float(stats.get("rest_lying_pct", stats.get("rest_pct", 0.0)) or 0.0), 1),
                "stand_pct": round(float(stats.get("stand_pct", 0.0) or 0.0), 1),
                "avg_motion": round(float(stats.get("avg_motion", 0.0) or 0.0), 2),
                "observed_sec": round(elapsed_obs, 1),
                "stationary_sec": round(stationary_sec, 1),
                "bbox": [x1, y1, x2, y2],
                "raw_id": int(raw_id),
                "auto_identity_mode": bool(AUTO_IDENTITY_ENABLED),
                "identity_id": identity_meta.get("identity_id") if identity_meta else None,
                "identity_label": identity_meta.get("label") if identity_meta else None,
                "identity_status": identity_meta.get("identity_status", "confirmed") if identity_meta else "confirmed",
                "identity_uncertain": bool(is_uncertain_id),
                "candidate_identity_id": identity_meta.get("candidate_identity_id") if identity_meta else None,
                "candidate_label": identity_meta.get("candidate_label") if identity_meta else None,
                "identity_confidence": float(identity_meta.get("confidence", 0.0)) if identity_meta else 0.0,
                "identity_reliable": bool(identity_meta.get("reliable", False)) if identity_meta else False,
                # Paint color runs in the background for consistent ID tracking;
                # it is passed to monitoring_service.observe() so the backend can
                # resolve a chicken's persistent ID by back-paint color (e.g. blue
                # -> Chicken #2) even when appearance alone is ambiguous.
                "paint_color": paint_color_name,
                "paint_confidence": float(paint_color_conf or 0.0),
                "visual_characteristics": visual_chars,
                "visual_summary": visual_summary,
                "reid_source": reid_source,
            }

            # Persistent identity + alert state. Additive fields only; an
            # exception here must never break the frame loop.
            if monitoring_service is not None:
                try:
                    monitoring_result = monitoring_service.observe(
                        display_id,
                        det_entry,
                        crop=item_crop,
                        box=box,
                        timestamp=curr_time,
                    )
                    det_entry["identity_id"] = monitoring_result.get("identity_id")
                    det_entry["identity_label"] = monitoring_result.get("identity_label")
                    det_entry["identity_status"] = monitoring_result.get("identity_status", det_entry["identity_status"])
                    det_entry["identity_uncertain"] = bool(monitoring_result.get("identity_uncertain", det_entry["identity_uncertain"]))
                    det_entry["identity_confidence"] = monitoring_result.get("identity_confidence", det_entry["identity_confidence"])
                    det_entry["identity_reliable"] = monitoring_result.get("identity_reliable", det_entry["identity_reliable"])
                    if monitoring_result.get("visual_characteristics"):
                        det_entry["visual_characteristics"] = monitoring_result.get("visual_characteristics")
                        det_entry["visual_summary"] = monitoring_result["visual_characteristics"].get("summary", det_entry["visual_summary"])
                    det_entry["baseline_status"] = monitoring_result.get("baseline_status", "collecting")
                    det_entry["baseline_days_collected"] = monitoring_result.get("baseline_days_collected", 0)
                    det_entry["baseline_required_days"] = monitoring_result.get("baseline_required_days", 1)
                    det_entry["baseline_anomaly"] = bool(
                        monitoring_result.get("baseline_anomaly", False) or live_baseline_anomaly
                    )
                    det_entry["baseline_summary"] = (
                        monitoring_result.get("baseline_summary") or live_baseline_summary
                    )
                    det_entry["baseline_classification"] = monitoring_result.get(
                        "baseline_classification", det_entry.get("classification", "Establishing")
                    )
                    det_entry["baseline_reliability"] = monitoring_result.get("baseline_reliability", {})
                    det_entry["baseline_explanation"] = monitoring_result.get("baseline_explanation", "")
                    det_entry["persistent_alert_state"] = monitoring_result.get("alert_state", "Unknown")
                    det_entry["persistent_alert_active"] = monitoring_result.get("alert_active", False)
                    if det_entry["baseline_anomaly"] and det_entry["anomaly_tier"] in ("Normal", "Monitor"):
                        det_entry["anomaly_tier"] = "Suspicious"
                        det_entry["health"] = "Needs Attention"
                        det_entry["classification"] = "Warning"
                        if det_entry["baseline_summary"]:
                            det_entry["health_detail"] = det_entry["baseline_summary"]
                            det_entry["reason"] = det_entry["baseline_summary"]
                            det_entry["explanation"] = det_entry["baseline_summary"]
                except Exception:
                    pass

            detection_list.append(det_entry)

        flock_count = len(detection_list)
        feeding_count = sum(1 for d in detection_list if (d.get("behavior") or "").lower() == "eating")
        drinking_count = sum(1 for d in detection_list if (d.get("behavior") or "").lower() == "drinking")

        # Tally flagged birds and maintain cumulative details for the scan session.
        for det in detection_list:
            scan_record(det)
            if det.get("identity_uncertain"):
                continue
            cid = det["track_id"]
            if det.get("critical_immobility") and cid not in _critical_immobile_alerted:
                _critical_immobile_alerted.add(cid)
                crit_payload = {
                    "chicken_id": cid,
                    "identity_id": det.get("identity_id") or "",
                    "status": f"CRITICAL IMMOBILE • Chicken #{cid}",
                    "severity": "Critical",
                    "tier": "High Concern",
                    "anomaly_tier": "High Concern",
                    "critical_immobility": True,
                    "reason": det.get("gemini_summary") or "Chicken unable to walk or immobile",
                    "gemini_summary": det.get("gemini_summary", ""),
                    "anomaly_score": det.get("anomaly_score", 95),
                    "behavior": det.get("behavior", ""),
                    "timestamp_epoch": time.time(),
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
                }
                threading.Thread(target=sync_verdict_to_firebase, args=(crit_payload,), daemon=True).start()
                threading.Thread(
                    target=_dispatch_sms,
                    args=(f"[PoultrySense CRITICAL ALERT]\nChicken #{cid} appears immobile / unable to walk!\n{crit_payload['reason']}", False),
                    daemon=True
                ).start()
                print(f"[CRITICAL IMMOBILE] Immediate alert dispatched for Chicken #{cid}!")
            # Live Alert sync: Only sync anomalies to Firebase when backed by an established
            # multi-day baseline comparison (or when explicit short-term alerts are enabled).
            has_day_baseline_alert = bool(det.get("baseline_trusted") and det.get("baseline_anomaly"))
            anomaly_slots_here = bool(ANOMALY_SLOTS) and int(det.get("track_id") or 0) in ANOMALY_SLOTS
            if (ALLOW_LIVE_SHORT_TERM_ALERTS or anomaly_slots_here) and (det.get("anomaly_tier") in ["Suspicious", "High Concern"] or det.get("baseline_anomaly")) and det.get("observed_sec", 0.0) >= OBSERVATION_WINDOW:
                should_sync_live_alert = True
            elif has_day_baseline_alert:
                should_sync_live_alert = True
            else:
                should_sync_live_alert = False
            if should_sync_live_alert:
                cid = det["track_id"]
                live_alert_payload = {
                    "chicken_id": cid,
                    "identity_id": det.get("identity_id") or "",
                    "status": f"{det['anomaly_tier']} • Chicken #{cid}",
                    "severity": det.get("severity", "Medium"),
                    "tier": det["anomaly_tier"],
                    "anomaly_tier": det["anomaly_tier"],
                    "reason": det.get("baseline_summary") or det.get("reason") or det.get("behavior", ""),
                    "gemini_summary": det.get("gemini_summary", ""),
                    "anomaly_score": det.get("anomaly_score", 0),
                    "behavior": det.get("behavior", ""),
                    "timestamp_epoch": time.time(),
                    "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
                }
                sync_live_alert_debounced(cid, live_alert_payload)

        # Dynamic Health Index (derived from the FINAL per-bird entries: baseline
        # and Gemini overrides can raise a tier after the in-loop counters ran)
        if flock_count > 0:
            unhealthy_count = sum(1 for d in detection_list if d.get("anomaly_tier") == "High Concern")
            warning_count = sum(1 for d in detection_list if d.get("anomaly_tier") == "Suspicious")
            observing_count = sum(1 for d in detection_list if d.get("anomaly_tier") == "Monitor")
            isolated_count = sum(1 for d in detection_list if d.get("isolated"))
            healthy_count = max(0, flock_count - unhealthy_count - warning_count - observing_count)
            health_index = max(10, int(100 - (unhealthy_count * 25) - (warning_count * 10) - (observing_count * 5) - (isolated_count * 5)))
            consecutive_empty_frames = 0
        else:
            health_index = 100
            consecutive_empty_frames += 1
            if consecutive_empty_frames == 180:  # ~6.0 seconds of completely empty frame (camera moved to another pen or put down)
                print("[AI Vision] Scene empty for 6.0s — clearing stale tracks.")
                reset_all_tracking_state()


        # Record daily monitoring session video locally when a scan is active
        if _scan_state.get("active"):
            _session_recorder.enqueue(frame)

        # Push identity-keyed persistent alert states and chicken profiles/baselines to Firebase.
        # Both run on background threads; never block the frame path.
        sync_persistent_alerts_to_firebase()
        if (time.time() - _last_cloud_state_sync) >= CLOUD_STATE_SYNC_SEC:
            threading.Thread(target=sync_monitoring_state_to_firebase, daemon=True).start()

        # Encode only the annotated frame. The clean preview is encoded by the
        # stream publisher at camera FPS, so detection no longer pays for two
        # JPEG encodes per inference.
        try:
            from pipeline.zones import draw_zones, load_zones
            draw_zones(frame, load_zones())
        except Exception:
            pass
        _, jpeg = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 70])

        with frame_cond:
            latest_jpeg_bytes = jpeg.tobytes()
            latest_status.update({
                "active": True,
                "detection_fps": round(smooth_det_fps, 1),
                "detection_rate_hz": round(1.0 / det_interval, 2),
                "detection_conf": DETECTION_CONF,
                "detection_frame_generation": generation,
                "detections_updated_at": round(curr_time, 3),
                "frame_width": w_frame,
                "frame_height": h_frame,
                "flock_count": flock_count,
                "person_count": flock_count,  # Backwards compatibility
                "hand_count": flock_count,    # Backwards compatibility
                "observing_count": observing_count,
                "healthy_count": healthy_count,
                "warning_count": warning_count,
                "unhealthy_count": unhealthy_count,
                "isolated_count": isolated_count,
                "feeding_count": feeding_count,
                "drinking_count": drinking_count,
                "health_index": health_index,
                "track_count": flock_count,
                "sensor_connected": (time.time() - latest_sensor_data.get("last_updated", 0) < 30.0) and (latest_sensor_data.get("temperature") is not None),
                "temperature": latest_sensor_data.get("temperature") if (time.time() - latest_sensor_data.get("last_updated", 0) < 30.0) else None,
                "humidity": latest_sensor_data.get("humidity") if (time.time() - latest_sensor_data.get("last_updated", 0) < 30.0) else None,
                "global_cooldown_active": is_global_cooldown_active(),
                "global_cooldown_remaining_sec": int(get_global_cooldown_remaining()),
                "gemini_min_query_gap_sec": int(GEMINI_MIN_QUERY_GAP_SEC),
                "gemini_per_bird_cooldown_sec": int(GLOBAL_ALERT_COOLDOWN_SEC),
                "detections": detection_list,
                "alerts": gemini_escalator.get_active_alerts()
            })
            frame_cond.notify_all()

    if veto_thread is not None:
        veto_stop.set()
    stream_stop.set()
    cam.release()


def get_local_ip():
    """Returns the local IPv4 address of this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip


_cached_tailscale_ip = None
_cached_tailscale_checked_at = 0.0


def get_tailscale_ip():
    """Detects a Tailscale 100.64.0.0/10 IPv4 address if Tailscale is active on this PC."""
    global _cached_tailscale_ip, _cached_tailscale_checked_at
    env_ts = os.environ.get("POULTRYSENSE_TAILSCALE_IP", "").strip()
    if env_ts:
        return env_ts

    now = time.time()
    if now - _cached_tailscale_checked_at < 60.0:
        return _cached_tailscale_ip
    _cached_tailscale_checked_at = now

    def _is_cgnat(ip_str):
        try:
            parts = ip_str.split(".")
            return len(parts) == 4 and int(parts[0]) == 100 and (64 <= int(parts[1]) <= 127)
        except Exception:
            return False

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidate = info[4][0]
            if _is_cgnat(candidate):
                _cached_tailscale_ip = candidate
                return candidate
    except Exception:
        pass

    try:
        res = subprocess.run(
            ["tailscale", "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                candidate = line.strip()
                if _is_cgnat(candidate):
                    _cached_tailscale_ip = candidate
                    return candidate
    except Exception:
        pass

    _cached_tailscale_ip = None
    return None


def publish_cloud_server_ip(status="online"):
    """Publishes current LAN & optional Remote endpoints to Firebase so the Android app can auto-connect anywhere."""
    try:
        local_ip = get_local_ip()
        ts_ip = get_tailscale_ip()
        remote_url = POULTRYSENSE_REMOTE_URL or ts_ip
        payload = {
            "ip": local_ip,
            "lan_ip": local_ip,
            "port": 5000,
            "status": status,
            "timestamp": int(time.time() * 1000)
        }
        if ts_ip:
            payload["tailscale_ip"] = ts_ip
        if remote_url:
            payload["remote_url"] = remote_url
        requests.put(
            f"{FIREBASE_DATABASE_URL}/system_control/ai_server_ip.json",
            json=payload,
            timeout=3
        )
    except Exception:
        pass


def udp_discovery_loop():
    """Listens for UDP discovery broadcasts from PoultrySense Android app and replies with server info."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('0.0.0.0', 5005))
        print("[INFO] PoultrySense Auto-Discovery listening on UDP port 5005")
        while True:
            data, addr = sock.recvfrom(1024)
            message = data.decode('utf-8', errors='ignore').strip()
            if "POULTRYSENSE_DISCOVER" in message:
                response = json.dumps({
                    "service": "poultrysense_ai",
                    "name": "PoultrySense AI Vision Hub",
                    "port": 5000,
                    "version": "2.0"
                })
                sock.sendto(response.encode('utf-8'), addr)
                print(f"[DISCOVERY] Discovered by PoultrySense app at {addr[0]}")
    except Exception as e:
        print(f"[DISCOVERY] UDP notice: {e}")


def serial_pc_shutdown_listener():
    """Monitors connected ESP32 USB Serial port for PC shutdown triggers."""
    try:
        import serial
        import serial.tools.list_ports
    except ImportError:
        print("[INFO] PySerial not installed — USB Serial monitor skipped.")
        return

    print("[INFO] ESP32 PC Shutdown Serial Listener active...")
    while True:
        try:
            ports = list(serial.tools.list_ports.comports())
            esp_port = None
            for p in ports:
                desc_full = f"{p.description} {getattr(p, 'manufacturer', '')} {getattr(p, 'product', '')}".lower()
                if any(k in desc_full for k in ["ch340", "cp210", "usb", "uart", "esp32", "serial", "silicon labs", "qinheng", "ftdi"]):
                    esp_port = p.device
                    break

            if esp_port:
                ser = serial.Serial(esp_port, 115200, timeout=2)
                print(f"[SERIAL] Connected to ESP32 on {esp_port} (115200 baud). Listening for shutdown signal...")
                while ser.is_open:
                    line = ser.readline().decode('utf-8', errors='ignore').strip()
                    if line:
                        if "SHUTDOWN_PC_NOW" in line or "SHUTDOWN_PC" in line:
                            print("\n" + "=" * 60)
                            print("[POWER] 🧨 SHUTDOWN SIGNAL RECEIVED FROM ESP32 HARDWARE VIA SERIAL!")
                            print("[POWER] Windows PC shutdown sequence starting in 5 seconds...")
                            print("=" * 60 + "\n")
                            if sys.platform.startswith('win'):
                                os.system('shutdown /s /t 5 /c "PoultrySense ESP32 Hardware Shutdown"')
                            else:
                                os.system('shutdown -h +1 "PoultrySense ESP32 Hardware Shutdown"')
                            time.sleep(10)
                ser.close()
        except Exception:
            pass
        time.sleep(5)


def main():
    print("=" * 65)
    print("   POULTRYSENSE AI - CHICKEN HEALTH & BEHAVIOR MONITORING SERVER   ")
    print("=" * 65)

    # Resolve the live-alert owner before the camera loop can publish alerts.
    try:
        initial_owner = sync_runtime_alert_owner(force=True)
        if initial_owner:
            print(f"[Firebase] Live alert owner: {initial_owner}")
        else:
            print("[Firebase] No alert owner published yet; using legacy global nodes.")
        restore_monitoring_state_from_firebase()
        restore_zones_from_firebase()
    except Exception:
        pass

    # 1. Start AI Camera loop
    cam_thread = threading.Thread(target=camera_loop, daemon=True)
    cam_thread.start()

    # 2. Start One-Tap Auto-Discovery broadcast responder
    disc_thread = threading.Thread(target=udp_discovery_loop, daemon=True)
    disc_thread.start()

    # 3. Start ESP32 USB Serial Shutdown listener
    serial_thread = threading.Thread(target=serial_pc_shutdown_listener, daemon=True)
    serial_thread.start()

    # 4. Poll Firebase system_control/ai_server so the app toggle works even
    #    when the PC is not directly reachable (e.g. different network).
    def _firebase_ai_toggle_poller():
        import requests as _r
        # Check initial state immediately
        try:
            init_resp = _r.get(f"{FIREBASE_DATABASE_URL}/system_control/ai_server.json", timeout=3)
            if init_resp.status_code == 200:
                init_val = str(init_resp.json() or "").strip().lower()
                if init_val == "off":
                    server_paused.set()
                    with frame_lock:
                        latest_status["active"] = False
                        latest_status["paused"] = True
                    print("[AI TOGGLE] Server starting in PAUSED mode (configured in Firebase).")
        except Exception:
            pass

        last_ip_push = 0.0
        while True:
            try:
                now_ts = time.time()
                if now_ts - last_ip_push > 30.0:
                    publish_cloud_server_ip("paused" if server_paused.is_set() else "online")
                    last_ip_push = now_ts

                # Keep the active alert owner in sync with the signed-in app.
                # Account switches take effect within one poll interval.
                try:
                    owner_resp = _r.get(
                        f"{FIREBASE_DATABASE_URL}/system_control/alert_owner_uid.json",
                        timeout=3,
                    )
                    if owner_resp.status_code == 200:
                        owner_val = owner_resp.json()
                        set_firebase_alert_owner(
                            owner_val if isinstance(owner_val, str) else ""
                        )
                        # Resets in-memory monitoring when a different account
                        # takes over the live stream.
                        sync_runtime_alert_owner()
                except Exception:
                    pass

                resp = _r.get(f"{FIREBASE_DATABASE_URL}/system_control/ai_server.json", timeout=3)
                if resp.status_code == 200:
                    val = resp.json()
                    if isinstance(val, str):
                        v_clean = val.strip().lower()
                        if v_clean == "off" and not server_paused.is_set():
                            server_paused.set()
                            with frame_lock:
                                latest_status["active"] = False
                                latest_status["paused"] = True
                                latest_status["detection_fps"] = 0.0
                                latest_status["detections"] = []
                            publish_cloud_server_ip("paused")
                            print("[AI TOGGLE] Paused via Firebase.")
                        elif v_clean == "on" and server_paused.is_set():
                            server_paused.clear()
                            with frame_lock:
                                latest_status["paused"] = False
                                latest_status["active"] = True
                            publish_cloud_server_ip("online")
                            print("[AI TOGGLE] Resumed via Firebase.")

                # Check if app switched the active monitoring camera (only for hardware camera indices, not video files)
                try:
                    cam_resp = _r.get(f"{FIREBASE_DATABASE_URL}/system_control/active_camera.json", timeout=3)
                    if cam_resp.status_code == 200:
                        c_val = cam_resp.json()
                        if c_val is not None:
                            c_idx = int(c_val)
                            if active_cam and isinstance(active_cam.index, int) and active_cam.index != c_idx and c_idx >= 0:
                                print(f"[AI CAMERA] Active monitoring camera switched to index {c_idx} via Firebase.")
                                if active_cam.switch_camera(c_idx):
                                    reset_all_tracking_state()
                except Exception:
                    pass

                # Sync Feeder & Waterer ROI zones from Firebase so remote changes take effect automatically
                try:
                    z_resp = _r.get(f"{FIREBASE_DATABASE_URL}/system_control/roi_zones.json", timeout=3)
                    if z_resp.status_code == 200:
                        z_remote = z_resp.json()
                        if isinstance(z_remote, dict):
                            from pipeline.zones import apply_zones_state
                            apply_zones_state(z_remote)
                except Exception:
                    pass

                # Poll remote command queue (scan_start, scan_stop, reset_ids, shutdown) with 45s TTL
                try:
                    cmd_resp = _r.get(f"{FIREBASE_DATABASE_URL}/system_control/commands.json", timeout=3)
                    if cmd_resp.status_code == 200:
                        cmds = cmd_resp.json()
                        if isinstance(cmds, dict):
                            now_ms = int(time.time() * 1000)
                            for cmd_key, cmd_data in cmds.items():
                                if not isinstance(cmd_data, dict):
                                    continue
                                ts_val = cmd_data.get("timestamp", 0)
                                try:
                                    ts_ms = int(ts_val)
                                    if ts_ms < 10_000_000_000:
                                        ts_ms *= 1000
                                except Exception:
                                    ts_ms = 0
                                # Consume / clear the command node immediately so it never replays on reboot
                                try:
                                    _r.delete(f"{FIREBASE_DATABASE_URL}/system_control/commands/{cmd_key}.json", timeout=2)
                                except Exception:
                                    pass
                                age_ms = now_ms - ts_ms
                                if age_ms < -15000 or age_ms > 45000:
                                    continue
                                action = str(cmd_data.get("action") or cmd_key).strip().lower()
                                if action == "scan_start":
                                    fb_batch_id = str(cmd_data.get("batch_id") or "").strip()
                                    try:
                                        fb_day = int(cmd_data.get("day_number") or 1)
                                    except (TypeError, ValueError):
                                        fb_day = 1
                                    try:
                                        fb_hours = int(cmd_data.get("duration_hours") or 4)
                                    except (TypeError, ValueError):
                                        fb_hours = 4
                                    scan_start(batch_id=fb_batch_id, day_number=fb_day, duration_hours=fb_hours)
                                elif action == "scan_stop":
                                    barn_name = str(cmd_data.get("barn_name") or "").strip()
                                    scan_stop(barn_name)
                                elif action == "reset_ids":
                                    reset_all_tracking_state()
                                elif action == "shutdown":
                                    print("[POWER] Remote shutdown command received via Firebase queue!")
                                    def _exec_fb_shutdown():
                                        time.sleep(1)
                                        if sys.platform.startswith('win'):
                                            os.system('shutdown /s /t 5 /c "PoultrySense Remote Shutdown"')
                                        else:
                                            os.system('shutdown -h +1 "PoultrySense Remote Shutdown"')
                                    threading.Thread(target=_exec_fb_shutdown, daemon=True).start()
                except Exception:
                    pass
            except Exception:
                pass
            time.sleep(2)

    fb_toggle_thread = threading.Thread(target=_firebase_ai_toggle_poller, daemon=True)
    fb_toggle_thread.start()

    local_ip = get_local_ip()
    ts_ip = get_tailscale_ip()
    remote_endpoint = POULTRYSENSE_REMOTE_URL or ts_ip
    publish_cloud_server_ip("online")
    print("=" * 65, flush=True)
    print("  POULTRYSENSE AI VISION HUB RUNNING", flush=True)
    print(f"  Edge PC Local LAN IP: {local_ip}", flush=True)
    if remote_endpoint:
        print(f"  Remote Endpoint:      {remote_endpoint}", flush=True)
    if POULTRYSENSE_API_TOKEN:
        print("  API Token Auth:       ENABLED", flush=True)
    print(f"  Live Stream Web URL:  http://{local_ip}:5000", flush=True)
    print(f"  Android App Connect:  Connect to {local_ip} (or tap Auto-Scan)", flush=True)
    print("=" * 65, flush=True)

    flask_app.run(host='0.0.0.0', port=5000, debug=False, threaded=True, load_dotenv=False)


if __name__ == "__main__":
    main()
