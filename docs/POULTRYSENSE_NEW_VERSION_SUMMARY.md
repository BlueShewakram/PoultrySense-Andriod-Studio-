# PoultrySense New Version — Summary & Testing Guide

## What Was Implemented

### 1. Monitor Tab: Scan Monitoring, Batch Selection & 1–7 Hour Duration
- **Scan Monitoring Button** (`fragment_monitor.xml`, `MonitorFragment.kt`):
  - Added the **Scan Monitoring** button inside `cardCheckupSession` (matching the previous on-demand scan placement).
  - Viewing the live camera feed no longer auto-starts a 0-minute session.
- **New Batch vs. Continue Previous Batch**:
  - Tapping **Scan Monitoring** checks active (non-completed) batches in History and lets the user choose **Start New Batch (Day 1)** or **Continue Previous Batch** (e.g., `Continue Batch #1 • Day 2`).
- **1–7 Hour Duration Picker**:
  - Users can select a target scan duration from **1 Hour to 7 Hours** (default: 4 Hours).
  - While active, the card displays the batch/day badge, elapsed timer, and a red **Stop Scanning** button.
  - Pressing **Stop Scanning** (or letting the timer finish) saves the day's **Baseline**, **Day Verdict**, and **Recorded Video** to History and Firebase RTDB.

### 2. Python AI Server (`poultrysense_ai/poultrysense_ai.py`)
- **Local Daily Video Recording**:
  - `_SessionVideoRecorder` records each scan session in a background thread to `poultrysense_ai/recordings/<batch_id>/day_<day>_<timestamp>.mp4` (~10 FPS so 4–7 hour sessions stay manageable without slowing down AI inference).
  - Served locally via `/recordings/<path:filename>`, with optional Firebase Storage upload when `POULTRYSENSE_FIREBASE_BUCKET` is configured.
- **Daily Baseline & Verdict**:
  - `/scan/start` accepts `batch_id`, `day_number`, and `duration_hours`.
  - `/scan/stop` computes `day_baseline` (`walk_pct`, `peck_pct`, `rest_pct`, `stand_pct`, `recumbent_pct`, `avg_motion`, `dominant_behavior`) and `day_verdict` (`Healthy`, `Monitor Closely`, `Action Needed`, `Critical Alert`).
- **Immediate Critical Immobility / Unable-to-Walk / Dead Alert**:
  - Sustained immobility (`stationary_sec >= CRITICAL_IMMOBILE_SEC` with `motion < 0.25` and recumbent/high unhealthy probability, or Gemini critical keywords like `"unable to walk"`, `"paralyz"`, `"dead"`, `"immobile"`) immediately triggers a Firebase RTDB alert, critical SMS, and high-priority Android push notification (`MainActivity.kt`), even outside a manual scan.

### 3. Organized History Tab (`HistoryFragment.kt`, `HistoryAdapter.kt`, `item_history.xml`)
- **Grouped by Batch & Day**:
  - History cards are organized by **Batch**, showing **Day 1, Day 2, Day 3...** in order.
  - Each Day row displays only the **Day #**, **Day Verdict** badge, **Baseline** behavior breakdown, and **▶ View Recorded Video** link (when available).
- **Batch Actions**:
  - **Continue Day N+1** jumps straight to the Monitor tab and opens the 1–7h duration picker for that batch's next day.
  - **Done Monitoring** marks the batch as completed so it is no longer offered as an active batch to continue.
- **Built-in Test Data Button (`Test Data`)**:
  - Added a **Test Data** button in the History header (`CheckupSessionManager.seedTestBatch`) to insert a sample Day 1 healthy baseline batch for testing without live chickens.

---

## How to Test Without Chickens
1. Open the **History** tab and tap **Test Data** in the top-right header.
2. Verify **Test Flock Batch** appears with **Day 1 • Healthy** and its behavioral baseline (`Walk 38.5% • Peck 24.0% • Rest 25.5% • Stand 12.0%`).
3. Test **Continue Monitoring**:
   - **Option A (from History)**: Tap **Continue Day 2** on the batch card → the app switches to **Monitor** and opens the **1–7 Hour** duration picker for **Day 2**.
   - **Option B (from Monitor)**: Go to **Monitor**, tap **Scan Monitoring**, and choose **Continue Test Flock Batch • Day 2**.
4. Pick any duration (e.g., 4 Hours), tap **Start Scanning**, wait a few seconds, then tap **Stop Scanning**.
5. Go back to **History** and verify **Day 2** is now saved under **Test Flock Batch**.
6. Tap **Done Monitoring** on the batch card to mark the batch **Completed**.
