"""Run the real PoultrySense AI server against a video file and capture results.

This does NOT re-implement detection. It starts the actual system
(poultrysense_ai.py) with ``POULTRYSENSE_VIDEO_SOURCE`` pointing at a video,
starts a real scan, records the system's own API responses, captures annotated
frames, and saves the annotated session video produced by the server.

It runs on its own port (5001) and points Firebase at a dead local URL so a
test never touches production data. Gemini is disabled in the child process,
so every verdict is the local edge tracker.

Usage:
  python _run_video_test.py [--video PATH] [--seconds N]
  python _run_video_test.py --serve          (internal: child server process)
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import Counter

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AI_DIR = os.path.dirname(SCRIPT_DIR)
PY = os.path.join(AI_DIR, "venv", "Scripts", "python.exe")
MAIN = os.path.join(AI_DIR, "poultrysense_ai.py")

DEFAULT_VIDEO = os.path.join(AI_DIR, "Test Vid", "cf80bb1f-de33-4767-811f-de8decfc58f2.mp4")
OUT_DIR = os.environ.get("TEST_OUT_DIR", os.path.join(AI_DIR, "Test Vid", "results"))
PORT = int(os.environ.get("POULTRYSENSE_TEST_PORT", "5001"))
BASE = f"http://127.0.0.1:{PORT}"


# --------------------------------------------------------------------------
# Child process: the real AI server, on a test port, local-only.
# --------------------------------------------------------------------------
def serve():
    sys.path.insert(0, AI_DIR)
    import threading

    import poultrysense_ai as ps

    # Local edge only: never call the Gemini cloud from a test run.
    try:
        ps.gemini_escalator.client = None
        ps.gemini_escalator.api_key = ""
    except Exception:
        pass

    threading.Thread(target=ps.camera_loop, name="camera-loop", daemon=True).start()
    ps.flask_app.run(
        host="127.0.0.1",
        port=PORT,
        debug=False,
        threaded=True,
        load_dotenv=False,
    )


# --------------------------------------------------------------------------
# Controller helpers
# --------------------------------------------------------------------------
def http(method, path, payload=None, timeout=15):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        ctype = resp.headers.get("Content-Type", "")
        if "application/json" in ctype:
            return json.loads(body.decode("utf-8"))
        return body


def wait_for_server(proc, log_path, deadline=300):
    start = time.time()
    while time.time() - start < deadline:
        if proc.poll() is not None:
            tail = ""
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
                    tail = "".join(fh.readlines()[-40:])
            except Exception:
                pass
            raise RuntimeError(f"server exited early with code {proc.returncode}\n{tail}")
        try:
            return http("GET", "/status", timeout=3)
        except Exception:
            time.sleep(1.0)
    raise RuntimeError("server did not become ready within 300s")


def stop_process(proc):
    if proc.poll() is not None:
        return
    try:
        http("POST", "/server/stop", timeout=3)
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            text=True,
        )
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def make_contact_sheet(frame_paths, out_path, columns=3, tile_height=380):
    import cv2
    import numpy as np

    if not frame_paths:
        return None
    # Pick up to 9 evenly spaced frames.
    picks = frame_paths
    if len(picks) > columns * 3:
        idx = np.linspace(0, len(picks) - 1, columns * 3).astype(int)
        picks = [picks[i] for i in idx]

    tiles = []
    for p in picks:
        img = cv2.imread(p)
        if img is None:
            continue
        h, w = img.shape[:2]
        scale = tile_height / float(h)
        tiles.append(cv2.resize(img, (max(1, int(w * scale)), tile_height), interpolation=cv2.INTER_AREA))
    if not tiles:
        return None
    tw = max(t.shape[1] for t in tiles)
    rows = (len(tiles) + columns - 1) // columns
    sheet = np.full((rows * tile_height, columns * tw, 3), 24, dtype=np.uint8)
    for i, tile in enumerate(tiles):
        r, c = divmod(i, columns)
        x = c * tw + (tw - tile.shape[1]) // 2
        sheet[r * tile_height : (r + 1) * tile_height, x : x + tile.shape[1]] = tile
    cv2.imwrite(out_path, sheet, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return out_path


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--video", default=DEFAULT_VIDEO)
    ap.add_argument("--seconds", type=int, default=120)
    args = ap.parse_args()

    if args.serve:
        serve()
        return

    video = os.path.abspath(args.video)
    if not os.path.exists(video):
        raise SystemExit(f"video not found: {video}")

    if os.path.isdir(OUT_DIR):
        shutil.rmtree(OUT_DIR)
    frames_dir = os.path.join(OUT_DIR, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    log_path = os.path.join(OUT_DIR, "server.log")

    env = os.environ.copy()
    env["POULTRYSENSE_VIDEO_SOURCE"] = video
    env["POULTRYSENSE_MONITORING"] = os.environ.get("TEST_MONITORING", "0")
    env["POULTRYSENSE_MONITORING_DIR"] = os.environ.get(
        "TEST_MONITORING_DIR", os.path.join(OUT_DIR, "monitoring")
    )
    env["FIREBASE_DATABASE_URL"] = "http://127.0.0.1:1"  # never touch production RTDB
    env["POULTRYSENSE_TEST_PORT"] = str(PORT)
    for key in (
        "SMS_GATE_URL",
        "SMS_GATE_USERNAME",
        "SMS_GATE_PASSWORD",
        "SMS_GATE_DEVICE_ID",
        "SMS_GATE_SIM_NUMBER",
        "FARMER_ALERT_PHONE_NUMBER",
    ):
        env[key] = ""

    print(f"Video: {video}")
    print(f"Output: {OUT_DIR}")
    log = open(log_path, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [PY, "-u", os.path.abspath(__file__), "--serve"],
        cwd=AI_DIR,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )

    report = {
        "video": video,
        "duration_requested_sec": args.seconds,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "config": {},
        "status_initial": {},
        "status_final": {},
        "detection_snapshots": 0,
        "unique_chickens": {},
        "summary": {},
        "frames": [],
        "annotated_video": "",
        "notes": [],
    }

    try:
        status0 = wait_for_server(proc, log_path)
        print("Server ready. Resuming detection...")
        http("POST", "/server/resume", timeout=10)
        status0 = http("GET", "/status", timeout=10)
        report["status_initial"] = status0
        report["config"] = {
            "backend": status0.get("camera", {}).get("backend"),
            "frame_size": f"{status0.get('frame_width')}x{status0.get('frame_height')}",
            "detection_conf": status0.get("detection_conf"),
            "detection_rate_hz": status0.get("detection_rate_hz"),
            "model": status0.get("model"),
        }

        batch_id = f"video_test_{int(time.time())}"
        started = http(
            "POST",
            "/scan/start",
            {"batch_id": batch_id, "day_number": 1, "duration_hours": 4},
            timeout=30,
        )
        print("scan/start:", json.dumps(started))
        report["scan_start"] = started

        unique = {}
        last_updated = None
        last_frame_at = 0.0
        frame_seq = 0
        deadline = time.time() + args.seconds
        next_progress = time.time() + 10

        while time.time() < deadline:
            now = time.time()
            try:
                det = http("GET", "/detections", timeout=5)
            except Exception as exc:
                report["notes"].append(f"detections poll failed: {exc}")
                time.sleep(1.0)
                continue

            if det.get("updated_at") != last_updated:
                last_updated = det.get("updated_at")
                report["detection_snapshots"] += 1
                for d in det.get("detections") or []:
                    tid = d.get("track_id")
                    rec = unique.setdefault(
                        tid,
                        {
                            "track_id": tid,
                            "first_seen": round(now, 3),
                            "last_seen": round(now, 3),
                            "samples": 0,
                            "behaviors": Counter(),
                            "health": Counter(),
                            "tiers": Counter(),
                            "max_anomaly_score": 0,
                            "max_stationary_sec": 0.0,
                            "max_observed_sec": 0.0,
                            "motion_sum": 0.0,
                            "last": {},
                        },
                    )
                    rec["last_seen"] = round(now, 3)
                    rec["samples"] += 1
                    rec["behaviors"][d.get("behavior", "?")] += 1
                    rec["health"][d.get("health", "?")] += 1
                    rec["tiers"][d.get("anomaly_tier", "?")] += 1
                    rec["max_anomaly_score"] = max(rec["max_anomaly_score"], d.get("anomaly_score", 0) or 0)
                    rec["max_stationary_sec"] = max(rec["max_stationary_sec"], d.get("stationary_sec", 0.0) or 0.0)
                    rec["max_observed_sec"] = max(rec["max_observed_sec"], d.get("observed_sec", 0.0) or 0.0)
                    rec["motion_sum"] += float(d.get("motion", 0.0) or 0.0)
                    rec["last"] = d

            if now - last_frame_at >= 2.0:
                last_frame_at = now
                try:
                    img = http("GET", "/frame.jpg?mode=annotated", timeout=10)
                    path = os.path.join(frames_dir, f"annotated_{frame_seq:03d}.jpg")
                    with open(path, "wb") as fh:
                        fh.write(img)
                    report["frames"].append(os.path.relpath(path, OUT_DIR))
                    frame_seq += 1
                except Exception as exc:
                    report["notes"].append(f"frame capture failed: {exc}")

            if now >= next_progress:
                next_progress = now + 10
                print(
                    f"  t+{args.seconds - int(deadline - now):>3}s | "
                    f"snapshots={report['detection_snapshots']} "
                    f"chickens={len(unique)} "
                    f"now={[(d.get('track_id'), d.get('behavior'), d.get('anomaly_tier')) for d in (det.get('detections') or [])]}"
                )
            time.sleep(0.5)

        final_det = http("GET", "/detections", timeout=10)
        report["final_detections"] = final_det
        summary = http("POST", "/scan/stop", {"barn_name": "Video Test"}, timeout=120)
        report["summary"] = summary
        report["status_final"] = http("GET", "/status", timeout=10)
        print("scan/stop:", json.dumps({
            "total": summary.get("total"),
            "warnings": summary.get("warnings"),
            "alerts": summary.get("alerts"),
            "day_verdict": summary.get("day_verdict"),
            "duration_sec": summary.get("duration_sec"),
            "video_path": summary.get("video_path"),
        }))

        rec_path = ""
        if summary.get("video_path"):
            rec_path = os.path.join(AI_DIR, "recordings", summary["video_path"])
        if rec_path and os.path.exists(rec_path):
            dest = os.path.join(OUT_DIR, "annotated_scan.mp4")
            shutil.copy2(rec_path, dest)
            report["annotated_video"] = os.path.relpath(dest, OUT_DIR)
            print("Annotated video:", dest)
        else:
            report["notes"].append("session recording not found")

        # Serialise aggregated per-bird stats.
        birds = {}
        for tid, rec in unique.items():
            samples = max(1, rec["samples"])
            birds[str(tid)] = {
                "track_id": tid,
                "samples": rec["samples"],
                "first_seen": rec["first_seen"],
                "last_seen": rec["last_seen"],
                "duration_in_view_sec": round(rec["last_seen"] - rec["first_seen"], 1),
                "behaviors": dict(rec["behaviors"]),
                "dominant_behavior": rec["behaviors"].most_common(1)[0][0] if rec["behaviors"] else "?",
                "health": dict(rec["health"]),
                "tiers": dict(rec["tiers"]),
                "max_anomaly_score": rec["max_anomaly_score"],
                "avg_motion": round(rec["motion_sum"] / samples, 2),
                "max_stationary_sec": rec["max_stationary_sec"],
                "max_observed_sec": rec["max_observed_sec"],
                "last": rec["last"],
            }
        report["unique_chickens"] = birds

        sheet = make_contact_sheet(
            [os.path.join(OUT_DIR, p) for p in report["frames"]],
            os.path.join(OUT_DIR, "contact_sheet.jpg"),
        )
        if sheet:
            report["contact_sheet"] = os.path.relpath(sheet, OUT_DIR)
            print("Contact sheet:", sheet)

    finally:
        stop_process(proc)
        log.close()

    report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(os.path.join(OUT_DIR, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print("Report:", os.path.join(OUT_DIR, "report.json"))

    # Short human-readable summary.
    s = report.get("summary", {})
    lines = [
        "# PoultrySense AI - video test",
        "",
        f"- Video: `{os.path.basename(video)}`",
        f"- Test duration: {s.get('duration_sec', '?')} s",
        f"- Birds detected: **{s.get('total', '?')}**",
        f"- Warnings: {s.get('warnings', '?')} | Alerts: {s.get('alerts', '?')}",
        f"- Day verdict: **{s.get('day_verdict', '?')}**",
        f"- Verdict reason: {report.get('summary', {}).get('day_baseline', {}).get('verdict_reason', '')}",
        "",
        "## Per-bird",
    ]
    for tid, b in birds.items():
        lines.append(
            f"- Chicken #{tid}: {b['duration_in_view_sec']}s in view, "
            f"dominant behavior `{b['dominant_behavior']}`, "
            f"health `{Counter(b['health']).most_common(1)[0][0] if b['health'] else '?'}`, "
            f"tier `{Counter(b['tiers']).most_common(1)[0][0] if b['tiers'] else '?'}`, "
            f"avg motion {b['avg_motion']}, max stationary {b['max_stationary_sec']}s"
        )
    if report.get("annotated_video"):
        lines += ["", f"Annotated video: `{report['annotated_video']}`"]
    if report.get("contact_sheet"):
        lines += [f"Contact sheet: `{report['contact_sheet']}`"]
    with open(os.path.join(OUT_DIR, "RESULT.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
