I want you to fix this or change in the app:

1. # Improve history section
The problem in history section is that the only way to delete 1 history is to delete all history which is the  clear all. Put a delete option in each history, it can be a long press then it will ask "do you want to delete this?" then an option for yes and no.

2. # Improve PoultrySense Scan Monitoring and History Log Logic

The current Scan Monitoring and History Log logic needs improvement. Please review the existing implementation first, including the monitoring workflow, recording session management, Firebase Realtime Database structure, and History Log UI.

Implement the following changes while preserving the existing functionality of the application.

### 1. Daily Monitoring Logic

The monitoring system should organize records by monitoring day, not by the number of times the user starts or stops recording.

- When the user starts monitoring for the first time, create Day 1.
- When the user stops monitoring, save the current recording as a separate monitoring session under Day 1.
- If the user resumes monitoring on the same day, continue under Day 1 instead of creating Day 2.
- Every time the user stops and resumes monitoring, create a separate session within the same monitoring day.
- Only create Day 2 when the next calendar day begins.
- Repeat the same logic for subsequent days.

**Important:** A monitoring day represents a calendar day based on the Asia/Manila timezone (Philippine time), not a recording session.

### 2. Individual Monitoring Sessions

Each monitoring day should contain multiple recording sessions.

For every session, record and display:

- Session number (Session 1, Session 2, Session 3, etc.).
- Recording start time.
- Recording end time.
- Actual recorded duration.
- Expected or target monitoring duration.

For example:

Day 1 – December 4, 2026

- Session 1: 1:55 AM – 2:10 AM (15 minutes recorded).
- Session 2: 2:30 AM – 3:00 AM (30 minutes recorded).
- Session 3: 4:00 AM – 4:20 AM (20 minutes recorded).

Total recorded duration: 65 minutes.

Each session must retain its own recording information and results. Do not overwrite previous sessions when the user resumes monitoring.

### 3. Monitoring Target Duration

The system should properly track the expected monitoring duration and actual recorded duration.

- Each session should display its own actual recorded duration and target duration.
- The daily summary should calculate the combined actual recording duration from all sessions within that day.
- If the target is intended to apply to the entire day, track daily progress separately from individual session progress.
- Do not count stopped or inactive periods as recorded monitoring time.

### 4. History Log UI Improvements

Improve the History Log interface to make it organized, professional, and easy to understand.

Instead of displaying every session as a large separate card, use an expandable dropdown or accordion for each monitoring day.

Example layout:

**Batch #6 – Active – Day 1**

▼ Day 1 – December 4, 2026
- Total recorded: 65 minutes
- Sessions: 3
- Daily monitoring progress: 65 minutes / Target duration

  Session 1 – 15 minutes
  Session 2 – 30 minutes
  Session 3 – 20 minutes

▼ Day 2 – December 5, 2026
- Total recorded: 40 minutes
- Sessions: 2

  Session 1 – 25 minutes
  Session 2 – 15 minutes

Each day should be expandable and collapsible. When expanded, show its individual monitoring sessions and their respective details.

Keep the existing PoultrySense visual identity, green color scheme, typography, spacing, and mobile-friendly design.

### 5. Date and Day Transition Handling

Implement reliable date-based monitoring logic.

- Use Asia/Manila as the timezone when determining the monitoring date.
- If the user stops monitoring and resumes before midnight, continue the existing monitoring day.
- If the user resumes after midnight, create a new monitoring day.
- Ensure that sessions are assigned to the correct calendar date.
- Handle application restarts, camera disconnections, and interrupted recording sessions without creating duplicate daily logs.
- Do not automatically create a new day simply because the user clicks Continue.

If a recording crosses midnight, ensure its recorded data and duration are attributed to the appropriate calendar days.

### 6. Firebase Data Consistency

Review and update the existing Firebase Realtime Database implementation as needed.

- Store multiple sessions under their corresponding monitoring day.
- Preserve previously recorded sessions.
- Maintain accurate daily totals.
- Avoid duplicate daily records for the same batch and date.
- Ensure the History Log retrieves and displays the correct session and daily summary information.

Do not unnecessarily restructure unrelated Firebase data or break existing app functionality.

### 7. Important Implementation Requirements

Before making changes:

1. Inspect the existing monitoring and History Log implementation.
2. Identify why clicking Continue currently creates Day 2 even though Day 1 is still ongoing.
3. Review the existing Firebase data structure and determine the safest way to implement the changes.
4. Reuse existing functions and components where possible.
5. Preserve existing anomaly detection, chicken tracking, health analysis, recorded video access, and other monitoring features.
6. Avoid modifying unrelated parts of the application.

**Expected Result:** PoultrySense should organize monitoring records by calendar day, allow multiple independent recording sessions within each day, maintain accurate monitoring durations, and present everything in a clean, expandable History Log interface.

8. # Combined Anomaly and Health Summary

The anomaly detection and health assessment should use a cumulative summary rather than generating a completely separate final health summary for every recording session.

Expected behavior:

Individual recording sessions should retain their own recording details, including start time, end time, and actual duration.

The anomaly and health results should be accumulated and summarized across monitoring sessions and days.

Every time a recording session ends, update the combined summary using the available monitoring data.

Do not discard or overwrite previously collected anomaly and health results when a new session starts.

When a new monitoring day is added, include its results in the cumulative summary.

Combined Summary Display:

Examples:

Combined Summary (Day 1) – When only Day 1 has monitoring data.

Combined Summary (Days 1–2) – When Days 1 and 2 have monitoring data.

Combined Summary (Days 1–3) – When Days 1, 2, and 3 have monitoring data.