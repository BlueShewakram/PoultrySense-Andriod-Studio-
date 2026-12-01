package com.example.poultrysense.ui.history

import android.os.Bundle
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import androidx.fragment.app.Fragment
import androidx.lifecycle.lifecycleScope
import androidx.recyclerview.widget.LinearLayoutManager
import com.example.poultrysense.R
import com.example.poultrysense.data.CheckupSessionManager
import com.example.poultrysense.data.FarmZoneManager
import com.example.poultrysense.data.models.ScanSession
import com.example.poultrysense.databinding.DialogConfirmActionBinding
import com.example.poultrysense.databinding.FragmentHistoryBinding
import com.example.poultrysense.ui.MainActivity
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.chip.Chip
import kotlinx.coroutines.launch

class HistoryFragment : Fragment() {

    private var _binding: FragmentHistoryBinding? = null
    private val binding get() = _binding!!
    private lateinit var historyAdapter: HistoryAdapter
    private var allSessions: List<ScanSession> = emptyList()
    private var allBatches: List<CheckupSessionManager.BatchGroup> = emptyList()
    private var selectedBarnFilter: String = ALL_FILTER
    private val barnChipIds = mutableMapOf<Int, String>()

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        _binding = FragmentHistoryBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)

        historyAdapter = HistoryAdapter(
            batches = emptyList(),
            onContinueBatch = { batch ->
                val ctx = context ?: return@HistoryAdapter
                if (CheckupSessionManager.isSessionActive(ctx)) {
                    android.widget.Toast.makeText(
                        ctx,
                        "A scan is already running on the Monitor tab. Stop it first before starting Day ${batch.latestDayNumber + 1}.",
                        android.widget.Toast.LENGTH_LONG
                    ).show()
                    return@HistoryAdapter
                }
                CheckupSessionManager.setPendingContinueBatchId(ctx, batch.batchId)
                (activity as? MainActivity)?.navigateToTab(R.id.navigation_monitor)
            },
            onDoneBatch = { batch ->
                val ctx = context ?: return@HistoryAdapter
                val dialog = BottomSheetDialog(ctx)
                val sheet = DialogConfirmActionBinding.inflate(layoutInflater)
                dialog.setContentView(sheet.root)
                sheet.tvConfirmTitle.text = "Finish ${batch.batchName}?"
                sheet.tvConfirmSubtitle.text = "${batch.days.size} day(s) recorded • ${batch.barnName}"
                sheet.tvConfirmMessage.text =
                    "Once marked done, you won't be able to add more days to this batch, " +
                        "but all daily baselines and recorded videos will stay saved in History."
                sheet.cardConfirmWarning.visibility = View.GONE
                sheet.btnConfirmNegative.text = "Cancel"
                sheet.btnConfirmPositive.text = "Done Monitoring"
                sheet.btnConfirmNegative.setOnClickListener { dialog.dismiss() }
                sheet.btnConfirmPositive.setOnClickListener {
                    dialog.dismiss()
                    CheckupSessionManager.markBatchCompleted(ctx, batch.batchId)
                    loadSessions()
                    android.widget.Toast.makeText(ctx, "${batch.batchName} marked completed", android.widget.Toast.LENGTH_SHORT).show()
                }
                dialog.show()
            }
        )

        binding.rvHistory.apply {
            layoutManager = LinearLayoutManager(context)
            adapter = historyAdapter
        }

        binding.swipeRefreshLayout.setColorSchemeResources(R.color.primary)
        binding.swipeRefreshLayout.setOnRefreshListener {
            refreshAndLoad()
            binding.swipeRefreshLayout.postDelayed({
                _binding?.swipeRefreshLayout?.let { it.isRefreshing = false }
            }, 500)
        }

        setupFilterChips()

        binding.btnSeedTestBatch.setOnClickListener {
            val ctx = context ?: return@setOnClickListener
            CheckupSessionManager.seedTestBatch(ctx)
            loadSessions()
            android.widget.Toast.makeText(
                ctx,
                "Added Test Flock Batch (Day 1). Tap 'Continue Day 2' to test!",
                android.widget.Toast.LENGTH_LONG
            ).show()
        }

        binding.btnClearHistory.setOnClickListener {
            val ctx = context ?: return@setOnClickListener
            if (allSessions.isEmpty()) {
                android.widget.Toast.makeText(ctx, "Nothing to clear — your scan history is already empty.", android.widget.Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }
            val dialog = BottomSheetDialog(ctx)
            val sheet = DialogConfirmActionBinding.inflate(layoutInflater)
            dialog.setContentView(sheet.root)
            sheet.tvConfirmTitle.text = "Clear All Scan History?"
            sheet.tvConfirmSubtitle.text = "${allBatches.size} batch(es) • ${allSessions.size} day record(s)"
            sheet.tvConfirmMessage.text =
                "This will permanently remove all saved batches and daily baselines from your phone and cloud history."
            sheet.cardConfirmWarning.visibility = View.VISIBLE
            sheet.tvConfirmWarning.text = "This action cannot be undone."
            sheet.btnConfirmNegative.text = "Cancel"
            sheet.btnConfirmPositive.text = "Clear All"
            sheet.btnConfirmPositive.backgroundTintList = androidx.core.content.ContextCompat.getColorStateList(ctx, R.color.critical)
            sheet.btnConfirmNegative.setOnClickListener { dialog.dismiss() }
            sheet.btnConfirmPositive.setOnClickListener {
                dialog.dismiss()
                CheckupSessionManager.clearAllSessions(ctx)
                loadSessions()
                android.widget.Toast.makeText(ctx, "Scan history cleared", android.widget.Toast.LENGTH_SHORT).show()
            }
            dialog.show()
        }

        refreshAndLoad()
    }

    private fun setupFilterChips() {
        binding.chipGroupBarnFilter.setOnCheckedStateChangeListener { _, checkedIds ->
            val id = checkedIds.firstOrNull() ?: return@setOnCheckedStateChangeListener
            selectedBarnFilter = barnChipIds[id] ?: ALL_FILTER
            applyFilter()
        }
    }

    /**
     * The filter row is generated from real barns in the scan history (plus the
     * farmer's currently configured zones) instead of two hardcoded demo barns.
     */
    private fun rebuildBarnFilters() {
        val group = binding.chipGroupBarnFilter
        group.setOnCheckedStateChangeListener(null)
        group.removeAllViews()
        barnChipIds.clear()

        val allChip = createFilterChip("All Barns")
        group.addView(allChip)
        barnChipIds[allChip.id] = ALL_FILTER

        val barnNames = (allSessions.map { it.barnName.orEmpty() } +
            FarmZoneManager.getAllZones(requireContext()).map { it.barnName })
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinct()
            .sorted()

        for (name in barnNames) {
            val chip = createFilterChip(name)
            group.addView(chip)
            barnChipIds[chip.id] = name
        }

        val selectedId = barnChipIds.entries
            .firstOrNull { it.value.equals(selectedBarnFilter, ignoreCase = true) }
            ?.key
            ?: allChip.id
        group.check(selectedId)

        group.setOnCheckedStateChangeListener { _, checkedIds ->
            val id = checkedIds.firstOrNull() ?: allChip.id
            selectedBarnFilter = barnChipIds[id] ?: ALL_FILTER
            applyFilter()
        }
    }

    private fun createFilterChip(label: String): Chip {
        val chip = LayoutInflater.from(requireContext())
            .inflate(R.layout.item_filter_chip, binding.chipGroupBarnFilter, false) as Chip
        chip.id = View.generateViewId()
        chip.text = label
        return chip
    }

    override fun onResume() {
        super.onResume()
        refreshAndLoad()
    }

    private fun refreshAndLoad() {
        loadSessions()
        viewLifecycleOwner.lifecycleScope.launch {
            CheckupSessionManager.refreshFromCloud(requireContext())
            if (_binding != null) loadSessions()
        }
    }

    private fun loadSessions() {
        val ctx = context ?: return
        allSessions = CheckupSessionManager.getCompletedSessions(ctx)
        allBatches = CheckupSessionManager.getAllBatches(ctx)
        rebuildBarnFilters()
        applyFilter()
    }

    private fun applyFilter() {
        val filtered = if (selectedBarnFilter == ALL_FILTER) {
            allBatches
        } else {
            allBatches.filter { it.barnName.equals(selectedBarnFilter, ignoreCase = true) }
        }
        historyAdapter.updateData(filtered)

        val isEmpty = filtered.isEmpty()
        binding.tvEmptyHistory.visibility = if (isEmpty) View.VISIBLE else View.GONE
        binding.rvHistory.visibility = if (isEmpty) View.GONE else View.VISIBLE
    }

    override fun onDestroyView() {
        super.onDestroyView()
        _binding = null
    }

    private companion object {
        const val ALL_FILTER = "ALL"
    }
}
