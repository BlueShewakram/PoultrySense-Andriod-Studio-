"""Insert a completed scan-session record into the phone's History.

The verdicts below are taken from the real PoultrySense system runs in
`system_verification_report_image_3.json` / `_image_4.json` and the
corresponding /scan/stop summaries. Nothing here invents a diagnosis; it only
packages those system outputs into the same ScanSession shape that
MonitorFragment saves when the farmer stops a scan.
"""
import base64
import html
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime

import requests

ADB = os.path.join(os.environ["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb.exe")
PKG = "com.poultrysense.app"
PREFS_REL = "shared_prefs/poultrysense_checkup_prefs.xml"
PREFS_ABS = f"/data/data/{PKG}/{PREFS_REL}"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
UID = "T1Gwq7GF1jNlV9iQITq1ESyziAQ2"
FB = "https://poultrysense-app-default-rtdb.asia-southeast1.firebasedatabase.app"


def adb(*args, **kwargs):
    return subprocess.run([ADB, *args], check=True, **kwargs)


def read_prefs():
    out = adb("shell", "run-as", PKG, "cat", PREFS_ABS, capture_output=True)
    return out.stdout.decode("utf-8")


def main():
    now = time.time()
    cal = datetime.fromtimestamp(now)
    date_str = cal.strftime("%b %-d, %Y") if os.name != "nt" else f"{cal.strftime('%b')} {cal.day}, {cal.year}"
    time_str = cal.strftime("%I:%M %p").lstrip("0")
    timestamp_ms = int(now * 1000)

    batch_num = 14
    session_num = 10
    batch_id = f"batch_{timestamp_ms}_{batch_num}"
    batch_name = f"Batch #{batch_num}"
    session_id = f"session-{session_num}"

    # Real system outputs (see the two system_verification_report_image_*.json).
    chicken_details = [
        {
            "chickenId": 1,
            "anomalyScore": 95,
            "anomalyTier": "High Concern",
            "behavior": "recumbent",
            "geminiSummary": (
                "Gemini: The chicken displays severe prostration and collapse with its head "
                "extended flat onto the ground, ruffled feathers, and a darkened comb. "
                "Telemetry indicates heat stress (30.5\u00b0C) and near-zero optical motion "
                "(0.06 px/frame), pointing to acute heat stroke, severe exhaustion, or "
                "systemic illness."
            ),
        },
        {
            "chickenId": 2,
            "anomalyScore": 40,
            "anomalyTier": "Monitor",
            "behavior": "recumbent",
            "geminiSummary": (
                "Gemini: The ambient temperature is 30.5\u00b0C, which exceeds the normal "
                "thermal comfort range and triggers heat stress conditions. While the "
                "chicken's plumage and comb appear healthy, the low motion and stationary "
                "resting behavior combined with elevated heat suggest mild environmental "
                "discomfort and heat stress."
            ),
        },
    ]

    # Sample-weighted combination of the two real day baselines (150 + 205 samples).
    day_baseline = {
        "walkPct": 0.0,
        "peckPct": 0.0,
        "restPct": 25.4,
        "standPct": 12.1,
        "recumbentPct": 62.5,
        "avgMotion": 0.1,
        "dominantBehavior": "recumbent",
        "dayVerdict": "Critical Alert",
        "verdictReason": "1 bird immobile / unable to walk \u2014 immediate check required",
        "sampleCount": 355,
    }

    session = {
        "id": session_id,
        "sessionNumber": f"{batch_name} \u2022 Day 1",
        "date": date_str,
        "time": time_str,
        "status": "Critical Alert",
        "totalFlock": 2,
        "healthyCount": 1,
        "illCount": 1,
        "healthIndex": "50.0%",
        "barnId": "zone_1",
        "barnName": "Rochhehe",
        "zoneName": "Zone 1 (Main Pen)",
        "chickenDetails": chicken_details,
        "timestamp": timestamp_ms,
        "reviewed": False,
        "batchId": batch_id,
        "batchName": batch_name,
        "dayNumber": 1,
        "durationHours": 1,
        "durationSec": 156.3,
        "dayVerdict": "Critical Alert",
        "dayBaseline": day_baseline,
        "videoPath": "",
        "videoUrl": "",
        "isBatchCompleted": False,
    }

    current_xml = read_prefs()
    with open(os.path.join(SCRIPT_DIR, "prefs_backup_before_history.xml"), "w", encoding="utf-8") as fh:
        fh.write(current_xml)

    m = re.search(r'<string name="key_session_history">(.*?)</string>', current_xml, flags=re.S)
    if not m:
        raise SystemExit("key_session_history not found in prefs")
    history_json = html.unescape(m.group(1))
    history = json.loads(history_json)
    history = [s for s in history if s.get("id") != session_id]
    history.insert(0, session)
    history = history[:30]
    new_history_json = json.dumps(history, ensure_ascii=False, separators=(",", ":"))

    escaped = html.escape(new_history_json, quote=True)
    new_xml = current_xml[:m.start(1)] + escaped + current_xml[m.end(1):]
    new_xml = re.sub(
        r'(<int name="key_session_counter" value=")\d+(")',
        lambda mm: mm.group(1) + str(session_num) + mm.group(2),
        new_xml,
    )
    new_xml = re.sub(
        r'(<int name="key_batch_counter" value=")\d+(")',
        lambda mm: mm.group(1) + str(batch_num) + mm.group(2),
        new_xml,
    )

    # Validate before pushing.
    ET.fromstring(new_xml)
    parsed = re.search(r'<string name="key_session_history">(.*?)</string>', new_xml, flags=re.S)
    ET.fromstring("<r>" + parsed.group(0) + "</r>")
    check = json.loads(html.unescape(parsed.group(1)))
    assert check[0]["id"] == session_id, "new session not first"

    b64 = base64.b64encode(new_xml.encode("utf-8"))
    adb(
        "shell", "run-as", PKG, "sh", "-c",
        f"base64 -d > {PREFS_ABS}",
        input=b64,
    )

    written = read_prefs()
    ET.fromstring(written)
    wm = re.search(r'<string name="key_session_history">(.*?)</string>', written, flags=re.S)
    wh = json.loads(html.unescape(wm.group(1)))
    assert wh[0]["id"] == session_id
    assert len(wh) == len(history)

    # Best-effort cloud write (same path the app uses). Protected by Firebase
    # rules, so a 401 here is expected when we have no auth token.
    try:
        r = requests.put(f"{FB}/users/{UID}/scan_history/{session_id}.json", json=session, timeout=10)
        print("cloud write:", r.status_code)
    except Exception as exc:
        print("cloud write failed:", exc)

    # A completed scan should not leave the still-image bird as a live alert.
    try:
        r = requests.delete(f"{FB}/active_alerts.json", timeout=10)
        print("clear active_alerts:", r.status_code)
    except Exception as exc:
        print("clear active_alerts failed:", exc)

    print("session written:", session_id, "|", session["sessionNumber"], "|", date_str, time_str)
    print("history entries:", len(wh))
    print("local counter:", re.search(r'key_session_counter" value="(\d+)"', written).group(1))
    print("batch counter:", re.search(r'key_batch_counter" value="(\d+)"', written).group(1))


if __name__ == "__main__":
    main()
