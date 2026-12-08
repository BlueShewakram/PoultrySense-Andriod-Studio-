"""One-off: run the real PoultrySense detector/classifiers/Gemini on two stills.

Not part of the app. Produces a report for manual verification.
"""
import json
import os
import sys
import time

os.environ.setdefault("POULTRYSENSE_MONITORING", "0")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AI_DIR = os.path.dirname(SCRIPT_DIR)
if AI_DIR not in sys.path:
    sys.path.insert(0, AI_DIR)

import cv2
import numpy as np
from ultralytics import YOLO

import poultrysense_ai as ps

SAMPLES = [
    ("image_3_recumbent_grey", os.path.join(SCRIPT_DIR, "user_chicken_3.png")),
    ("image_4_walking_white", os.path.join(SCRIPT_DIR, "user_chicken_4.jpg")),
]


def crop_with_padding(image, box, pad=0.10):
    h, w = image.shape[:2]
    x1, y1, x2, y2 = [float(v) for v in box]
    bw, bh = x2 - x1, y2 - y1
    x1 = int(max(0, x1 - bw * pad))
    y1 = int(max(0, y1 - bh * pad))
    x2 = int(min(w, x2 + bw * pad))
    y2 = int(min(h, y2 + bh * pad))
    return image[y1:y2, x1:x2].copy(), [x1, y1, x2, y2]


def main():
    det_path = ps.get_model_path(ps.DET_MODELS)
    beh_path = ps.get_model_path(ps.BEHAVIOR_MODELS)
    hlth_path = ps.get_model_path(ps.HEALTH_MODELS)
    print("detector:", det_path)
    print("behavior:", beh_path)
    print("health:", hlth_path)
    print("gemini client:", "ready" if ps.gemini_escalator.client is not None else "unavailable")
    print("gemini model:", ps.gemini_escalator.model_name)

    detector = YOLO(det_path, task="detect")
    behavior = YOLO(beh_path, task="classify") if beh_path else None
    health = YOLO(hlth_path, task="classify") if hlth_path else None

    ps.reset_global_cooldown()
    report = []

    for sample_name, path in SAMPLES:
        print("\n" + "=" * 70)
        print("SAMPLE:", sample_name, "|", os.path.basename(path))
        image = cv2.imread(path)
        if image is None:
            print("  ERROR: could not read image")
            continue
        print("  size:", image.shape[1], "x", image.shape[0])

        det_conf_threshold = float(ps.DETECTION_CONF)
        print("  detector confidence threshold:", det_conf_threshold)
        det = detector.predict(source=image, imgsz=640, conf=det_conf_threshold, classes=[0], verbose=False)[0]
        boxes = det.boxes.xyxy.cpu().numpy() if det.boxes is not None else np.empty((0, 4))
        confs = det.boxes.conf.cpu().numpy() if det.boxes is not None else np.empty((0,))
        if len(boxes) == 0:
            det = detector.predict(source=image, imgsz=640, conf=0.20, classes=[0], verbose=False)[0]
            boxes = det.boxes.xyxy.cpu().numpy() if det.boxes is not None else np.empty((0, 4))
            confs = det.boxes.conf.cpu().numpy() if det.boxes is not None else np.empty((0,))
        print("  chickens detected:", len(boxes))
        if len(boxes) > 1:
            areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
            order = np.argsort(areas)[::-1]
            boxes, confs = boxes[order], confs[order]
            if os.environ.get("POULTRYSENSE_TEST_ALL", "0") != "1":
                boxes, confs = boxes[:1], confs[:1]
                print("  primary subject selected (largest box)")

        for index, (box, det_conf) in enumerate(zip(boxes, confs), 1):
            crop, padded_box = crop_with_padding(image, box)
            if crop.size == 0:
                continue
            track_id = 900 + len(report) + 1

            b_label, b_conf = "stand", 0.0
            if behavior is not None:
                b_res = behavior.predict(source=crop, imgsz=ps.CLASSIFIER_IMGSZ, device="cpu", verbose=False)[0]
                b_label = ps.BEHAVIOR_NAMES.get(int(b_res.probs.top1), "stand")
                b_conf = float(b_res.probs.data[int(b_res.probs.top1)])

            unhealthy_prob = 0.0
            health_probs = {}
            if health is not None:
                h_res = health.predict(source=crop, imgsz=ps.HEALTH_CLASSIFIER_IMGSZ, device="cpu", verbose=False)[0]
                if h_res.probs is not None and len(h_res.probs.data) >= 2:
                    health_probs = {
                        "Healthy": round(float(h_res.probs.data[0]), 4),
                        "Unhealthy": round(float(h_res.probs.data[1]), 4),
                    }
                    unhealthy_prob = float(h_res.probs.data[1])

            stats = {
                "observed_sec": 0.0,
                "rest_pct": 100.0 if b_label == "stand" else 0.0,
                "walk_pct": 100.0 if b_label == "walk" else 0.0,
                "feed_pct": 100.0 if b_label == "peck" else 0.0,
                "drink_pct": 0.0,
                "avg_motion": 0.0,
                "isolation_pct": 0.0,
                "continuous_inactivity_sec": 0.0,
            }
            baseline = {"feed_pct": 25.0, "rest_pct": 40.0, "walk_pct": 35.0}
            anomaly = ps.AnomalyDetectionEngine.compute_anomaly(
                stats, baseline, unhealthy_prob, is_isolated=False,
                stationary_sec=0.0, behavior_label=b_label,
            )

            flags = []
            if unhealthy_prob >= 0.5:
                flags.append(f"health classifier reports {unhealthy_prob*100:.1f}% unhealthy")
            else:
                flags.append(f"health classifier reports {unhealthy_prob*100:.1f}% unhealthy (visual check)")
            flags.append(f"behavior classifier: {b_label} ({b_conf*100:.1f}%)")

            snap = os.path.join(SCRIPT_DIR, f"gemini_{sample_name}_{index}.jpg")
            cv2.imwrite(snap, crop)

            print(f"  -- chicken {index}: det_conf={float(det_conf):.3f} box={[round(float(v),1) for v in padded_box]}")
            print(f"     behavior={b_label} ({b_conf*100:.1f}%)  health={health_probs}")
            print(f"     local anomaly={anomaly['anomaly_score']} tier={anomaly['anomaly_tier']} sub={anomaly['sub_scores']}")

            queued = ps.gemini_escalator.request_verdict_async(
                track_id=track_id,
                stats=stats,
                baseline=baseline,
                anomaly_info=anomaly,
                crop=crop,
                curr_time=time.time(),
                is_isolated=False,
                stationary_sec=0.0,
                snapshot_path=snap,
                abnormal_flags=flags,
                behavior_label=b_label,
            )
            print(f"     gemini queued: {queued}")

            verdict = None
            deadline = time.time() + 90
            while time.time() < deadline:
                verdict = ps.gemini_escalator.get_verdict(track_id)
                if verdict is not None:
                    break
                time.sleep(0.5)
            if verdict is None:
                print("     GEMINI: no verdict within 90s")
            else:
                print("     GEMINI VERDICT:", json.dumps({
                    "severity": verdict.get("severity"),
                    "tier": verdict.get("tier"),
                    "label": verdict.get("label"),
                    "anomaly_score": verdict.get("anomaly_score"),
                    "reason": verdict.get("reason"),
                    "farmer_action": verdict.get("farmer_action"),
                    "verdict_source": verdict.get("verdict_source"),
                    "gemini_evaluated": verdict.get("gemini_evaluated"),
                    "gemini_failure_reason": verdict.get("gemini_failure_reason"),
                }, ensure_ascii=False, indent=2))

            report.append({
                "sample": sample_name,
                "chicken_index": index,
                "detector_conf": round(float(det_conf), 3),
                "behavior": b_label,
                "behavior_conf": round(b_conf, 3),
                "health_probs": health_probs,
                "local_anomaly": anomaly,
                "gemini": verdict,
            })

    out = os.path.join(SCRIPT_DIR, "verification_report.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print("\nReport written:", out)


if __name__ == "__main__":
    main()
