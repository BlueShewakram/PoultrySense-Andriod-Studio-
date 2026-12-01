package com.example.poultrysense.ui.history

import android.content.Intent
import android.net.Uri
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.TextView
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.recyclerview.widget.RecyclerView
import com.example.poultrysense.R
import com.example.poultrysense.data.CheckupSessionManager
import com.example.poultrysense.data.ServerPreferences
import com.example.poultrysense.databinding.ItemHistoryBinding
import java.util.Locale

class HistoryAdapter(
    private var batches: List<CheckupSessionManager.BatchGroup>,
    private val onContinueBatch: (CheckupSessionManager.BatchGroup) -> Unit,
    private val onDoneBatch: (CheckupSessionManager.BatchGroup) -> Unit
) : RecyclerView.Adapter<HistoryAdapter.HistoryViewHolder>() {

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

        with(holder.binding) {
            tvBatchTitle.text = batch.batchName
            tvBatchBarnLocation.text = listOf(batch.barnName, batch.zoneName)
                .filter { it.isNotBlank() }
                .joinToString(" • ")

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
                btnContinueBatch.text = "Continue Day ${batch.latestDayNumber + 1}"
            }

            layoutBatchDays.removeAllViews()
            val inflater = LayoutInflater.from(ctx)

            for (day in batch.days) {
                val row = inflater.inflate(R.layout.item_history_day_row, layoutBatchDays, false)
                val tvDayTitle = row.findViewById<TextView>(R.id.tvDayTitle)
                val tvDayVerdict = row.findViewById<TextView>(R.id.tvDayVerdict)
                val tvDayMeta = row.findViewById<TextView>(R.id.tvDayMeta)
                val tvDayBaseline = row.findViewById<TextView>(R.id.tvDayBaseline)
                val tvDayVideoLink = row.findViewById<TextView>(R.id.tvDayVideoLink)

                val verdict = day.effectiveDayVerdict
                tvDayTitle.text = "Day ${day.dayNumber}"
                tvDayVerdict.text = verdict

                val verdictLower = verdict.lowercase(Locale.getDefault())
                when {
                    verdictLower.contains("critical") || verdictLower.contains("action") -> {
                        tvDayVerdict.setBackgroundResource(R.drawable.bg_critical_badge)
                        tvDayVerdict.setTextColor(ContextCompat.getColor(ctx, R.color.critical))
                    }
                    verdictLower.contains("monitor") || verdictLower.contains("warn") -> {
                        tvDayVerdict.setBackgroundResource(R.drawable.bg_warning_badge)
                        tvDayVerdict.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
                    }
                    else -> {
                        tvDayVerdict.setBackgroundResource(R.drawable.bg_healthy_badge)
                        tvDayVerdict.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
                    }
                }

                val durationLabel = if (day.durationSec >= 3600) {
                    String.format(Locale.getDefault(), "%.1fh recorded", day.durationSec / 3600.0)
                } else if (day.durationSec >= 60) {
                    String.format(Locale.getDefault(), "%.0fm recorded", day.durationSec / 60.0)
                } else {
                    "${day.durationHours}h target"
                }

                val dateTimeLabel = listOf(day.date, day.time).filter { it.isNotBlank() }.joinToString(" • ")
                tvDayMeta.text = "$dateTimeLabel • $durationLabel • ${day.totalFlock} birds • Health ${day.healthIndex}"

                val b = day.dayBaseline
                tvDayBaseline.text = if (b != null && b.sampleCount > 0) {
                    val baseLine = "Baseline: Walk ${b.walkPct}% • Peck ${b.peckPct}% • Rest ${b.restPct}% • Stand ${b.standPct}%"
                    if (b.verdictReason.isNotBlank()) "$baseLine\nVerdict: ${b.verdictReason}" else baseLine
                } else {
                    "Baseline: Health Index ${day.healthIndex} (${day.healthyCount}/${day.totalFlock} normal)"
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
                    }
                } else {
                    tvDayVideoLink.visibility = View.GONE
                }

                layoutBatchDays.addView(row)
            }

            btnContinueBatch.setOnClickListener { onContinueBatch(batch) }
            btnDoneBatch.setOnClickListener { onDoneBatch(batch) }
        }
    }

    override fun getItemCount(): Int = batches.size
}
