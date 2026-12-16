# Improve PoultrySense Monitoring Logic: Individual Behavioral Baseline and Anomaly Detection

Fix and improve the existing monitoring logic of PoultrySense. The current anomaly detection approach should no longer rely primarily on fixed time intervals, such as flagging a chicken because it has not moved for 5, 15, or 30 minutes.

The system must implement an **Individual Behavioral Baseline System** that learns the normal behavior of each identified chicken and uses its historical behavioral patterns as the primary reference for detecting potential health anomalies.

## 1. Remove Fixed-Minute-Based Anomaly Detection

The system must not automatically classify a chicken as anomalous simply because it has been resting, standing, or not moving for a certain number of minutes.

Different chickens have different normal behavioral patterns. Some chickens naturally rest more frequently, while others are more active.

Therefore:
- Do not use fixed inactivity durations as the primary anomaly detection criteria.
- Do not classify normal resting behavior as a health anomaly.
- Do not assume that every chicken has the same activity level.
- Evaluate behavioral changes based on the individual chicken's established baseline.
- Consider the overall behavioral pattern rather than isolated moments of inactivity.

Time-based observations can still be collected as supporting data, but they must not independently determine the anomaly classification.

## 2. Implement Individual Chicken Behavioral Baselines

Every identified chicken must have its own behavioral history and baseline.

During monitoring, continuously collect and record behavioral observations for each chicken, including:

- Movement and activity levels.
- Walking frequency and movement patterns.
- Standing behavior.
- Resting and lying behavior.
- Distance from the flock.
- Isolation or separation behavior.
- Changes in activity patterns throughout the monitoring session.

Use these observations to establish each chicken's normal behavioral profile.

For example:

- Chicken #1: Naturally has lower movement activity and rests frequently.
- Chicken #2: Normally has higher movement activity and walks frequently.
- Chicken #3: Usually stays close to the flock and rarely isolates itself.

These differences must be learned by the system. A behavior that is normal for one chicken should not automatically be considered abnormal for another.

## 3. Daily Monitoring and Baseline Collection

Monitoring must be organized by day, not by minutes.

Each monitoring day should contain approximately 4–7 hours of observation.

A monitoring day requires at least 4 hours of actual monitoring. Sessions shorter than that are saved as history but do not count as a baseline day, and they are never used to judge an anomaly. The Android app can resume the same day so multiple sessions accumulate toward the 4-hour minimum.

During each monitoring session:

1. Identify the chickens being monitored.
2. Maintain their existing identification numbers consistently.
3. Collect behavioral observations throughout the monitoring period.
4. Analyze their activity and behavioral patterns.
5. Save the collected observations under the corresponding chicken ID and monitoring day.
6. Update their individual behavioral baseline using reliable observations.
7. Compare their current behavior with their previously established baseline.

The system must preserve historical records across multiple monitoring days.

For example:

- Day 1: Initial behavioral observation and baseline collection.
- Day 2: Collect new observations and compare them with Day 1.
- Day 3: Compare current behavior with the established historical baseline and previous days.
- Subsequent days: Continue learning and refining each chicken's normal behavioral patterns.

Important: The first monitoring day should primarily establish the initial baseline. The system must not immediately assume that the first day's observations are sufficient to establish a reliable long-term behavioral profile.

As additional monitoring days become available, the system should improve its understanding of each chicken's normal behavior.

## 4. Baseline-Based Anomaly Detection

The system must compare a chicken's current behavioral patterns against its own established baseline.

An anomaly should be considered when there are meaningful deviations from the chicken's normal behavioral patterns.

Examples include:

- A normally active chicken consistently demonstrates unusually low movement.
- A chicken that normally stays with the flock begins spending significantly more time isolated.
- A chicken demonstrates a noticeable increase or decrease in resting behavior compared with its usual pattern.
- A chicken shows multiple unusual behavioral changes compared with its historical observations.
- A chicken demonstrates a persistent behavioral change across monitoring sessions or consecutive days.

The system should evaluate the magnitude, consistency, frequency, and combination of behavioral deviations.

A single unusual observation must not automatically trigger a critical classification.

The system should distinguish between:
- Normal individual behavioral variation.
- Temporary behavioral changes.
- Repeated or persistent behavioral deviations.
- Multiple behavioral indicators that collectively suggest a potential health concern.

## 5. Baseline Updating and Reliability

The baseline must continuously improve as additional daily monitoring records are collected.

However, implement safeguards:

- Do not automatically incorporate suspected anomalous behavior into the normal baseline.
- Do not allow temporary unusual behavior to immediately redefine normal behavior.
- Preserve historical baseline records.
- Maintain separate records for current observations and established normal behavior.
- Account for missing observations, tracking interruptions, and incomplete monitoring sessions.
- Only update the established baseline using observations considered sufficiently reliable and representative of normal behavior.

The system should also track baseline reliability. If there is insufficient historical data, it should indicate that the chicken's baseline is still being established rather than making an unreliable anomaly classification.

## 6. Anomaly Classification

Modify the existing classification logic so that it uses behavioral deviation from the individual baseline rather than fixed inactivity thresholds.

The system should retain the existing classification structure:

- Healthy: Behavior is generally consistent with the chicken's established baseline.
- Warning: Noticeable behavioral deviations have been observed and require continued monitoring.
- Critical: Multiple significant or persistent behavioral deviations indicate a stronger potential health concern.

Classification must consider individual behavioral history, deviation severity, consistency, and supporting behavioral indicators.

Do not diagnose Newcastle Disease, Avian Influenza, or any other specific disease based solely on computer vision behavior. The system identifies potential behavioral health anomalies that may require further observation or veterinary assessment.

## 7. Daily Reports and Combined Behavioral Analysis

Each monitoring day must have its own saved behavioral records and baseline information.

The system must also generate a combined behavioral summary that considers the chicken's historical observations across monitoring days.

For example:

- Combined Summary (Day 1)
- Combined Summary (Days 1–2)
- Combined Summary (Days 1–3)

The combined summary should include:

- Chicken ID.
- Established normal behavioral profile.
- Current behavioral observations.
- Changes compared with previous monitoring days.
- Significant behavioral deviations.
- Baseline reliability.
- Current classification.
- Explanation of why the chicken was classified as Healthy, Warning, or Critical.

The report must explain the behavioral evidence behind each classification instead of simply displaying an anomaly label.

## 8. Important Implementation Requirements

Before modifying the system:

1. Inspect the existing monitoring architecture and anomaly detection implementation.
2. Identify the existing behavioral metrics, tracking logic, database structure, and daily monitoring records.
3. Preserve existing functionalities that are not related to this change.
4. Integrate the individual baseline system into the existing architecture rather than creating an unrelated monitoring implementation.
5. Ensure that individual chicken IDs remain consistent across monitoring days.
6. Ensure that baseline records are associated with the correct chicken ID.
7. Ensure that monitoring interruptions and resumed sessions do not create incorrect baseline records.
8. Maintain compatibility with the existing Android application, Python AI server, and Firebase Realtime Database implementation.

Do not simply change the displayed classification labels. Actually modify the underlying behavioral analysis, baseline storage, comparison logic, and anomaly classification.

**Main objective:** Transform PoultrySense from a fixed-minute-based anomaly detection system into an individual, baseline-driven chicken behavioral monitoring system that learns each chicken's normal behavior through daily 4–7-hour monitoring sessions and identifies meaningful deviations from its established behavioral patterns.