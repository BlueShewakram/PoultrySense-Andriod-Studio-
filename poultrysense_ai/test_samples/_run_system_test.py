"""Drive the real PoultrySense AI server on still images.

This does NOT classify anything itself. It starts the actual system
(poultrysense_ai.py), feeds each image through its image-simulation camera,
starts/stops a real scan, and records the system's own API responses
(/detections, /status, /scan/stop summary).

Usage:
  python _run_system_test.py [seconds_per_image]
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AI_DIR = os.path.dirname(SCRIPT_DIR)
BASE = "http://127.0.0.1:5000"
FB = os.environ.get(
    "FIREBASE_DATABASE_URL",
    "https://poultrysense-app-default-rtdb.asia-southeast1.firebasedatabase.app",
).rstrip("/")
PY = os.path.join(AI_DIR, "venv", "Scripts", "python.exe")
MAIN = os.path.join(AI_DIR, "poultrysense_ai.py")

SAMPLES = [
    ("image_3_recumbent_grey", os.path.join(SCRIPT_DIR, "user_chicken_3.png"), 75),
    ("image_4_walking_white", os.path.join(SCRIPT_DIR, "user_chicken_4.jpg"), 30),
]
SECONDS = int(sys.argv[1]) if len(sys.argv) > 1 else 0
ONLY = os.environ.get("ONLY_SAMPLE", "").strip()


def http(method, path, payload=None, timeout=15):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fb_get(path):
    try:
        r = requests.get(f"{FB}/{path}.json", timeout=10)
        return r.json()
    except Exception as exc:
        print("firebase read failed:", exc)
        return None


def fb_put(path, value):
    try:
        r = requests.put(f"{FB}/{path}.json", json=value, timeout=10)
        return r.status_code
    except Exception as exc:
        print("firebase write failed:", exc)
        return None


def wait_for_server(proc, deadline=120):
    start = time.time()
    while time.time() - start < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            http("GET", "/status", timeout=3)
            return True
        except Exception:
            time.sleep(1.0)
    return False


def stop_process(proc):
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True, text=True)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def run_one(name, image_path, day_number, seconds):
    print("\n" + "=" * 72)
    print(f"SYSTEM RUN: {name}  ({seconds}s)")
    print("image:", image_path)

    env = os.environ.copy()
    env["POULTRYSENSE_VIDEO_SOURCE"] = image_path
    # Do not send a real SMS from a still-image test.
    env["SMS_GATE_URL"] = ""
    env["SMS_GATE_USERNAME"] = ""
    env["SMS_GATE_PASSWORD"] = ""
    env["SMS_GATE_DEVICE_ID"] = ""
    env["SMS_GATE_SIM_NUMBER"] = ""
    env["FARMER_ALERT_PHONE_NUMBER"] = ""

    log_path = os.path.join(SCRIPT_DIR, f"_system_{name}.log")
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [PY, "-u", MAIN],
        cwd=AI_DIR,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    try:
        if not wait_for_server(proc):
            raise RuntimeError("server did not become ready")
        # The app normally turns the AI vision pipeline on before a scan.
        # Without this the server stays paused and detects nothing.
        try:
            http("POST", "/server/resume", timeout=10)
        except Exception as exc:
            print("server/resume failed:", exc)
        status0 = http("GET", "/status")
        print("server ready; paused:", status0.get("paused"), "active:", status0.get("active"))

        batch_id = f"batch_systemtest_{int(time.time())}"
        started = http("POST", "/scan/start", {
            "batch_id": batch_id,
            "day_number": day_number,
            "duration_hours": 4,
        }, timeout=30)
        print("scan/start:", started)

        last_detections = None
        deadline = time.time() + seconds
        while time.time() < deadline:
            time.sleep(5)
            try:
                det = http("GET", "/detections", timeout=5)
                prev = (last_detections or {}).get("detections") or []
                if det.get("detections") != prev:
                    print(f"  t+{seconds - int(deadline - time.time()):>2}s detections:",
                          json.dumps(det.get("detections"), ensure_ascii=False)[:900])
                last_detections = det
            except Exception as exc:
                print("  detections poll failed:", exc)

        try:
            final_det = http("GET", "/detections", timeout=10)
        except Exception:
            final_det = last_detections
        try:
            final_status = http("GET", "/status", timeout=10)
        except Exception:
            final_status = {}

        summary = http("POST", "/scan/stop", {"barn_name": "Rochhehe"}, timeout=60)
        print("scan/stop summary keys:", sorted(summary.keys()))
        print("  total:", summary.get("total"), "warnings:", summary.get("warnings"),
              "alerts:", summary.get("alerts"), "verdict:", summary.get("day_verdict"),
              "duration_sec:", summary.get("duration_sec"),
              "video:", summary.get("video_url"))
        print("  chicken_details:", json.dumps(summary.get("chicken_details"), ensure_ascii=False))
        print("  day_baseline:", json.dumps(summary.get("day_baseline"), ensure_ascii=False))
        print("  monitoring:", json.dumps(summary.get("monitoring"), ensure_ascii=False))

        return {
            "sample": name,
            "image": image_path,
            "detections": final_det,
            "status": final_status,
            "summary": summary,
        }
    finally:
        stop_process(proc)
        log.close()


def main():
    results = []
    previous_toggle = fb_get("system_control/ai_server")
    print("previous system_control/ai_server:", previous_toggle)
    fb_put("system_control/ai_server", "on")
    try:
        for idx, (name, path, default_seconds) in enumerate(SAMPLES, 1):
            if ONLY and ONLY not in name:
                continue
            sample_seconds = SECONDS or default_seconds
            try:
                results.append(run_one(name, path, idx, sample_seconds))
            except Exception as exc:
                print(f"SYSTEM RUN FAILED for {name}: {exc}")
                results.append({"sample": name, "image": path, "error": str(exc)})
            time.sleep(3)
    finally:
        restore = previous_toggle if previous_toggle is not None else "off"
        fb_put("system_control/ai_server", restore)
        print("restored system_control/ai_server:", restore)
    suffix = f"_{ONLY}" if ONLY else ""
    out = os.path.join(SCRIPT_DIR, f"system_verification_report{suffix}.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    print("\nReport written:", out)


if __name__ == "__main__":
    main()
