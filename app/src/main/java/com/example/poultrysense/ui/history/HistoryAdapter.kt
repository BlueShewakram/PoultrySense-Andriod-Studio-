package com.example.poultrysense.ui.history

import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.view.HapticFeedbackConstants
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.recyclerview.widget.RecyclerView
import com.example.poultrysense.R
import com.example.poultrysense.data.CheckupSessionManager
import com.example.poultrysense.data.MonitoringCalendar
import com.example.poultrysense.data.ServerPreferences
import com.example.poultrysense.data.models.MonitoringDayGroup
import com.example.poultrysense.data.models.ScanSession
import com.example.poultrysense.databinding.ItemHistoryBinding
import java.util.Locale
import kotlin.math.roundToInt

class HistoryAdapter(
    private var batches: List<CheckupSessionManager.BatchGroup>,
    private val onContinueBatch: (CheckupSessionManager.BatchGroup) -> Unit,
    private val onDoneBatch: (CheckupSessionManager.BatchGroup) -> Unit,
    private val onLongPressBatch: (CheckupSessionManager.BatchGroup) -> Unit,
    private val onLongPressDay: (CheckupSessionManager.BatchGroup, MonitoringDayGroup) -> Unit,
    private val onLongPressSession: (CheckupSessionManager.BatchGroup, MonitoringDayGroup, ScanSession) -> Unit
) : RecyclerView.Adapter<HistoryAdapter.HistoryViewHolder>() {

    private val expandedDayStates = mutableMapOf<String, Boolean>()

    class HistoryViewHolder(val binding: ItemHistoryBinding) : RecyclerView.ViewHolder(binding.root)

    fun updateData(newBatches: List<CheckupSessionManager.BatchGroup>) {
        batches = newBatches
        notifyDataSetChanged()
    }

    override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): HistoryViewHolder {
        val binding = ItemHistoryBinding.inflate(LayoutInflater.from(parent.context), parent, false)
        return HistoryViewHolder(binding)
    }

    override fun onBindViewHolder(holder: HistoryViewHolder, position: Int) {
        val batch = batches[position]
        val ctx = holder.itemView.context
        val todayKey = MonitoringCalendar.currentManilaDateKey()

        holder.itemView.isLongClickable = true
        holder.itemView.setOnLongClickListener { view ->
            view.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
            onLongPressBatch(batch)
            true
        }

        with(holder.binding) {
            tvBatchTitle.text = batch.batchName
            tvBatchBarnLocation.text = listOf(batch.barnName, batch.zoneName)
                .filter { it.isNotBlank() }
                .joinToString(" • ")

            val todayDay = batch.days.firstOrNull { it.dateKey == todayKey }
            val continueTargetDay = todayDay?.dayNumber ?: (batch.latestDayNumber + 1)

            if (batch.isCompleted) {
                tvBatchStatusBadge.text = "Completed • ${batch.days.size} Day(s)"
                tvBatchStatusBadge.setBackgroundResource(R.drawable.bg_date_chip)
                tvBatchStatusBadge.setTextColor(ContextCompat.getColor(ctx, R.color.text_muted))
                layoutBatchActions.visibility = View.GONE
            } else {
                tvBatchStatusBadge.text = "Active • Day ${batch.latestDayNumber}"
                tvBatchStatusBadge.setBackgroundResource(R.drawable.bg_healthy_badge)
                tvBatchStatusBadge.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
                layoutBatchActions.visibility = View.VISIBLE
                btnContinueBatch.text = "Continue Day $continueTargetDay"
            }

            layoutBatchDays.removeAllViews()
            val inflater = LayoutInflater.from(ctx)

<<<<<<< HEAD
            for (day in batch.days) {
                val row = inflater.inflate(R.layout.item_history_day_row, layoutBatchDays, false)
                val tvDayTitle = row.findViewById<TextView>(R.id.tvDayTitle)
                val tvDayVerdict = row.findViewById<TextView>(R.id.tvDayVerdict)
                val tvDayMeta = row.findViewById<TextView>(R.id.tvDayMeta)
                val tvDayBaseline = row.findViewById<TextView>(R.id.tvDayBaseline)
                val tvDayFlagged = row.findViewById<TextView>(R.id.tvDayFlagged)
                val tvDayVideoLink = row.findViewById<TextView>(R.id.tvDayVideoLink)
=======
            batch.days.forEachIndexed { dayIndex, day ->
                val dayRow = inflater.inflate(R.layout.item_history_day_row, layoutBatchDays, false)
                val layoutDayHeader = dayRow.findViewById<LinearLayout>(R.id.layoutDayHeader)
                val tvDayChevron = dayRow.findViewById<TextView>(R.id.tvDayChevron)
                val tvDayTitle = dayRow.findViewById<TextView>(R.id.tvDayTitle)
                val tvDayVerdict = dayRow.findViewById<TextView>(R.id.tvDayVerdict)
                val tvDayMeta = dayRow.findViewById<TextView>(R.id.tvDayMeta)
                val tvDayProgressLabel = dayRow.findViewById<TextView>(R.id.tvDayProgressLabel)
                val progressDayTarget = dayRow.findViewById<ProgressBar>(R.id.progressDayTarget)
                val tvDayBaseline = dayRow.findViewById<TextView>(R.id.tvDayBaseline)
                val layoutDaySessions = dayRow.findViewById<LinearLayout>(R.id.layoutDaySessions)
>>>>>>> ce8dcfc (new updated)

                tvDayTitle.text = "Day ${day.dayNumber} – ${day.displayDate}"
                applyVerdictBadge(ctx, tvDayVerdict, day.dayVerdict)

                val totalRecordedStr = MonitoringCalendar.formatDuration(day.totalRecordedSec)
                val sessWord = if (day.sessions.size == 1) "1 session" else "${day.sessions.size} sessions"
                tvDayMeta.text = "Total recorded: $totalRecordedStr • $sessWord"

                val recordedMins = (day.totalRecordedSec / 60.0).roundToInt()
                val targetMins = day.dailyTargetMinutes.coerceAtLeast(1)
                val targetStr = MonitoringCalendar.formatTargetDuration(targetMins)
                val progressDisplay = if (day.totalRecordedSec > 0.0 && recordedMins == 0) {
                    MonitoringCalendar.formatDurationCompact(day.totalRecordedSec)
                } else {
                    "$recordedMins min"
                }
                tvDayProgressLabel.text = "Daily progress: $progressDisplay / $targetStr"
                progressDayTarget.max = targetMins
                progressDayTarget.progress = recordedMins.coerceIn(0, targetMins)

                val b = day.aggregatedBaseline
                val birdSummary = "${day.totalFlockObserved} birds (${day.healthyCount} normal, ${day.flaggedCount} flagged) • Health ${day.healthIndex}"
                tvDayBaseline.text = if (b != null && b.sampleCount > 0) {
                    val baseLine = "$birdSummary\nBaseline: Walk ${b.walkPct}% • Peck ${b.peckPct}% • Rest ${b.restPct}% • Stand ${b.standPct}%"
                    if (day.verdictReason.isNotBlank()) "$baseLine\nVerdict: ${day.verdictReason}" else baseLine
                } else {
                    if (day.verdictReason.isNotBlank()) "$birdSummary\n${day.verdictReason}" else birdSummary
                }

<<<<<<< HEAD
                val flagged = day.safeChickenDetails
                    .filter { detail ->
                        val tier = detail.anomalyTier.orEmpty()
                        (tier.isNotBlank() &&
                            !tier.equals("Normal", ignoreCase = true) &&
                            !tier.equals("Healthy", ignoreCase = true)) ||
                            detail.anomalyScore >= 40
                    }
                    .sortedByDescending { it.anomalyScore }

                if (flagged.isEmpty()) {
                    tvDayFlagged.visibility = View.GONE
                } else {
                    tvDayFlagged.visibility = View.VISIBLE
                    tvDayFlagged.text = buildString {
                        append("Flagged in this scan:")
                        flagged.forEach { detail ->
                            val tier = detail.anomalyTier?.takeIf { it.isNotBlank() } ?: "Needs Attention"
                            append("\n• Chicken #${detail.chickenId} — $tier")
                            if (detail.anomalyScore > 0) {
                                append(" • ${detail.anomalyScore}/100")
                            }
                            val behavior = detail.behavior
                                ?.replaceFirstChar { it.uppercase() }
                                ?.takeIf { it.isNotBlank() }
                            if (behavior != null) {
                                append(" • $behavior")
                            }
                            val summary = detail.geminiSummary?.trim().orEmpty()
                            if (summary.isNotBlank()) {
                                append("\n   $summary")
                            }
                        }
                    }
                }

                val rawVidUrl = day.videoUrl.ifBlank {
                    if (day.videoPath.isNotBlank()) "/recordings/${day.videoPath}" else ""
                }
                if (rawVidUrl.isNotBlank()) {
                    tvDayVideoLink.visibility = View.VISIBLE
                    tvDayVideoLink.setOnClickListener {
                        val fullUrl = if (rawVidUrl.startsWith("http")) {
                            rawVidUrl
                        } else {
                            val base = ServerPreferences.getBaseUrl(ctx).trimEnd('/')
                            "$base$rawVidUrl"
                        }
                        try {
                            ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(fullUrl)))
                        } catch (_: Exception) {
                            Toast.makeText(
                                ctx,
                                "Cannot open video right now. Make sure your AI Hub PC is online on the same Wi-Fi.",
                                Toast.LENGTH_LONG
                            ).show()
                        }
=======
                // Populate individual sessions inside this monitoring day
                layoutDaySessions.removeAllViews()
                for (session in day.sessions) {
                    val sessionRow = inflater.inflate(R.layout.item_history_session_row, layoutDaySessions, false)
                    bindSessionRow(ctx, sessionRow, session)
                    sessionRow.setOnLongClickListener { view ->
                        view.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
                        onLongPressSession(batch, day, session)
                        true
>>>>>>> ce8dcfc (new updated)
                    }
                    layoutDaySessions.addView(sessionRow)
                }

                val expandKey = "${batch.batchId}|${day.dateKey}"
                val defaultExpanded = (dayIndex == batch.days.lastIndex)
                val isExpanded = expandedDayStates[expandKey] ?: defaultExpanded

                fun renderExpandState(expanded: Boolean) {
                    tvDayChevron.text = if (expanded) "▼" else "▶"
                    layoutDaySessions.visibility = if (expanded) View.VISIBLE else View.GONE
                }
                renderExpandState(isExpanded)

                layoutDayHeader.setOnClickListener {
                    val next = !(expandedDayStates[expandKey] ?: defaultExpanded)
                    expandedDayStates[expandKey] = next
                    renderExpandState(next)
                }

                val dayLongClick = View.OnLongClickListener { view ->
                    view.performHapticFeedback(HapticFeedbackConstants.LONG_PRESS)
                    onLongPressDay(batch, day)
                    true
                }
                layoutDayHeader.setOnLongClickListener(dayLongClick)
                dayRow.setOnLongClickListener(dayLongClick)

                layoutBatchDays.addView(dayRow)
            }

            bindBatchConclusion(holder, batch)

            btnContinueBatch.setOnClickListener { onContinueBatch(batch) }
            btnDoneBatch.setOnClickListener { onDoneBatch(batch) }
        }
    }

    private fun bindSessionRow(
        ctx: android.content.Context,
        sessionRow: View,
        session: ScanSession
    ) {
        val tvSessionTitle = sessionRow.findViewById<TextView>(R.id.tvSessionTitle)
        val tvSessionTimeRange = sessionRow.findViewById<TextView>(R.id.tvSessionTimeRange)
        val tvSessionVerdict = sessionRow.findViewById<TextView>(R.id.tvSessionVerdict)
        val tvSessionDuration = sessionRow.findViewById<TextView>(R.id.tvSessionDuration)
        val tvSessionDetails = sessionRow.findViewById<TextView>(R.id.tvSessionDetails)
        val tvSessionVideoLink = sessionRow.findViewById<TextView>(R.id.tvSessionVideoLink)

        val idx = session.sessionIndexInDay.coerceAtLeast(1)
        tvSessionTitle.text = "Session $idx"

        val startTxt = session.effectiveStartTimeText
        val endTxt = session.effectiveEndTimeText
        tvSessionTimeRange.text = when {
            startTxt.isNotBlank() && endTxt.isNotBlank() && startTxt != endTxt -> "$startTxt – $endTxt"
            endTxt.isNotBlank() -> endTxt
            startTxt.isNotBlank() -> startTxt
            else -> "--"
        }

        applyVerdictBadge(ctx, tvSessionVerdict, session.effectiveDayVerdict)

        val recordedLabel = MonitoringCalendar.formatDuration(session.effectiveDurationSec)
        val targetLabel = MonitoringCalendar.formatTargetDuration(session.effectiveTargetMinutes)
        tvSessionDuration.text = "Recorded: $recordedLabel • Target: $targetLabel"

        val b = session.dayBaseline
        val birdsPart = "${session.totalFlock} birds (${session.healthyCount} normal, ${session.illCount} flagged) • Health ${session.healthIndex}"
        tvSessionDetails.text = if (b != null && b.sampleCount > 0) {
            "$birdsPart\nWalk ${b.walkPct}% • Peck ${b.peckPct}% • Rest ${b.restPct}% • Stand ${b.standPct}%"
        } else {
            birdsPart
        }

        val rawVidUrl = session.videoUrl.ifBlank {
            if (session.videoPath.isNotBlank()) "/recordings/${session.videoPath}" else ""
        }
        if (rawVidUrl.isNotBlank()) {
            tvSessionVideoLink.visibility = View.VISIBLE
            tvSessionVideoLink.setOnClickListener {
                val fullUrl = if (rawVidUrl.startsWith("http")) {
                    rawVidUrl
                } else {
                    val base = ServerPreferences.getBaseUrl(ctx).trimEnd('/')
                    "$base$rawVidUrl"
                }
                try {
                    ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(fullUrl)))
                } catch (_: Exception) {
                    Toast.makeText(
                        ctx,
                        "Cannot open video right now. Make sure your AI Hub PC is online on the same Wi-Fi.",
                        Toast.LENGTH_LONG
                    ).show()
                }
            }
        } else {
            tvSessionVideoLink.visibility = View.GONE
        }
    }

    private fun applyVerdictBadge(
        ctx: android.content.Context,
        badgeView: TextView,
        verdict: String
    ) {
        badgeView.text = verdict
        val lower = verdict.lowercase(Locale.getDefault())
        when {
            lower.contains("critical") || lower.contains("action") -> {
                badgeView.setBackgroundResource(R.drawable.bg_critical_badge)
                badgeView.setTextColor(ContextCompat.getColor(ctx, R.color.critical))
            }
            lower.contains("monitor") || lower.contains("warn") -> {
                badgeView.setBackgroundResource(R.drawable.bg_warning_badge)
                badgeView.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
            }
            else -> {
                badgeView.setBackgroundResource(R.drawable.bg_healthy_badge)
                badgeView.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
            }
        }
    }

    private fun bindBatchConclusion(
        holder: HistoryViewHolder,
        batch: CheckupSessionManager.BatchGroup
    ) {
        val ctx = holder.itemView.context
        if (batch.days.isEmpty()) {
            holder.binding.cardBatchConclusion.visibility = View.GONE
            return
        }
        holder.binding.cardBatchConclusion.visibility = View.VISIBLE

        val summary = batch.combinedSummary
        val totalRecordedLabel = MonitoringCalendar.formatDuration(summary.totalRecordedSec)
        val avgText = summary.avgBaseline?.takeIf { it.sampleCount > 0 }?.let { b ->
            "\nOverall Avg: Walk ${b.walkPct}% • Peck ${b.peckPct}% • Rest ${b.restPct}% • Stand ${b.standPct}%"
        } ?: ""

        holder.binding.tvBatchConclusionTitle.text = summary.title
        holder.binding.tvBatchConclusionBody.text =
            "${summary.perDayTimeline}\n" +
                "Total Monitoring: $totalRecordedLabel • ${summary.totalSessions} session(s) • " +
                "${summary.totalFlockObserved} bird(s) (${summary.flaggedBirdCount} flagged)$avgText\n" +
                summary.conclusionLine

        val verdictLower = summary.overallVerdict.lowercase(Locale.getDefault())
        when {
            verdictLower.contains("critical") || verdictLower.contains("action") -> {
                holder.binding.cardBatchConclusion.setCardBackgroundColor(Color.parseColor("#FEF2F2"))
                holder.binding.cardBatchConclusion.strokeColor = Color.parseColor("#FECACA")
                holder.binding.tvBatchConclusionTitle.setTextColor(ContextCompat.getColor(ctx, R.color.critical))
            }
            verdictLower.contains("monitor") -> {
                holder.binding.cardBatchConclusion.setCardBackgroundColor(Color.parseColor("#FFFBEB"))
                holder.binding.cardBatchConclusion.strokeColor = Color.parseColor("#FDE68A")
                holder.binding.tvBatchConclusionTitle.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
            }
            else -> {
                holder.binding.cardBatchConclusion.setCardBackgroundColor(Color.parseColor("#F0FDF4"))
                holder.binding.cardBatchConclusion.strokeColor = Color.parseColor("#BBF7D0")
                holder.binding.tvBatchConclusionTitle.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
            }
        }
    }

    override fun getItemCount(): Int = batches.size
}
