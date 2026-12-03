package com.example.poultrysense.ui.alerts

import android.graphics.Color
import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import androidx.fragment.app.Fragment
import androidx.lifecycle.lifecycleScope
import androidx.recyclerview.widget.LinearLayoutManager
import com.example.poultrysense.R
import com.example.poultrysense.data.AlertScope
import com.example.poultrysense.data.CheckupSessionManager
import com.example.poultrysense.data.ChickenTagHelper
import com.example.poultrysense.data.models.AlertSeverity
import com.example.poultrysense.data.models.FarmAlert
import com.example.poultrysense.data.models.ScanSession
import com.example.poultrysense.data.models.TierLabels
import com.example.poultrysense.databinding.FragmentAlertsBinding
import com.google.firebase.database.DataSnapshot
import com.google.firebase.database.DatabaseError
import com.google.firebase.database.DatabaseReference
import com.google.firebase.database.ValueEventListener
import kotlinx.coroutines.launch

/**
 * Alerts are scan-based (completed AI checkups) PLUS live AI verdicts pushed by
 * the Python vision engine to Firebase `active_alerts`. Both sources are merged
 * so the farmer sees live flagged birds even before a scan completes.
 */
class AlertsFragment : Fragment() {

    private var _binding: FragmentAlertsBinding? = null
    private val binding get() = _binding!!
    private lateinit var alertsAdapter: AlertGroupAdapter

    private var liveAlertListener: ValueEventListener? = null
    private var persistentAlertListener: ValueEventListener? = null
    private var liveAlertRef: DatabaseReference? = null
    private var persistentAlertRef: DatabaseReference? = null
    private val liveAlerts = mutableListOf<FarmAlert>()
    private val persistentAlerts = mutableListOf<FarmAlert>()

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        _binding = FragmentAlertsBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)
        alertsAdapter = AlertGroupAdapter(emptyList()) { alertToResolve ->
            val cid = alertToResolve.chickenId
            if (!cid.isNullOrBlank()) {
                try {
                    if (alertToResolve.id.startsWith("persistent-")) {
                        AlertScope.ref("persistent_alerts")
                            ?.child(cid)
                            ?.removeValue()
                    } else {
                        AlertScope.ref("active_alerts")
                            ?.child("chicken_$cid")
                            ?.removeValue()
                    }
                } catch (_: Exception) {}
            }
        }
        binding.rvAlerts.apply {
            layoutManager = LinearLayoutManager(context)
            adapter = alertsAdapter
        }
        binding.swipeRefreshLayout.setColorSchemeResources(R.color.primary)
        binding.swipeRefreshLayout.setOnRefreshListener {
            refreshAndRender()
            binding.swipeRefreshLayout.postDelayed({
                _binding?.swipeRefreshLayout?.let { it.isRefreshing = false }
            }, 500)
        }

        binding.btnClearAlerts.setOnClickListener {
            val ctx = context ?: return@setOnClickListener
            if (liveAlerts.isEmpty() && persistentAlerts.isEmpty()) {
                android.widget.Toast.makeText(ctx, "No live alerts to clear", android.widget.Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            com.google.android.material.dialog.MaterialAlertDialogBuilder(ctx)
                .setTitle("Clear Live Alerts?")
                .setMessage("This will dismiss all active AI vision alerts from the live feed.")
                .setNegativeButton("Cancel", null)
                .setPositiveButton("Clear All") { _, _ ->
                    try {
                        AlertScope.ref("active_alerts")?.removeValue()
                        AlertScope.ref("persistent_alerts")?.removeValue()
                        // Drop the last notification pointer too, so a stale
                        // verdict cannot re-notify after the list is cleared.
                        AlertScope.ref("diagnostic_verdicts")?.child("latest")?.removeValue()
                        liveAlerts.clear()
                        persistentAlerts.clear()
                        render()
                        android.widget.Toast.makeText(ctx, "Live alerts cleared", android.widget.Toast.LENGTH_SHORT).show()
                    } catch (_: Exception) {}
                }
                .show()
        }

        attachLiveAlertsListener()
        attachPersistentAlertsListener()
        refreshAndRender()
    }

    override fun onResume() {
        super.onResume()
        if (_binding != null) refreshAndRender()
    }

    private fun attachLiveAlertsListener() {
        try {
            val ref = AlertScope.ref("active_alerts") ?: return
            val listener = object : ValueEventListener {
                override fun onDataChange(snapshot: DataSnapshot) {
                    val parsed = mutableListOf<FarmAlert>()
                    for (child in snapshot.children) {
                        val verdict = child.value as? Map<*, *> ?: continue
                        val cid = (verdict["chicken_id"] as? Number)?.toInt()
                            ?: verdict["chicken_id"]?.toString()?.toIntOrNull()
                            ?: child.key?.substringAfter("chicken_")?.toIntOrNull()
                            ?: continue
                        val tier = verdict["anomaly_tier"]?.toString()
                            ?: verdict["tier"]?.toString().orEmpty()
                        val severity = verdict["severity"]?.toString().orEmpty()
                        val summary = verdict["gemini_summary"]?.toString()
                            ?: verdict["reason"]?.toString().orEmpty()
                        val reason = verdict["reason"]?.toString()
                            ?: summary
                        val score = (verdict["anomaly_score"] as? Number)?.toInt()
                            ?: verdict["anomaly_score"]?.toString()?.toIntOrNull()
                            ?: 0
                        val behavior = verdict["behavior"]?.toString().orEmpty()
                        val timestamp = verdict["timestamp"]?.toString().orEmpty()
                        val snapshotB64 = verdict["snapshot_b64"]?.toString()?.takeIf { it.isNotBlank() }
                        val tag = ChickenTagHelper.getTagInfo(cid)
                        val isHealthyText = summary.contains("no signs of illness", ignoreCase = true) ||
                            summary.contains("rather than pathological", ignoreCase = true) ||
                            summary.contains("normal physiological", ignoreCase = true) ||
                            reason.contains("no signs of illness", ignoreCase = true)
                        val isNormal = tier.equals("Normal", ignoreCase = true) ||
                            tier.equals("Healthy", ignoreCase = true) ||
                            severity.equals("Low", ignoreCase = true) ||
                            (isHealthyText && !severity.equals("Critical", ignoreCase = true) && !tier.equals("High Concern", ignoreCase = true))

                        // Cleared / Normal birds are not active alerts requiring intervention
                        if (isNormal) {
                            continue
                        }

                        val critical = (severity.equals("Critical", ignoreCase = true) ||
                            tier.equals("High Concern", ignoreCase = true)) &&
                            score >= 80
                        val alertSeverity = when {
                            critical -> AlertSeverity.CRITICAL
                            tier.equals("Suspicious", ignoreCase = true) ||
                                severity.equals("High", ignoreCase = true) ||
                                severity.equals("Medium", ignoreCase = true) ||
                                score >= 40 -> AlertSeverity.WARNING
                            else -> AlertSeverity.INFO
                        }
                        val description = buildString {
                            if (behavior.isNotBlank()) append("${behavior.replaceFirstChar { it.uppercase() }} • ")
                            append("Anomaly score $score/100")
                            if (summary.isNotBlank()) append("\n$summary")
                            else if (reason.isNotBlank()) append("\n$reason")
                        }
                        parsed.add(
                            FarmAlert(
                                id = "live-${child.key}",
                                severity = alertSeverity,
                                title = "Chicken #$cid • ${TierLabels.forTier(tier.ifBlank { "Needs Attention" })}",
                                description = description,
                                timeAgo = "Live",
                                timestamp = timestamp,
                                read = false,
                                isResolved = false,
                                chickenId = cid.toString(),
                                location = null,
                                tagColorName = tag.colorName,
                                tagColorHex = tag.colorHex,
                                tagNumber = tag.tagNumber,
                                isHistorical = false,
                                scanId = null,
                                snapshotB64 = snapshotB64
                            )
                        )
                    }
                    liveAlerts.clear()
                    liveAlerts.addAll(parsed)
                    if (_binding != null) render()
                }

                override fun onCancelled(error: DatabaseError) { /* ignore */ }
            }
            ref.addValueEventListener(listener)
            liveAlertListener = listener
            liveAlertRef = ref
        } catch (_: Exception) { }
    }

    private fun attachPersistentAlertsListener() {
        try {
            val ref = AlertScope.ref("persistent_alerts") ?: return
            val listener = object : ValueEventListener {
                override fun onDataChange(snapshot: DataSnapshot) {
                    val parsed = mutableListOf<FarmAlert>()
                    for (child in snapshot.children) {
                        val item = child.value as? Map<*, *> ?: continue
                        val identityId = item["identity_id"]?.toString()
                            ?: child.key?.takeIf { it.isNotBlank() }
                            ?: continue
                        val state = item["alert_state"]?.toString()
                            ?: item["state"]?.toString().orEmpty()
                        val severityText = item["severity"]?.toString().orEmpty()
                        val tier = item["anomaly_tier"]?.toString().orEmpty()
                        val label = item["identity_label"]?.toString().orEmpty()
                            .ifBlank { identityId }
                        val reason = item["reason"]?.toString().orEmpty()
                        val dataSufficient = item["data_sufficient"] as? Boolean ?: true
                        val reviewRequired = item["review_required"] as? Boolean ?: false
                        val timestamp = item["timestamp"]?.toString().orEmpty()

                        val severity = when {
                            severityText.equals("Critical", ignoreCase = true) -> AlertSeverity.CRITICAL
                            severityText.equals("High", ignoreCase = true) ||
                                severityText.equals("Medium", ignoreCase = true) -> AlertSeverity.WARNING
                            else -> AlertSeverity.INFO
                        }
                        val description = buildString {
                            append(reason.ifBlank { "Persistent monitoring: $state" })
                            if (!dataSufficient) {
                                append("\nNo recent observation — state preserved, not marked healthy.")
                            }
                            if (reviewRequired) {
                                append("\nNeeds review: bird has not been observed for over 24 hours.")
                            }
                        }
                        parsed.add(
                            FarmAlert(
                                id = "persistent-$identityId",
                                severity = severity,
                                title = "$label • ${TierLabels.forTier(tier.ifBlank { state })}",
                                description = description,
                                timeAgo = if (reviewRequired) "Needs review" else "Persistent",
                                timestamp = timestamp,
                                read = false,
                                isResolved = false,
                                chickenId = identityId,
                                isHistorical = false,
                                scanId = null
                            )
                        )
                    }
                    persistentAlerts.clear()
                    persistentAlerts.addAll(parsed)
                    if (_binding != null) render()
                }

                override fun onCancelled(error: DatabaseError) { /* ignore */ }
            }
            ref.addValueEventListener(listener)
            persistentAlertListener = listener
            persistentAlertRef = ref
        } catch (_: Exception) { }
    }

    private fun refreshAndRender() {
        render()
        viewLifecycleOwner.lifecycleScope.launch {
            CheckupSessionManager.refreshFromCloud(requireContext())
            if (_binding != null) render()
        }
    }

    private fun render() {
        val ctx = context ?: return
        val scanGroups = CheckupSessionManager.getCompletedSessions(ctx)
            .mapNotNull { buildScanGroup(it) }
            .toMutableList()

        // Prepend a live AI alerts group when the vision engine has flagged birds.
        val allLiveAlerts = liveAlerts + persistentAlerts
        if (allLiveAlerts.isNotEmpty()) {
            val liveGroup = AlertGroup(
                id = "live-ai-alerts",
                title = "Live AI Alerts",
                subtitle = "Flagged by the vision engine and persistent per-bird monitoring",
                countLabel = "${allLiveAlerts.size} flagged",
                stats = null,
                alerts = allLiveAlerts,
                emptyMessage = "No live alerts.",
                accentColor = Color.parseColor("#E53935"),
                isScan = false
            )
            scanGroups.add(0, liveGroup)
        }

        binding.tvAlertSummary.text = when {
            scanGroups.isEmpty() -> "No flagged birds in completed scans"
            scanGroups.size == 1 && allLiveAlerts.isEmpty() -> "1 scan with flagged birds"
            else -> "${scanGroups.size} alert group(s)"
        }

        val hasContent = scanGroups.isNotEmpty()
        binding.rvAlerts.visibility = if (hasContent) View.VISIBLE else View.GONE
        binding.tvEmptyAlerts.visibility = if (hasContent) View.GONE else View.VISIBLE
        binding.tvEmptyAlertsTitle.text = "No Scan Alerts"
        binding.tvEmptyAlertsSubtitle.text = "No completed scan has flagged birds yet"

        alertsAdapter.updateData(scanGroups)
    }

    private fun buildScanGroup(session: ScanSession): AlertGroup? {
        val flaggedDetails = session.safeChickenDetails.filter {
            val tier = it.anomalyTier.orEmpty()
            (tier.isNotBlank() && tier != "Normal") || it.anomalyScore >= 40
        }

        val alerts = if (flaggedDetails.isNotEmpty()) {
            flaggedDetails.map { detail -> buildScanChickenAlert(session, detail) }
        } else if (session.illCount > 0) {
            listOf(
                FarmAlert(
                    id = "scan-${session.id}-summary",
                    severity = AlertSeverity.CRITICAL,
                    title = "${session.illCount} bird(s) flagged",
                    description = "This scan recorded flagged birds but not per-bird details. Open History to review the scan totals.",
                    timeAgo = session.time,
                    timestamp = session.loggedAt,
                    read = true,
                    isResolved = true,
                    location = session.barnDisplayName,
                    isHistorical = true,
                    scanId = session.id
                )
            )
        } else {
            return null
        }

        return AlertGroup(
            id = "scan-${session.id}",
            title = session.sessionNumber,
            subtitle = "${session.loggedAt} • ${session.barnDisplayName}",
            countLabel = "${session.illCount} flagged",
            stats = "${session.totalFlock} scanned • ${session.healthyCount} healthy • ${session.illCount} flagged • Health ${session.healthIndex}",
            alerts = alerts,
            emptyMessage = "No flagged birds in this scan.",
            accentColor = Color.parseColor("#1976D2"),
            isScan = true
        )
    }

    private fun buildScanChickenAlert(
        session: ScanSession,
        detail: com.example.poultrysense.data.models.ChickenSessionDetail
    ): FarmAlert {
        val tag = ChickenTagHelper.getTagInfo(detail.chickenId)
        val tier = detail.anomalyTier?.ifBlank { "Needs Attention" } ?: "Needs Attention"
        val isNormal = tier.equals("Normal", ignoreCase = true) || tier.equals("Healthy", ignoreCase = true)
        val critical = !isNormal && (
            tier.equals("High Concern", ignoreCase = true) ||
            detail.anomalyTier?.equals("High Concern", ignoreCase = true) == true
        ) && detail.anomalyScore >= 80
        val alertSeverity = when {
            isNormal -> AlertSeverity.INFO
            critical -> AlertSeverity.CRITICAL
            else -> AlertSeverity.WARNING
        }
        val behavior = (detail.behavior?.ifBlank { "Abnormal behavior" } ?: "Abnormal behavior")
            .replaceFirstChar { it.uppercase() }
        val description = buildString {
            append("${behavior} • Anomaly score ${detail.anomalyScore}/100")
            detail.geminiSummary?.takeIf { it.isNotBlank() }?.let {
                append("\n${it}")
            }
        }

        return FarmAlert(
            id = "scan-${session.id}-chicken-${detail.chickenId}",
            severity = alertSeverity,
            title = "Chicken #${detail.chickenId} • ${TierLabels.forTier(tier)}",
            description = description,
            timeAgo = session.time,
            timestamp = session.loggedAt,
            read = true,
            isResolved = true,
            chickenId = detail.chickenId.toString(),
            location = session.barnDisplayName,
            tagColorName = tag.colorName,
            tagColorHex = tag.colorHex,
            tagNumber = tag.tagNumber,
            isHistorical = true,
            scanId = session.id
        )
    }

    override fun onDestroyView() {
        super.onDestroyView()
        liveAlertListener?.let {
            try { liveAlertRef?.removeEventListener(it) } catch (_: Exception) { }
        }
        liveAlertListener = null
        liveAlertRef = null
        persistentAlertListener?.let {
            try { persistentAlertRef?.removeEventListener(it) } catch (_: Exception) { }
        }
        persistentAlertListener = null
        persistentAlertRef = null
        _binding = null
    }
}