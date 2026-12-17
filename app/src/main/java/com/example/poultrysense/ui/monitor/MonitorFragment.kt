package com.example.poultrysense.ui.monitor

import android.animation.ObjectAnimator
import android.content.ContentValues
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.SystemClock
import android.provider.MediaStore
import java.text.SimpleDateFormat
import java.util.Date
import android.view.HapticFeedbackConstants
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.view.animation.AccelerateDecelerateInterpolator
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.fragment.app.Fragment
import androidx.lifecycle.lifecycleScope
import com.example.poultrysense.R
import com.example.poultrysense.data.AiServerClient
import com.example.poultrysense.data.FirebaseConfig
import com.example.poultrysense.data.SensorTelemetry
import com.example.poultrysense.data.ServerPreferences
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.RequestBody.Companion.toRequestBody
import com.example.poultrysense.data.models.AiStatusResponse
import com.example.poultrysense.data.models.BarnZone
import com.example.poultrysense.data.models.DetectionItem
import com.example.poultrysense.data.models.DetectionOverlayResponse
import com.example.poultrysense.data.models.TierLabels
import com.example.poultrysense.databinding.DialogConfirmActionBinding
import com.example.poultrysense.databinding.DialogScanMonitoringSetupBinding
import com.example.poultrysense.databinding.FragmentMonitorBinding
import com.google.firebase.database.DataSnapshot
import com.google.firebase.database.DatabaseError
import com.google.firebase.database.ValueEventListener
import com.google.gson.Gson
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import com.example.poultrysense.data.CheckupSessionManager
import com.example.poultrysense.data.MonitoringCalendar
import com.example.poultrysense.databinding.DialogScheduleCheckupBinding
import com.google.android.material.bottomsheet.BottomSheetDialog
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.timepicker.MaterialTimePicker
import com.google.android.material.timepicker.TimeFormat
import android.animation.ValueAnimator
import android.view.animation.OvershootInterpolator
import com.example.poultrysense.data.AiServerScanner
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import com.example.poultrysense.data.models.AlertSeverity
import com.example.poultrysense.data.models.ChickenSessionDetail
import com.example.poultrysense.data.models.FarmAlert
import com.example.poultrysense.data.FarmZoneManager
import com.example.poultrysense.data.RoiZoneManager
import com.example.poultrysense.ui.home.BarnZoneSelectionBottomSheet
import com.example.poultrysense.ui.MainActivity
import okhttp3.OkHttpClient
import okhttp3.Request
import java.util.Locale
import java.util.concurrent.TimeUnit

class MonitorFragment : Fragment() {

    private var _binding: FragmentMonitorBinding? = null
    private val binding get() = _binding!!

    private val httpClient = AiServerClient.sharedClient

    private val gson = Gson()
    private var streamJob: Job? = null
    private var statusJob: Job? = null
    private var detectionsJob: Job? = null
    @Volatile private var lastOverlayGeneration: Long = -1L
    private var sessionTickerJob: Job? = null
    private var latestAiStatus: AiStatusResponse? = null
    private var liveTemp: Double? = null
    private var liveHumidity: Double? = null
    private var sensorListener: ValueEventListener? = null

    private var hasShownMascotOnEntry = false
    private var hasShownOfflineMascotAlert = false
    private var isStreamReceivingFrames = false
    private var syncedZonesOnConnect = false
    private var userRequestedRemoteStream = false
    private var clientDisplayFps = 0.0
    private val notifiedMascotAlerts = mutableSetOf<String>()
    enum class VideoFeedMode {
        STREAMING,
        DETECTION
    }
    private var currentFeedMode: VideoFeedMode = VideoFeedMode.STREAMING
    private var chickenBobAnimator: ObjectAnimator? = null
    // Skip redundant camera switches / stream restarts when the active zone
    // or its camera did not actually change.
    private var lastSyncedZoneId: String? = null
    private var lastSyncedCameraIndex: Int = -1

    private val zoneListener: (BarnZone) -> Unit = { zone ->
        activity?.runOnUiThread {
            if (_binding != null && isAdded) {
                                updateActiveZoneCard()
                syncStreamToActiveZone(zone)
            }
        }
    }

    override fun onCreateView(
        inflater: LayoutInflater,
        container: ViewGroup?,
        savedInstanceState: Bundle?
    ): View {
        _binding = FragmentMonitorBinding.inflate(inflater, container, false)
        return binding.root
    }

    override fun onViewCreated(view: View, savedInstanceState: Bundle?) {
        super.onViewCreated(view, savedInstanceState)

        hasShownMascotOnEntry = false
        hasShownOfflineMascotAlert = false
        showMascotScanOnce()

        setupPoultryFarmMapView()
        setupStreamModeToggle()
        setupSnapshotButton()
        setupOfflineRetry()
        setupCuteMascotAlert()
        setupCheckupSessionControls()
        setupZonePlacementControls()

        binding.layoutConnectionBadge.setOnClickListener {
            if (binding.layoutMonitorOffline.visibility == View.VISIBLE) {
                binding.mascotPopupScanner.showPopupAndScan(2600L)
            }
        }
    }

    private fun setupPoultryFarmMapView() {
        // The artwork is an interactive poultry farm view: tap a barn to monitor, pinch to zoom, drag to pan.
        binding.btnScrollToLiveFeed.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            binding.nestedScrollView.smoothScrollTo(0, binding.cardVideoViewport.top - 24)
        }

        binding.farmMapView.onZoneSelectedListener = { zoneId ->
            val allZones = FarmZoneManager.getAllZones(requireContext())
            val targetIndex = when (zoneId) {
                PoultryFarmMapView.PoultryZoneId.COOP_1 -> 0
                PoultryFarmMapView.PoultryZoneId.BROODER -> 1
                PoultryFarmMapView.PoultryZoneId.NESTING -> 2
                PoultryFarmMapView.PoultryZoneId.OVERVIEW -> -1
            }
            if (targetIndex in allZones.indices) {
                val selected = allZones[targetIndex]
                FarmZoneManager.setActiveZone(requireContext(), selected)
                val msg = if (selected.hasCamera && selected.cameraChannelId > 0) {
                    "Monitoring: ${selected.barnName} • Camera ${selected.cameraChannelId}"
                } else {
                    "${selected.barnName} active • No camera assigned"
                }
                Toast.makeText(requireContext(), msg, Toast.LENGTH_SHORT).show()
            } else if (targetIndex >= 0) {
                BarnZoneSelectionBottomSheet.newInstance()
                    .show(parentFragmentManager, BarnZoneSelectionBottomSheet.TAG)
            }
        }

        binding.cardSelectedZoneInfo.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            BarnZoneSelectionBottomSheet.newInstance()
                .show(parentFragmentManager, BarnZoneSelectionBottomSheet.TAG)
        }

        binding.layoutMapOverviewChip.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            BarnZoneSelectionBottomSheet.newInstance()
                .show(parentFragmentManager, BarnZoneSelectionBottomSheet.TAG)
        }

        FarmZoneManager.addListener(zoneListener)
        updateActiveZoneCard()
        syncStreamToActiveZone(FarmZoneManager.getActiveZone(requireContext()))
    }

    private fun syncStreamToActiveZone(zone: BarnZone) {
        val cameraIndex = if (zone.hasCamera && zone.cameraChannelId > 0) zone.cameraChannelId - 1 else -1
        if (zone.id == lastSyncedZoneId && cameraIndex == lastSyncedCameraIndex) {
            return  // Nothing changed: do not restart the stream or re-switch the camera.
        }
        lastSyncedZoneId = zone.id
        lastSyncedCameraIndex = cameraIndex
        if (cameraIndex >= 0) {
            // Camera 1 -> 0, Camera 2 -> 1, Camera 3 -> 2
            switchAiServerCamera(cameraIndex)
            startCameraStream()
        } else {
            stopCameraStream()
            isStreamReceivingFrames = false
            binding.ivMonitorStream.visibility = View.GONE
            updateActiveZoneCard()
        }
    }

    private fun switchAiServerCamera(cameraIndex: Int) {
        val ctx = context ?: return
        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            try {
                val request = AiServerClient.newRequest(ctx, "/api/camera/select?camera_index=$cameraIndex") {
                    post(ByteArray(0).toRequestBody(null))
                }
                httpClient.newCall(request).execute().close()
            } catch (_: Exception) {
            }
            try {
                FirebaseConfig.database().getReference("system_control")
                    .child("active_camera")
                    .setValue(cameraIndex)
            } catch (_: Exception) {
            }
        }
    }

    /**
     * One card for the real active barn zone. There are no fake camera channels:
     * if the selected barn has no assigned camera, no feed is shown.
     */
    private fun updateActiveZoneCard() {
        if (_binding == null) return
        val zone = FarmZoneManager.getActiveZone(requireContext())
        val cameraAssigned = zone.hasCamera
        val cameraLive = cameraAssigned && isStreamReceivingFrames

        // Bind the three map pens to the three real barns.
        val zones = FarmZoneManager.getAllZones(requireContext()).take(FarmZoneManager.MAX_BARNS)
        val activeIndex = zones.indexOfFirst { it.id == zone.id }.coerceAtLeast(0)
        binding.farmMapView.setBarns(
            zones.map { barn ->
                PoultryFarmMapView.MapBarn(
                    name = barn.barnName,
                    online = barn.hasCamera && isStreamReceivingFrames,
                    hasCamera = barn.hasCamera
                )
            },
            activeIndex
        )

        binding.ivSelectedZoneIcon.setImageResource(R.drawable.ic_chicken_normal)
        binding.tvSelectedZoneTitle.text = zone.fullDisplayName
        binding.tvMapChipTitle.text = zone.fullDisplayName
        binding.tvMonitorSubtitle.text = when {
            !cameraAssigned -> "${zone.fullDisplayName} • No camera"
            cameraLive -> "${zone.fullDisplayName} • Live"
            else -> "${zone.fullDisplayName} • Connecting"
        }
        binding.tvSelectedZoneSubtitle.text = when {
            !cameraAssigned -> "No camera assigned to this barn"
            cameraLive -> "${zone.cameraName} • Live feed"
            else -> "Camera assigned • Waiting for live signal"
        }

        binding.tvSelectedZoneBadge.text = when {
            !cameraAssigned -> "NO CAMERA"
            cameraLive -> "ACTIVE CAM"
            else -> "CONNECTING"
        }
        binding.tvSelectedZoneBadge.setBackgroundResource(
            if (cameraLive) R.drawable.bg_healthy_badge else R.drawable.bg_date_chip
        )
        binding.tvSelectedZoneBadge.setTextColor(
            ContextCompat.getColor(
                requireContext(),
                if (cameraLive) R.color.primary else R.color.text_muted
            )
        )

        binding.tvHudSource.text = if (cameraAssigned) zone.cameraName.uppercase() else "NO CAMERA"
        binding.tvTelemetrySub.text = if (cameraAssigned) {
            "AI Flock Tracking • ${zone.cameraName}"
        } else {
            "No active camera"
        }
        setActiveCameraLabel(cameraLive)
        if (!cameraAssigned) {
            updateStatusBadge(false, "No Camera")
        }

        val count = latestAiStatus?.flockCount ?: (latestAiStatus?.detections?.size ?: 0)
        binding.tvZoneBirdsVal.text = if (cameraLive && latestAiStatus != null) count.toString() else "--"
        binding.tvZoneClimateVal.text = if (zone.hasSensor) climateText() else "No data"
        binding.tvZoneClimateLabel.text = "Temperature"
        binding.btnScrollToLiveFeed.visibility = View.GONE

        if (cameraLive) {
            binding.layoutMonitorOffline.visibility = View.GONE
            binding.ivMonitorStream.visibility = View.VISIBLE
        } else {
            val ctx = context
            val isRemotePaused = ctx != null && cameraAssigned &&
                (ServerPreferences.isRemoteMode(ctx) || ServerPreferences.isMeteredConnection(ctx)) &&
                ServerPreferences.isRemoteOnDemandEnabled(ctx) &&
                !userRequestedRemoteStream
            binding.layoutMonitorOffline.visibility = View.VISIBLE
            binding.ivMonitorStream.visibility = View.GONE
            if (isRemotePaused) {
                binding.tvOfflineTitle.text = "Remote Mode • Video Paused"
                binding.tvMonitorStatusSub.text = "Telemetry & alerts stay live. Tap below to stream low-bandwidth video (~480p)."
                binding.btnOfflineRetry.text = "Watch Live (Eco)"
            } else {
                binding.tvOfflineTitle.text = if (cameraAssigned) "Waiting for Camera Signal" else "No Camera Assigned"
                binding.tvMonitorStatusSub.text = if (cameraAssigned) {
                    "Start the AI server and connect ${zone.cameraName} to stream."
                } else {
                    "Tap here to assign Camera 1, 2, or 3 to ${zone.fullDisplayName}."
                }
                binding.btnOfflineRetry.text = "Retry"
            }
            binding.layoutMonitorOffline.setOnClickListener {
                if (!cameraAssigned) {
                    BarnZoneSelectionBottomSheet.newInstance()
                        .show(parentFragmentManager, BarnZoneSelectionBottomSheet.TAG)
                }
            }
        }
    }



    private fun showMascotScanOnce() {
        if (!hasShownMascotOnEntry) {
            hasShownMascotOnEntry = true
            binding.mascotPopupScanner.showPopupAndScan(2600L)
        }
    }

    override fun onResume() {
        super.onResume()
        val ctx = context
        val isSessionRunning = ctx != null && CheckupSessionManager.isSessionActive(ctx)
        updateSessionUI(isMonitoring = isSessionRunning)
        startSensorListener()
        val zone = if (ctx != null) FarmZoneManager.getActiveZone(ctx) else null
        if (zone != null) {
            syncStreamToActiveZone(zone)
        } else {
            startCameraStream()
        }
        if (!isStreamReceivingFrames) {
            attemptCloudIpRecovery()
        }
        if (ctx != null) {
            val pendingBatchId = CheckupSessionManager.consumePendingContinueBatchId(ctx)
            if (!pendingBatchId.isNullOrBlank()) {
                if (isSessionRunning) {
                    Toast.makeText(ctx, "A scan is already active. Stop it first to continue another batch.", Toast.LENGTH_SHORT).show()
                } else {
                    showScanSetupBottomSheet(ctx, preselectedBatchId = pendingBatchId)
                }
            }
        }
    }

    override fun onPause() {
        super.onPause()
        binding.mascotPopupScanner.stopAllAnimations()
        stopSessionTicker()
        stopSensorListener()
        stopCameraStream()
    }



    // ─── Shutter Snapshot Capture ───

    private fun setupSnapshotButton() {
        binding.btnCaptureSnapshot.setOnClickListener { v ->
            val ctx = context ?: return@setOnClickListener

            // 1. Verify monitoring is active
            val isMonitoring = CheckupSessionManager.isSessionActive(ctx)
            if (!isMonitoring) {
                v.performHapticFeedback(HapticFeedbackConstants.REJECT)
                Toast.makeText(ctx, "No object to take a snapshot. Monitoring is not active.", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }

            // 2. Verify camera stream is live
            if (!isStreamReceivingFrames || binding.ivMonitorStream.drawable == null) {
                v.performHapticFeedback(HapticFeedbackConstants.REJECT)
                Toast.makeText(ctx, "No object to take a snapshot. Camera stream offline.", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }

            // 3. Verify there is a detected / monitored chicken in view
            val detectedCount = latestAiStatus?.flockCount ?: (latestAiStatus?.detections?.size ?: 0)
            val hasTracks = binding.ivDetectionOverlay.hasActiveTracks()
            if (detectedCount <= 0 && !hasTracks) {
                v.performHapticFeedback(HapticFeedbackConstants.REJECT)
                Toast.makeText(ctx, "No object to take a snapshot. Waiting for chicken detection.", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }

            // 4. Shutter flash effect & tap haptic
            v.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
            binding.viewShutterFlash.alpha = 0.85f
            binding.viewShutterFlash.animate()
                .alpha(0f)
                .setDuration(300)
                .setInterpolator(AccelerateDecelerateInterpolator())
                .start()

            // 5. Capture camera viewport with detection overlay boxes of the monitored chicken
            val width = binding.ivMonitorStream.width
            val height = binding.ivMonitorStream.height
            if (width <= 0 || height <= 0) {
                Toast.makeText(ctx, "Camera viewport not ready", Toast.LENGTH_SHORT).show()
                return@setOnClickListener
            }

            val snapshotBitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
            val canvas = Canvas(snapshotBitmap)
            canvas.drawColor(Color.parseColor("#0F172A"))
            binding.ivMonitorStream.draw(canvas)
            if (binding.ivDetectionOverlay.visibility == View.VISIBLE) {
                binding.ivDetectionOverlay.draw(canvas)
            }

            // 6. Save snapshot to device gallery
            viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
                val success = saveSnapshotToGallery(ctx, snapshotBitmap)
                withContext(Dispatchers.Main) {
                    if (success) {
                        Toast.makeText(ctx, "📸 Chicken snapshot saved to Gallery", Toast.LENGTH_SHORT).show()
                    } else {
                        Toast.makeText(ctx, "Failed to save snapshot to storage", Toast.LENGTH_SHORT).show()
                    }
                }
            }
        }
    }

    private fun saveSnapshotToGallery(context: Context, bitmap: Bitmap): Boolean {
        return try {
            val timestamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.getDefault()).format(Date())
            val filename = "PoultrySense_Chicken_$timestamp.jpg"

            val resolver = context.contentResolver
            val contentValues = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, filename)
                put(MediaStore.MediaColumns.MIME_TYPE, "image/jpeg")
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/PoultrySense")
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
            }

            val imageUri = resolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, contentValues)
                ?: return false

            resolver.openOutputStream(imageUri)?.use { stream ->
                bitmap.compress(Bitmap.CompressFormat.JPEG, 95, stream)
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                contentValues.clear()
                contentValues.put(MediaStore.MediaColumns.IS_PENDING, 0)
                resolver.update(imageUri, contentValues, null, null)
            }
            true
        } catch (e: Exception) {
            e.printStackTrace()
            false
        }
    }

    // ─── Offline Retry ───

    private var lastIpRecoveryAttempt = 0L

    private fun attemptCloudIpRecovery() {
        val ctx = context ?: return
        val now = SystemClock.uptimeMillis()
        if (now - lastIpRecoveryAttempt < 5000L) return
        lastIpRecoveryAttempt = now

        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val cloud = AiServerScanner.fetchCloudEndpoints() ?: return@launch
            ServerPreferences.saveCloudEndpoints(ctx, cloud.lanIp, cloud.remoteUrl)
            val apiToken = ServerPreferences.getApiToken(ctx)
            val currentIp = ServerPreferences.getIp(ctx)
            val candidate = listOfNotNull(cloud.lanIp, cloud.remoteUrl)
                .firstOrNull { it.isNotBlank() && AiServerScanner.verifyServer(it, apiToken) }
                ?: return@launch
            if (candidate != currentIp) {
                val isRemote = candidate == cloud.remoteUrl && candidate != cloud.lanIp
                ServerPreferences.saveIp(ctx, candidate, isRemoteOverride = isRemote)
                withContext(Dispatchers.Main) {
                    if (_binding != null) {
                        startCameraStream()
                    }
                }
            }
        }
    }

    private fun setupOfflineRetry() {
        binding.btnOfflineRetry.setOnClickListener {
            val ctx = context ?: return@setOnClickListener
            val isRemotePaused = (ServerPreferences.isRemoteMode(ctx) || ServerPreferences.isMeteredConnection(ctx)) &&
                ServerPreferences.isRemoteOnDemandEnabled(ctx) &&
                !userRequestedRemoteStream
            if (isRemotePaused) {
                userRequestedRemoteStream = true
                startCameraStream()
                Toast.makeText(ctx, "Starting low-bandwidth remote stream…", Toast.LENGTH_SHORT).show()
            } else {
                attemptCloudIpRecovery()
                startCameraStream()
                Toast.makeText(ctx, "Retrying camera stream…", Toast.LENGTH_SHORT).show()
            }
        }
    }

    // ─── 1-Tap Stream Mode Selector (Clean Camera vs AI Vision) ───

    private fun setupStreamModeToggle() {
        updateStreamModeUi()

        binding.btnToggleClean.setOnClickListener {
            if (currentFeedMode != VideoFeedMode.STREAMING) {
                it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
                currentFeedMode = VideoFeedMode.STREAMING
                updateStreamModeUi()
                startCameraStream()
            }
        }

        binding.btnToggleAi.setOnClickListener {
            if (currentFeedMode != VideoFeedMode.DETECTION) {
                it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
                currentFeedMode = VideoFeedMode.DETECTION
                updateStreamModeUi()
                startCameraStream()
            }
        }

        // Tapping the HUD pill inside the video viewport also toggles the feed mode
        binding.hudLivePill.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            currentFeedMode = if (currentFeedMode == VideoFeedMode.STREAMING) {
                VideoFeedMode.DETECTION
            } else {
                VideoFeedMode.STREAMING
            }
            updateStreamModeUi()
            startCameraStream()
        }

        // Quick target reset button: immediately wipes server tracking and Gemini verdicts for a fresh chicken
        binding.btnResetTarget.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY)
            resetTargetChicken()
        }
    }

    private fun resetTargetChicken() {
        val ctx = context ?: return
        binding.ivDetectionOverlay.clear()
        viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            var httpOk = false
            try {
                val req = AiServerClient.newRequest(ctx, "/reset_ids")
                val resp = httpClient.newCall(req).execute()
                httpOk = resp.isSuccessful
                resp.close()
            } catch (_: Exception) {
            }
            if (!httpOk) {
                try {
                    FirebaseConfig.database()
                        .getReference("system_control")
                        .child("commands")
                        .child("reset_ids")
                        .setValue(
                            mapOf(
                                "action" to "reset_ids",
                                "timestamp" to System.currentTimeMillis()
                            )
                        )
                } catch (_: Exception) {
                }
            }
        }
        Toast.makeText(ctx, "Target reset • Observing new chicken", Toast.LENGTH_SHORT).show()
    }

    private fun updateStreamModeUi() {
        if (_binding == null) return
        val ctx = context ?: return
        val isStreaming = currentFeedMode == VideoFeedMode.STREAMING

        if (isStreaming) {
            binding.btnToggleClean.setBackgroundResource(R.drawable.bg_segmented_active)
            binding.tvToggleClean.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
            binding.btnToggleAi.setBackgroundResource(android.R.color.transparent)
            binding.tvToggleAi.setTextColor(Color.parseColor("#64748B"))

            binding.tvHudSource.text = "STREAMING"
            binding.viewHudLiveDot.backgroundTintList = ColorStateList.valueOf(Color.parseColor("#00E676"))
            binding.ivDetectionOverlay.clear()
        } else {
            binding.btnToggleAi.setBackgroundResource(R.drawable.bg_segmented_active)
            binding.tvToggleAi.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
            binding.btnToggleClean.setBackgroundResource(android.R.color.transparent)
            binding.tvToggleClean.setTextColor(Color.parseColor("#64748B"))

            binding.tvHudSource.text = "DETECTION"
            binding.viewHudLiveDot.backgroundTintList = ColorStateList.valueOf(Color.parseColor("#00E5FF"))
        }
    }

    // ─── Camera Stream Poller ───

    private fun startCameraStream() {
        stopCameraStream()
        val ctx = context ?: return
        // Only the active barn's assigned camera can stream.
        val activeZone = FarmZoneManager.getActiveZone(ctx)
        if (!activeZone.hasCamera) {
            isStreamReceivingFrames = false
            binding.ivMonitorStream.visibility = View.GONE
            setActiveCameraLabel(false)
            updateActiveZoneCard()
            return
        }
        // Always keep lightweight /status telemetry polling running even if remote live video is paused.
        startStatusPolling(ctx)

        // Until a real JPEG frame arrives, the camera is not live.
        isStreamReceivingFrames = false
        if (_binding != null) {
            setActiveCameraLabel(false)
            updateActiveZoneCard()
        }

        val remoteOnDemand = (ServerPreferences.isRemoteMode(ctx) || ServerPreferences.isMeteredConnection(ctx)) &&
            ServerPreferences.isRemoteOnDemandEnabled(ctx)
        if (remoteOnDemand && !userRequestedRemoteStream) {
            binding.ivDetectionOverlay.clear()
            return
        }

        val lowBandwidth = ServerPreferences.shouldUseLowBandwidthStream(ctx)
        // Streaming mode must show the clean feed: /video_feed defaults to the
        // server-annotated frame (AI boxes burned in), /raw_video_feed is clean.
        val streamPath = if (currentFeedMode == VideoFeedMode.STREAMING) "/raw_video_feed" else "/video_feed"
        val mjpegPath = if (lowBandwidth) "$streamPath?w=400&q=45" else streamPath

        // 1. Continuous MJPEG Streamer (Single open TCP stream — zero per-frame HTTP RTT!)
        // Both modes use the clean stream: Detection mode draws AI boxes as a
        // client-side overlay, so the video never drops to inference frame rate.
        streamJob = viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val streamClient = httpClient.newBuilder()
                .readTimeout(10000, TimeUnit.MILLISECONDS)
                .build()
            val request = AiServerClient.newRequest(ctx, mjpegPath) {
                header("Cache-Control", "no-cache")
            }
            val decodeOptions = BitmapFactory.Options().apply {
                inPreferredConfig = Bitmap.Config.RGB_565
            }
            var lastFpsCalcTime = SystemClock.uptimeMillis()
            var clientRenderedFrames = 0
            var consecutiveErrors = 0

            while (isActive) {
                try {
                    streamClient.newCall(request).execute().use { response ->
                        val bodyStream = response.body?.byteStream()
                        if (response.isSuccessful && bodyStream != null) {
                            val input = java.io.BufferedInputStream(bodyStream, 32768)
                            val chunk = ByteArray(16384)
                            val frameBuf = java.io.ByteArrayOutputStream(65536)
                            var prev = -1
                            var inFrame = false

                            while (isActive) {
                                val readCount = input.read(chunk)
                                if (readCount == -1) break
                                for (i in 0 until readCount) {
                                    val curr = chunk[i].toInt() and 0xFF
                                    if (!inFrame) {
                                        if (prev == 0xFF && curr == 0xD8) {
                                            frameBuf.reset()
                                            frameBuf.write(0xFF)
                                            frameBuf.write(0xD8)
                                            inFrame = true
                                        }
                                    } else {
                                        if (frameBuf.size() > 2_000_000) {
                                            frameBuf.reset()
                                            inFrame = false
                                            prev = curr
                                            continue
                                        }
                                        frameBuf.write(curr)
                                        if (prev == 0xFF && curr == 0xD9) {
                                            inFrame = false
                                            val bytes = frameBuf.toByteArray()
                                            val bitmap = BitmapFactory.decodeByteArray(bytes, 0, bytes.size, decodeOptions)
                                            if (bitmap != null) {
                                                withContext(Dispatchers.Main) {
                                                    if (_binding != null) {
                                                        val wasLive = isStreamReceivingFrames
                                                        isStreamReceivingFrames = true
                                                        consecutiveErrors = 0
                                                        binding.ivMonitorStream.visibility = View.VISIBLE
                                                        binding.ivMonitorStream.setImageBitmap(bitmap)
                                                        binding.layoutMonitorOffline.visibility = View.GONE
                                                        if (!wasLive) {
                                                            setActiveCameraLabel(true)
                                                            updateActiveZoneCard()
                                                            updateSessionUI()
                                                        }
                                                        binding.mascotPopupScanner.hideWhenSignalReceived()
                                                        if (binding.cardCuteMascotAlert.visibility == View.VISIBLE &&
                                                            binding.tvMascotTitle.text.contains("Offline", ignoreCase = true)
                                                        ) {
                                                            hideCuteMascotAlert()
                                                        }

                                                        clientRenderedFrames++
                                                        val now = SystemClock.uptimeMillis()
                                                        if (now - lastFpsCalcTime >= 1000L) {
                                                            clientDisplayFps = (clientRenderedFrames * 1000.0) / (now - lastFpsCalcTime)
                                                            clientRenderedFrames = 0
                                                            lastFpsCalcTime = now
                                                            val displayFps = maxOf(clientDisplayFps, latestAiStatus?.fps ?: 0.0)
                                                            binding.tvHudFps.text = String.format("%.1f FPS", displayFps)
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                    prev = curr
                                }
                            }
                        } else {
                            consecutiveErrors++
                            if (consecutiveErrors >= 3) {
                                showOfflineUi()
                            }
                        }
                    }
                } catch (_: Exception) {
                    consecutiveErrors++
                    if (consecutiveErrors >= 3) {
                        showOfflineUi()
                    }
                }
                delay(minOf(3000L, 400L * maxOf(1, consecutiveErrors)))
            }
        }

        // 2. Server-drawn boxes on /video_feed (0ms desync); keep client overlay hidden
        binding.ivDetectionOverlay.visibility = View.GONE
        binding.ivDetectionOverlay.clear()
    }

    private fun setupZonePlacementControls() {
        binding.zoneOverlay.onZoneCommitted = { zone -> saveZone(zone) }

        binding.btnSetZones.setOnClickListener {
            val ctx = context ?: return@setOnClickListener
            val options = arrayOf(
                "Set Feeder (drag / resize)", "Set Waterer (drag / resize)",
                "Clear Zones", "Stop Editing"
            )
            androidx.appcompat.app.AlertDialog.Builder(ctx)
                .setTitle("Feeder & Waterer Zones")
                .setItems(options) { _, which ->
                    when (which) {
                        0, 1 -> {
                            val name = if (which == 0) "feeder" else "waterer"
                            binding.zoneOverlay.beginEdit(name)
                            binding.btnSetZones.text = "Editing ${name.replaceFirstChar { it.uppercase() }}..."
                            android.widget.Toast.makeText(
                                ctx, "Drag to move, pull the edge to resize", android.widget.Toast.LENGTH_SHORT
                            ).show()
                        }
                        3 -> {
                            binding.zoneOverlay.cancelEdit()
                            binding.btnSetZones.text = "Set Zones"
                        }
                        2 -> {
                            binding.zoneOverlay.cancelEdit()
                            binding.zoneOverlay.clearZones()
                            binding.btnSetZones.text = "Set Zones"
                            val cleared = RoiZoneManager.clearZones(ctx)
                            val clearBody = """{"cleared_at":${cleared.clearedAt}}""".toRequestBody("application/json".toMediaTypeOrNull())
                            val req = AiServerClient.newRequest(ctx, "/api/zones") { delete(clearBody) }
                            httpClient.newCall(req).enqueue(object : okhttp3.Callback {
                                override fun onFailure(call: okhttp3.Call, e: java.io.IOException) {}
                                override fun onResponse(call: okhttp3.Call, response: okhttp3.Response) {
                                    response.close()
                                    activity?.runOnUiThread {
                                        android.widget.Toast.makeText(ctx, "Zones cleared", android.widget.Toast.LENGTH_SHORT).show()
                                    }
                                }
                            })
                        }
                    }
                }
                .show()
        }
        loadZones()
    }

    private fun saveZone(zone: ZoneOverlayView.Zone) {
        val ctx = context ?: return
        val savedSnapshot = RoiZoneManager.saveZone(ctx, zone.name, zone.x, zone.y, zone.radius)
        // Stay in edit mode so the zone can be moved/resized repeatedly.
        binding.btnSetZones.text = "${zone.name.replaceFirstChar { it.uppercase() }} ✓ - adjust or tap to finish"
        postZoneToServer(ctx, zone, savedSnapshot.updatedAt, showToast = true)
    }

    private fun postZoneToServer(
        ctx: Context,
        zone: ZoneOverlayView.Zone,
        updatedAt: Long,
        showToast: Boolean
    ) {
        val body = """{"zone":"${zone.name}","x":${zone.x},"y":${zone.y},"radius":${zone.radius},"updated_at":$updatedAt}"""
            .toRequestBody("application/json".toMediaTypeOrNull())
        val req = AiServerClient.newRequest(ctx, "/api/zones") { post(body) }
        httpClient.newCall(req).enqueue(object : okhttp3.Callback {
            override fun onFailure(call: okhttp3.Call, e: java.io.IOException) {
                if (!showToast) return
                activity?.runOnUiThread {
                    android.widget.Toast.makeText(
                        ctx,
                        "${zone.name.replaceFirstChar { it.uppercase() }} saved to Firebase (AI server offline)",
                        android.widget.Toast.LENGTH_SHORT
                    ).show()
                }
            }
            override fun onResponse(call: okhttp3.Call, response: okhttp3.Response) {
                response.close()
                if (!showToast) return
                activity?.runOnUiThread {
                    android.widget.Toast.makeText(ctx, "${zone.name.replaceFirstChar { it.uppercase() }} zone saved!", android.widget.Toast.LENGTH_SHORT).show()
                }
            }
        })
    }

    /** Restores persisted feeder/waterer zones immediately from local cache, Firebase, and AI server. */
    private fun loadZones() {
        val ctx = context ?: return
        val localInit = RoiZoneManager.getLocalSnapshot(ctx)
        if (_binding != null && localInit.hasAnyZone()) {
            binding.zoneOverlay.setZones(localInit.feeder, localInit.waterer)
        }

        RoiZoneManager.fetchFromFirebase(ctx) { fbSnap ->
            activity?.runOnUiThread {
                if (_binding != null && (fbSnap.hasAnyZone() || fbSnap.clearedAt >= fbSnap.updatedAt)) {
                    binding.zoneOverlay.setZones(fbSnap.feeder, fbSnap.waterer)
                }
            }
            syncZonesWithAiServer(ctx)
        }
    }

    private fun syncZonesWithAiServer(ctx: Context) {
        val req = AiServerClient.newRequest(ctx, "/api/zones") { get() }
        httpClient.newCall(req).enqueue(object : okhttp3.Callback {
            override fun onFailure(call: okhttp3.Call, e: java.io.IOException) {}
            override fun onResponse(call: okhttp3.Call, response: okhttp3.Response) {
                val body = response.use { if (it.isSuccessful) it.body?.string() else null } ?: return
                try {
                    val serverSnap = RoiZoneManager.fromJson(org.json.JSONObject(body))
                    val localSnap = RoiZoneManager.getLocalSnapshot(ctx)
                    if (serverSnap.updatedAt > localSnap.updatedAt || (!localSnap.hasAnyZone() && localSnap.clearedAt == 0L && serverSnap.hasAnyZone())) {
                        RoiZoneManager.saveLocalSnapshot(ctx, serverSnap)
                        RoiZoneManager.pushToFirebase(serverSnap)
                        activity?.runOnUiThread {
                            if (_binding != null) binding.zoneOverlay.setZones(serverSnap.feeder, serverSnap.waterer)
                        }
                    } else if (localSnap.clearedAt > serverSnap.updatedAt && !localSnap.hasAnyZone() && serverSnap.hasAnyZone()) {
                        val clearBody = """{"cleared_at":${localSnap.clearedAt}}""".toRequestBody("application/json".toMediaTypeOrNull())
                        val delReq = AiServerClient.newRequest(ctx, "/api/zones") { delete(clearBody) }
                        httpClient.newCall(delReq).enqueue(object : okhttp3.Callback {
                            override fun onFailure(call: okhttp3.Call, e: java.io.IOException) {}
                            override fun onResponse(call: okhttp3.Call, response: okhttp3.Response) { response.close() }
                        })
                    } else if (localSnap.hasAnyZone() && (!serverSnap.hasAnyZone() || localSnap.updatedAt > serverSnap.updatedAt)) {
                        localSnap.feeder?.let { postZoneToServer(ctx, it, localSnap.updatedAt, showToast = false) }
                        localSnap.waterer?.let { postZoneToServer(ctx, it, localSnap.updatedAt, showToast = false) }
                    }
                } catch (_: Exception) {
                }
            }
        })
    }

    private fun startStatusPolling(ctx: Context) {
        statusJob?.cancel()
        statusJob = viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            val request = AiServerClient.newRequest(ctx, "/status")
            while (isActive) {
                try {
                    val response = httpClient.newCall(request).execute()
                    if (response.isSuccessful) {
                        val body = response.body?.string()
                        if (body != null) {
                            val status = gson.fromJson(body, AiStatusResponse::class.java)
                            latestAiStatus = status
                            withContext(Dispatchers.Main) {
                                if (_binding != null) {
                                    val isConnected = status.active == true
                                    val serverFps = status.fps ?: 0.0
                                    val displayFps = if (clientDisplayFps > 0.0) maxOf(clientDisplayFps, serverFps) else serverFps
                                    val count = status.flockCount ?: (status.handCount ?: (status.detections?.size ?: 0))
                                    val healthIndex = status.healthIndex


                                    val currentCtx = context ?: return@withContext
                                    if (isConnected && !syncedZonesOnConnect) {
                                        syncedZonesOnConnect = true
                                        syncZonesWithAiServer(currentCtx)
                                    } else if (!isConnected) {
                                        syncedZonesOnConnect = false
                                    }
                                    val activeZoneHasCamera =
                                        FarmZoneManager.getActiveZone(currentCtx).hasCamera
                                    updateStatusBadge(
                                        activeZoneHasCamera && isConnected && status.paused != true,
                                        when {
                                            !activeZoneHasCamera -> "No Camera"
                                            status.paused == true -> "AI Paused"
                                            isConnected -> "AI Connected"
                                            else -> "AI Offline"
                                        }
                                    )

                                    if (status.paused == true) {
                                        if (CheckupSessionManager.isSessionActive(currentCtx)) {
                                            finishAndStoreMonitoringSession(currentCtx)
                                        } else {
                                            updateSessionUI(isMonitoring = false)
                                        }
                                    } else if (isStreamReceivingFrames && isConnected) {
                                        updateSessionUI()

                                        // Responsive slide-in alert banner for Gemini verified diagnoses
                                        for (det in (status.detections ?: emptyList())) {
                                            val isGemini = det.geminiVerified == true || det.geminiSummary?.contains("Gemini:", ignoreCase = true) == true
                                            val tier = det.anomalyTier ?: "Normal"
                                            val summary = det.geminiSummary
                                            if (isGemini && (tier.equals("High Concern", ignoreCase = true) || tier.equals("Suspicious", ignoreCase = true)) && !summary.isNullOrBlank()) {
                                                val key = "mascot_${det.trackId}_${summary.hashCode()}"
                                                if (!notifiedMascotAlerts.contains(key)) {
                                                    notifiedMascotAlerts.add(key)
                                                    showCuteMascotAlert(
                                                        title = "Chicken #${det.trackId} Flagged",
                                                        message = summary
                                                    )
                                                }
                                            }
                                        }
                                    }

                                    binding.tvHudFps.text = String.format("%.1f FPS", displayFps)
                                    val detectionFps = status.detectionFps ?: 0.0
                                    binding.tvHudLatency.text = String.format(Locale.getDefault(), "• %.1f AI/s", detectionFps)
                                    binding.tvDetectionCount.text = "$count in View"
                                    binding.tvTelemetryCountVal.text = count.toString()
                                    binding.tvTelemetryPostureVal.text = healthIndex?.let { "$it%" } ?: "--"
                                    binding.tvTelemetryLatencyVal.text = if (detectionFps > 0.05) {
                                        String.format(Locale.getDefault(), "%.0f ms", 1000.0 / detectionFps)
                                    } else {
                                        "--"
                                    }

                                    // Synchronize the single active-zone card.
                                    if (isStreamReceivingFrames || isConnected) {
                                        binding.tvZoneBirdsVal.text = count.toString()
                                    }

                                    // Dynamic Flock Subject List - bound to actual detections
                                    val detections = status.detections ?: emptyList()
                                    if (count == 0 || detections.isEmpty()) {
                                        binding.rowTrackSubject1.visibility = View.GONE
                                        binding.rowTrackSubject2.visibility = View.GONE
                                    } else if (count == 1 || detections.size == 1) {
                                        binding.rowTrackSubject1.visibility = View.VISIBLE
                                        binding.rowTrackSubject2.visibility = View.GONE
                                        updateSubjectRow(1, detections[0], binding.tvSubject1Title, binding.tvSubject1Sub, binding.tvSubject1Status, binding.tvSubject1Num)
                                    } else {
                                        binding.rowTrackSubject1.visibility = View.VISIBLE
                                        binding.rowTrackSubject2.visibility = View.VISIBLE
                                        updateSubjectRow(1, detections[0], binding.tvSubject1Title, binding.tvSubject1Sub, binding.tvSubject1Status, binding.tvSubject1Num)
                                        updateSubjectRow(2, detections[1], binding.tvSubject2Title, binding.tvSubject2Sub, binding.tvSubject2Status, binding.tvSubject2Num)
                                    }

                                    // Forward active chicken alerts to MainActivity only when backed by an established baseline.
                                    status.alerts?.forEach { alertItem ->
                                        val cId = alertItem.chickenId ?: 0
                                        val matchingDet = detections.firstOrNull { (it.trackId ?: 0) == cId }
                                        val baselineEstablished = matchingDet?.baselineStatus.equals("established", ignoreCase = true)
                                        val isNormal = alertItem.status.equals("Healthy", ignoreCase = true) ||
                                            alertItem.status?.startsWith("Normal", ignoreCase = true) == true ||
                                            alertItem.status?.startsWith("Low", ignoreCase = true) == true ||
                                            alertItem.anomalyTier.equals("Normal", ignoreCase = true) ||
                                            alertItem.severity.equals("Low", ignoreCase = true)
                                        if (cId > 0 && !isNormal && baselineEstablished) {
                                            val isCrit = alertItem.severity.equals("critical", ignoreCase = true) ||
                                                alertItem.anomalyTier.equals("High Concern", ignoreCase = true) ||
                                                (alertItem.anomalyScore ?: 0) >= 80
                                            val statusText = alertItem.status?.takeIf { it.isNotBlank() } ?: "Needs Attention"
                                            val titleText = if (statusText.contains("Chicken #", ignoreCase = true)) {
                                                statusText
                                            } else {
                                                "$statusText • Chicken #$cId"
                                            }
                                            val reasonText = alertItem.reason?.takeIf { it.isNotEmpty() }
                                                ?: alertItem.behavior?.takeIf { it.isNotEmpty() }
                                                ?: "Abnormal behavior detected"
                                            val descriptionText = if (alertItem.recommendation.isNullOrBlank()) {
                                                reasonText
                                            } else {
                                                "$reasonText. ${alertItem.recommendation}"
                                            }
                                            val alert = FarmAlert(
                                                id = "alert-ai-c$cId",
                                                severity = if (isCrit) AlertSeverity.CRITICAL else AlertSeverity.WARNING,
                                                title = titleText,
                                                description = descriptionText,
                                                timeAgo = "Live Feed",
                                                timestamp = alertItem.timestamp?.takeIf { it.isNotEmpty() } ?: "Live Stream",
                                                chickenId = cId.toString(),
                                                location = FarmZoneManager.getActiveZone(currentCtx).fullDisplayName
                                            )
                                            (activity as? MainActivity)?.addAlert(alert)
                                        }
                                    }
                                }
                            }
                        }
                    } else {
                        showOfflineStatus()
                    }
                    response.close()
                } catch (e: Exception) {
                    showOfflineStatus()
                }
                delay(1000)
            }
        }
    }

    private fun startDetectionOverlayPolling(ctx: Context) {
        detectionsJob?.cancel()
        lastOverlayGeneration = -1L
        val request = AiServerClient.newRequest(ctx, "/detections") {
            header("Cache-Control", "no-cache")
        }

        val overlayDelayMs = if (ServerPreferences.shouldUseLowBandwidthStream(ctx)) 180L else 85L
        detectionsJob = viewLifecycleOwner.lifecycleScope.launch(Dispatchers.IO) {
            while (isActive) {
                try {
                    httpClient.newCall(request).execute().use { response ->
                        if (response.isSuccessful) {
                            val body = response.body?.string()
                            if (body != null) {
                                val payload = gson.fromJson(body, DetectionOverlayResponse::class.java)
                                val generation = payload.frameGeneration ?: 0L
                                if (generation != lastOverlayGeneration) {
                                    lastOverlayGeneration = generation
                                    val detections = payload.detections ?: emptyList()
                                    val frameWidth = payload.frameWidth ?: 640
                                    val frameHeight = payload.frameHeight ?: 480
                                    withContext(Dispatchers.Main) {
                                        if (_binding != null) {
                                            binding.zoneOverlay.setSourceSize(frameWidth, frameHeight)
                                            if (currentFeedMode == VideoFeedMode.DETECTION) {
                                                binding.ivDetectionOverlay.setDetections(
                                                    detections, frameWidth, frameHeight
                                                )
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                } catch (_: Exception) {
                    // Overlay failures must never interrupt the video preview.
                }
                // Match DETECTION_MAX_RATE_HZ; DetectionOverlayView interpolates smoothly at 60 FPS between updates
                delay(overlayDelayMs)
            }
        }
    }

    private fun setActiveCameraLabel(live: Boolean) {
        if (_binding == null) return
        val safeCtx = context ?: return
        val zone = FarmZoneManager.getActiveZone(safeCtx)
        binding.tvActiveCameraLabel.text = when {
            !zone.hasCamera -> "No camera assigned"
            live -> "${zone.cameraName} • Live"
            else -> "${zone.cameraName} • Connecting…"
        }
    }

    private suspend fun showOfflineUi() {
        attemptCloudIpRecovery()
        withContext(Dispatchers.Main) {
            if (_binding != null) {
                isStreamReceivingFrames = false
                setActiveCameraLabel(false)
                updateActiveZoneCard()
                binding.layoutMonitorOffline.visibility = View.VISIBLE
                binding.rowTrackSubject1.visibility = View.GONE
                binding.rowTrackSubject2.visibility = View.GONE
                showCuteMascotAlert(
                    title = "Camera Offline",
                    message = "Stream offline. Check server connection or retry.",
                    isOfflinePrompt = true
                )
                updateSessionUI()
            }
        }
    }

    private suspend fun showOfflineStatus() {
        withContext(Dispatchers.Main) {
            if (_binding != null) {
                isStreamReceivingFrames = false
                updateStatusBadge(false, "AI Offline")
                binding.tvHudFps.text = "0.0 FPS"
                // Clear the last telemetry so stale numbers are not shown as live.
                binding.tvDetectionCount.text = "0 in View"
                binding.tvTelemetryCountVal.text = "--"
                binding.tvTelemetryPostureVal.text = "--"
                binding.tvTelemetryLatencyVal.text = "--"
                binding.tvZoneBirdsVal.text = "--"
                binding.rowTrackSubject1.visibility = View.GONE
                binding.rowTrackSubject2.visibility = View.GONE
                updateSessionUI()
            }
        }
    }

    private fun updateStatusBadge(isConnected: Boolean, label: String) {
        val context = context ?: return
        if (isConnected) {
            binding.layoutConnectionBadge.setBackgroundResource(R.drawable.bg_status_connected)
            binding.viewStatusDot.backgroundTintList = ContextCompat.getColorStateList(context, R.color.primary)
            binding.tvStatusBadge.setTextColor(ContextCompat.getColor(context, R.color.primary))
            binding.viewHudLiveDot.backgroundTintList = ContextCompat.getColorStateList(context, R.color.accent_green)
        } else {
            binding.layoutConnectionBadge.setBackgroundResource(R.drawable.bg_status_offline)
            binding.viewStatusDot.backgroundTintList = ContextCompat.getColorStateList(context, R.color.critical)
            binding.tvStatusBadge.setTextColor(ContextCompat.getColor(context, R.color.critical))
            binding.viewHudLiveDot.backgroundTintList = ContextCompat.getColorStateList(context, R.color.critical)
        }
        binding.tvStatusBadge.text = label
    }

    private fun parseHexColorOrDefault(hex: String?, fallback: Int): Int {
        if (hex.isNullOrBlank()) return fallback
        return try {
            Color.parseColor(hex.trim())
        } catch (_: Exception) {
            fallback
        }
    }

    private fun updateSubjectRow(
        index: Int,
        detection: DetectionItem,
        tvTitle: android.widget.TextView,
        tvSub: android.widget.TextView,
        tvStatus: android.widget.TextView,
        tvNum: android.widget.TextView
    ) {
        val ctx = context ?: return
        val trackId = detection.trackId ?: index
        val isUncertain = detection.identityUncertain == true
        val conf = ((detection.confidence ?: 0.0) * 100).toInt()
        val detail = detection.healthDetail?.takeIf { it.isNotEmpty() } ?: "Normal Locomotion"
        val tier = detection.anomalyTier ?: "Normal"
        val gemini = detection.geminiSummary?.takeIf { it.isNotEmpty() }
        val geminiVerified = detection.geminiVerified ?: false
        val visualSummary = detection.visualSummary?.takeIf { it.isNotBlank() }
        val baselineDays = detection.baselineDaysCollected ?: 0
        val baselineRequired = (detection.baselineRequiredDays ?: 1).coerceAtLeast(1)
        val baselineStatus = detection.baselineStatus
        val baselineChip = when {
            baselineStatus == "established" -> "Baseline Ready (${baselineDays}d)"
            baselineDays > 0 -> "Baseline $baselineDays/${baselineRequired}"
            else -> null
        }

        val verdictSource = if (geminiVerified) "✓ Gemini" else "Local"
        if (isUncertain) {
            tvTitle.text = "Confirming ID..."
            tvNum.text = "?"
            val numDrawable = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(Color.parseColor("#F59E0B"))
            }
            tvNum.background = numDrawable
            tvNum.setTextColor(Color.WHITE)
        } else {
            val idParts = listOfNotNull(baselineChip).joinToString(" • ")
            val metaText = if (idParts.isNotEmpty()) "$idParts • " else ""
            tvTitle.text = "Chicken #$trackId ($metaText$verdictSource • ${TierLabels.forTier(tier)})"
            tvNum.text = "#$trackId"
            val badgeColor = ContextCompat.getColor(ctx, R.color.primary)
            val numDrawable = GradientDrawable().apply {
                shape = GradientDrawable.OVAL
                setColor(badgeColor)
            }
            tvNum.background = numDrawable
            tvNum.setTextColor(ContextCompat.getColor(ctx, R.color.white))
        }

        val behaviorLower = detection.behavior?.lowercase(Locale.getDefault()).orEmpty()
        val isWalking = behaviorLower == "walk" || ((detection.motion ?: 0.0) >= 2.0 && (detection.stationarySec ?: 0.0) < 3.0)
        val isPecking = behaviorLower == "peck"
        val isEating = behaviorLower == "eating"
        val isDrinking = behaviorLower == "drinking"
        val isResting = behaviorLower in listOf("rest", "resting", "sleep", "sleeping", "sit", "sitting", "recumbent")
        val isActivelyMoving = isWalking || isPecking || isEating || isDrinking || (detection.motion ?: 0.0) >= 1.5
        val hasGeminiAlert = geminiVerified && tier.equals("High Concern", ignoreCase = true)
        val hasBaselineAnomaly = detection.baselineAnomaly == true

        if (isUncertain) {
            tvSub.text = "Confirming Chicken ID..."
        } else if ((hasBaselineAnomaly || (detection.baselineTrusted == true && !tier.equals("Normal", ignoreCase = true))) && !detection.baselineSummary.isNullOrBlank()) {
            tvSub.text = detection.baselineSummary
        } else if (gemini != null) {
            tvSub.text = "$gemini"
        } else {
            val behaviorDisplay = when {
                isEating -> "Eating (Feeder)"
                isDrinking -> "Drinking (Waterer)"
                isResting -> "Resting / Sleep"
                isWalking -> "Walking"
                isPecking -> "Feeding / Pecking"
                else -> "Standing (Alert)"
            }
            tvSub.text = "Conf $conf% • $behaviorDisplay • $detail"
        }

        when {
            isUncertain -> {
                tvStatus.setBackgroundResource(R.drawable.bg_warning_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
                tvStatus.text = "CONFIRMING"
            }
            hasGeminiAlert -> {
                tvStatus.setBackgroundResource(R.drawable.bg_critical_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.critical))
                tvStatus.text = TierLabels.ALERT.uppercase(Locale.getDefault())
            }
            hasBaselineAnomaly -> {
                tvStatus.setBackgroundResource(R.drawable.bg_warning_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
                tvStatus.text = "INSPECT"
            }
            geminiVerified && tier.equals("Suspicious", ignoreCase = true) -> {
                tvStatus.setBackgroundResource(R.drawable.bg_warning_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
                tvStatus.text = TierLabels.ATTENTION.uppercase(Locale.getDefault())
            }
            tier.equals("High Concern", ignoreCase = true) -> {
                tvStatus.setBackgroundResource(R.drawable.bg_warning_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
                tvStatus.text = "EVALUATING"
            }
            !isActivelyMoving && (tier.equals("Suspicious", ignoreCase = true) || tier.equals("Monitor", ignoreCase = true)) -> {
                tvStatus.setBackgroundResource(R.drawable.bg_warning_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.warning))
                tvStatus.text = TierLabels.WATCH.uppercase(Locale.getDefault())
            }
            else -> {
                tvStatus.setBackgroundResource(R.drawable.bg_healthy_badge)
                tvStatus.setTextColor(ContextCompat.getColor(ctx, R.color.primary))
                tvStatus.text = when {
                    baselineStatus != "established" -> when {
                        isEating -> "✓ EATING"
                        isDrinking -> "✓ DRINKING"
                        isResting -> "✓ RESTING"
                        else -> "COLLECTING"
                    }
                    geminiVerified -> "✓ HEALTHY"
                    isEating -> "✓ EATING"
                    isDrinking -> "✓ DRINKING"
                    isResting -> "✓ RESTING"
                    isWalking -> "✓ WALKING"
                    else -> TierLabels.NORMAL.uppercase(Locale.getDefault())
                }
            }
        }
    }

    private fun climateText(): String {
        val temp = liveTemp ?: latestAiStatus?.temperature
        return if (temp != null) String.format(Locale.getDefault(), "%.1f°C", temp) else "No data"
    }

    private fun startSensorListener() {
        stopSensorListener()
        val ref = FirebaseConfig.database().getReference("sensor_data").child("live")
        val listener = object : ValueEventListener {
            override fun onDataChange(snapshot: DataSnapshot) {
                val temp = snapshot.child("temperature").getValue(Double::class.java)
                    ?: snapshot.child("temperature").getValue(Long::class.java)?.toDouble()
                val hum = snapshot.child("humidity").getValue(Double::class.java)
                    ?: snapshot.child("humidity").getValue(Long::class.java)?.toDouble()
                // Ignore cached values from a powered-off ESP32.
                val fresh = SensorTelemetry.isFresh(snapshot)
                liveTemp = if (fresh) temp else null
                liveHumidity = if (fresh) hum else null
                activity?.runOnUiThread {
                    if (_binding == null || !isAdded) return@runOnUiThread
                    val safeCtx = context ?: return@runOnUiThread
                    val zone = FarmZoneManager.getActiveZone(safeCtx)
                    if (zone.hasSensor) {
                        binding.tvZoneClimateVal.text = climateText()
                    }
                }
            }

            override fun onCancelled(error: DatabaseError) {}
        }
        sensorListener = listener
        ref.addValueEventListener(listener)
    }

    private fun stopSensorListener() {
        sensorListener?.let {
            FirebaseConfig.database().getReference("sensor_data").child("live").removeEventListener(it)
        }
        sensorListener = null
    }

    private fun stopCameraStream() {
        streamJob?.cancel()
        streamJob = null
        statusJob?.cancel()
        statusJob = null
        detectionsJob?.cancel()
        detectionsJob = null
        _binding?.ivDetectionOverlay?.clear()
        // Do NOT wipe CheckupSessionManager here: user may simply be navigating tabs or minimizing app
        stopSessionTicker()
    }

    // ─── AI Diagnostic Monitoring & Duration Tracking ───

    private fun setupCheckupSessionControls() {
        binding.btnScanMonitoring.setOnClickListener {
            val ctx = context ?: return@setOnClickListener
            it.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
            if (CheckupSessionManager.isSessionActive(ctx)) {
                confirmAndStopScan(ctx)
            } else {
                showScanSetupBottomSheet(ctx)
            }
        }
        updateSessionUI()
    }

    private fun confirmAndStopScan(ctx: Context) {
        val elapsedSec = CheckupSessionManager.getElapsedSeconds(ctx).coerceAtLeast(0L)
        val targetHours = (CheckupSessionManager.getDurationMinutes(ctx) / 60).coerceIn(1, 7)
        val dayNum = CheckupSessionManager.getActiveDayNumber(ctx)
        val batchId = CheckupSessionManager.getActiveBatchId(ctx)
        val batchName = CheckupSessionManager.getActiveBatchName(ctx).ifBlank { "Active Batch" }
        val nextSessionNum = CheckupSessionManager.getNextSessionIndexForToday(ctx, batchId)

        if (elapsedSec < 3600L) {
            val mins = elapsedSec / 60L
            val secs = elapsedSec % 60L
            val dialog = BottomSheetDialog(ctx)
            val sheet = DialogConfirmActionBinding.inflate(layoutInflater)
            dialog.setContentView(sheet.root)

            sheet.tvConfirmTitle.text = "Stop Day $dayNum • Session $nextSessionNum?"
            sheet.tvConfirmSubtitle.text = "$batchName • Target: $targetHours hour${if (targetHours > 1) "s" else ""}"
            sheet.tvConfirmMessage.text =
                "Recorded this session: ${mins}m ${secs}s\n\n" +
                    "Stopping now will save Session $nextSessionNum under Day $dayNum in History. You can resume Day $dayNum anytime today without creating Day ${dayNum + 1}."

            if (elapsedSec < 300L) {
                sheet.cardConfirmWarning.visibility = View.VISIBLE
                sheet.tvConfirmWarning.text =
                    "Heads up: Less than 5 minutes was recorded in this session. You can resume later today to accumulate more monitoring time for Day $dayNum."
            } else {
                sheet.cardConfirmWarning.visibility = View.GONE
            }

            sheet.btnConfirmNegative.text = "Keep Scanning"
            sheet.btnConfirmPositive.text = "Stop & Save"
            sheet.btnConfirmPositive.backgroundTintList = ContextCompat.getColorStateList(ctx, R.color.critical)

            sheet.btnConfirmNegative.setOnClickListener { dialog.dismiss() }
            sheet.btnConfirmPositive.setOnClickListener {
                dialog.dismiss()
                finishAndStoreMonitoringSession(ctx)
            }
            dialog.show()
        } else {
            finishAndStoreMonitoringSession(ctx)
        }
    }

    private fun showScanSetupBottomSheet(ctx: Context, preselectedBatchId: String? = null) {
        val density = ctx.resources.displayMetrics.density
        val dialog = BottomSheetDialog(ctx)
        val sheet = DialogScanMonitoringSetupBinding.inflate(LayoutInflater.from(ctx))
        dialog.setContentView(sheet.root)

        val activeBatches = CheckupSessionManager.getActiveBatches(ctx)
        val barnZone = FarmZoneManager.getActiveZone(ctx)
        var isNewBatch = preselectedBatchId.isNullOrBlank() || activeBatches.none { it.batchId == preselectedBatchId }
        var selectedPrevBatch = activeBatches.firstOrNull { it.batchId == preselectedBatchId } ?: activeBatches.firstOrNull()
        var selectedHours = 4

        val defaultBatchName = CheckupSessionManager.peekDefaultBatchName(ctx)
        sheet.etBatchName.setText(defaultBatchName)

        fun showInlineWarning(msg: String?) {
            if (msg.isNullOrBlank()) {
                sheet.cardValidationBanner.visibility = View.GONE
            } else {
                sheet.cardValidationBanner.visibility = View.VISIBLE
                sheet.tvValidationMessage.text = msg
            }
        }

        fun refreshBatchModeUI() {
            val primaryColor = ContextCompat.getColor(ctx, R.color.primary)
            val textPrimary = ContextCompat.getColor(ctx, R.color.text_primary)
            val strokeMuted = Color.parseColor("#CBD5E1")
            val bgGreen = Color.parseColor("#F0FDF4")
            val bgMuted = Color.parseColor("#F8FAFC")

            if (isNewBatch) {
                sheet.cardNewBatch.setCardBackgroundColor(bgGreen)
                sheet.cardNewBatch.strokeColor = primaryColor
                sheet.cardNewBatch.strokeWidth = (1.8f * density).toInt()
                sheet.tvNewBatchTitle.setTextColor(primaryColor)

                sheet.cardContinueBatch.setCardBackgroundColor(bgMuted)
                sheet.cardContinueBatch.strokeColor = strokeMuted
                sheet.cardContinueBatch.strokeWidth = (1.2f * density).toInt()
                sheet.tvContinueBatchTitle.setTextColor(textPrimary)

                sheet.tilBatchName.visibility = View.VISIBLE
                sheet.cardSelectedPrevBatch.visibility = View.GONE
                sheet.btnConfirmStartScan.text = "Start Day 1 Scan ($selectedHours hr${if (selectedHours > 1) "s" else ""})"
            } else {
                sheet.cardContinueBatch.setCardBackgroundColor(bgGreen)
                sheet.cardContinueBatch.strokeColor = primaryColor
                sheet.cardContinueBatch.strokeWidth = (1.8f * density).toInt()
                sheet.tvContinueBatchTitle.setTextColor(primaryColor)

                sheet.cardNewBatch.setCardBackgroundColor(bgMuted)
                sheet.cardNewBatch.strokeColor = strokeMuted
                sheet.cardNewBatch.strokeWidth = (1.2f * density).toInt()
                sheet.tvNewBatchTitle.setTextColor(textPrimary)

                sheet.tilBatchName.visibility = View.GONE
                val prev = selectedPrevBatch
                if (prev != null) {
                    val targetDay = CheckupSessionManager.getNextDayForBatch(ctx, prev.batchId)
                    val todayGroup = CheckupSessionManager.getTodayDayGroup(ctx, prev.batchId)
                    val nextSessionIdx = CheckupSessionManager.getNextSessionIndexForToday(ctx, prev.batchId)
                    val isSameDayResume = todayGroup != null

                    sheet.cardSelectedPrevBatch.visibility = View.VISIBLE
                    sheet.tvSelectedPrevBatchName.text = if (isSameDayResume) {
                        "${prev.batchName} • Day $targetDay (Session $nextSessionIdx)"
                    } else {
                        "${prev.batchName} • Day $targetDay"
                    }
                    sheet.tvSelectedPrevBatchMeta.text = if (isSameDayResume && todayGroup != null) {
                        val durToday = MonitoringCalendar.formatDurationCompact(todayGroup.totalRecordedSec)
                        "Today (${todayGroup.displayDate}): $durToday across ${todayGroup.sessions.size} session(s) • ${todayGroup.dayVerdict}"
                    } else {
                        "Previous: Day ${prev.latestDayNumber} (${prev.latestVerdict})"
                    }
                    sheet.tvChangePrevBatch.visibility = if (activeBatches.size > 1) View.VISIBLE else View.GONE
                    sheet.btnConfirmStartScan.text = if (isSameDayResume) {
                        "Resume Day $targetDay • Session $nextSessionIdx (${selectedHours}h)"
                    } else {
                        "Start Day $targetDay Scan ($selectedHours hr${if (selectedHours > 1) "s" else ""})"
                    }
                }
            }
        }

        if (activeBatches.isEmpty()) {
            sheet.cardContinueBatch.alpha = 0.55f
            sheet.tvContinueBatchSub.text = "No previous batch yet"
        }

        sheet.cardNewBatch.setOnClickListener {
            isNewBatch = true
            sheet.tilBatchName.error = null
            sheet.layoutPrevBatchList.visibility = View.GONE
            showInlineWarning(if (!isStreamReceivingFrames) "Camera is currently offline. You can still start for testing, or connect your AI Hub first to record live video." else null)
            refreshBatchModeUI()
        }

        sheet.cardContinueBatch.setOnClickListener {
            if (activeBatches.isEmpty()) {
                showInlineWarning("No previous batch found yet. Start a New Batch (Day 1) first!")
                return@setOnClickListener
            }
            isNewBatch = false
            showInlineWarning(if (!isStreamReceivingFrames) "Camera is currently offline. You can still start for testing, or connect your AI Hub first to record live video." else null)
            refreshBatchModeUI()
        }

        sheet.cardSelectedPrevBatch.setOnClickListener {
            if (activeBatches.size <= 1) return@setOnClickListener
            if (sheet.layoutPrevBatchList.visibility == View.VISIBLE) {
                sheet.layoutPrevBatchList.visibility = View.GONE
                return@setOnClickListener
            }
            sheet.layoutPrevBatchList.removeAllViews()
            for (b in activeBatches) {
                val card = com.google.android.material.card.MaterialCardView(ctx).apply {
                    layoutParams = android.widget.LinearLayout.LayoutParams(
                        android.widget.LinearLayout.LayoutParams.MATCH_PARENT,
                        android.widget.LinearLayout.LayoutParams.WRAP_CONTENT
                    ).apply { topMargin = (6 * density).toInt() }
                    radius = 12f * density
                    cardElevation = 0f
                    setCardBackgroundColor(if (b.batchId == selectedPrevBatch?.batchId) Color.parseColor("#F0FDF4") else Color.WHITE)
                    strokeColor = if (b.batchId == selectedPrevBatch?.batchId) ContextCompat.getColor(ctx, R.color.primary) else Color.parseColor("#E2E8F0")
                    strokeWidth = (1.2f * density).toInt()
                }
                val tv = android.widget.TextView(ctx).apply {
                    val targetDay = CheckupSessionManager.getNextDayForBatch(ctx, b.batchId)
                    val sameDay = CheckupSessionManager.isBatchActiveToday(ctx, b.batchId)
                    val nextSess = CheckupSessionManager.getNextSessionIndexForToday(ctx, b.batchId)
                    text = if (sameDay) {
                        "${b.batchName} • Resume Day $targetDay (Session $nextSess • ${b.latestVerdict})"
                    } else {
                        "${b.batchName} • Continue Day $targetDay (Prev: Day ${b.latestDayNumber} • ${b.latestVerdict})"
                    }
                    textSize = 12.5f
                    setTextColor(Color.parseColor("#0F172A"))
                    val pad = (12 * density).toInt()
                    setPadding(pad, pad, pad, pad)
                }
                card.addView(tv)
                card.setOnClickListener {
                    selectedPrevBatch = b
                    sheet.layoutPrevBatchList.visibility = View.GONE
                    refreshBatchModeUI()
                }
                sheet.layoutPrevBatchList.addView(card)
            }
            sheet.layoutPrevBatchList.visibility = View.VISIBLE
        }

        sheet.chipGroupHours.setOnCheckedStateChangeListener { _, checkedIds ->
            selectedHours = when (checkedIds.firstOrNull()) {
                R.id.chipHour1 -> 1
                R.id.chipHour2 -> 2
                R.id.chipHour3 -> 3
                R.id.chipHour4 -> 4
                R.id.chipHour5 -> 5
                R.id.chipHour6 -> 6
                R.id.chipHour7 -> 7
                else -> 0
            }
            sheet.tvDurationHint.text = when (selectedHours) {
                1 -> "1 hour — learns baseline quickly and detects behavior/movement changes once saved."
                in 2..7 -> "$selectedHours hours — builds and compares per-chicken baselines for anomaly detection."
                else -> "Please choose a duration between 1 and 7 hours."
            }
            refreshBatchModeUI()
        }

        // Initial validation / status banner
        when {
            !barnZone.hasCamera -> showInlineWarning("No camera is assigned to ${barnZone.barnName}. Please select a barn with a camera first.")
            !isStreamReceivingFrames -> showInlineWarning("Camera is currently offline. You can still start for testing, or connect your AI Hub first to record live video.")
            else -> showInlineWarning(null)
        }

        refreshBatchModeUI()

        sheet.btnCancelSetup.setOnClickListener { dialog.dismiss() }

        sheet.btnConfirmStartScan.setOnClickListener {
            if (!barnZone.hasCamera) {
                showInlineWarning("No camera is assigned to ${barnZone.barnName}. Please select a barn with a camera before scanning.")
                return@setOnClickListener
            }
            if (selectedHours !in 1..7) {
                showInlineWarning("Please select how many hours to scan (1 to 7 hours).")
                return@setOnClickListener
            }

            val batchId: String
            val batchName: String
            val dayNumber: Int

            if (isNewBatch) {
                val enteredName = sheet.etBatchName.text?.toString()?.trim().orEmpty()
                if (enteredName.isBlank()) {
                    sheet.tilBatchName.error = "Please enter a name for this batch (e.g., Batch #1)."
                    return@setOnClickListener
                }
                if (enteredName.length < 2) {
                    sheet.tilBatchName.error = "Batch name must be at least 2 characters."
                    return@setOnClickListener
                }
                val duplicate = activeBatches.any { it.batchName.equals(enteredName, ignoreCase = true) }
                if (duplicate) {
                    sheet.tilBatchName.error = "An active batch named \"$enteredName\" already exists. Use \"Previous Batch\" to continue it or pick a new name."
                    return@setOnClickListener
                }
                sheet.tilBatchName.error = null
                val (newId, _) = CheckupSessionManager.createNewBatch(ctx, enteredName)
                batchId = newId
                batchName = enteredName
                dayNumber = 1
            } else {
                val prev = selectedPrevBatch
                if (prev == null) {
                    showInlineWarning("Please choose a previous batch to continue, or switch to New Batch.")
                    return@setOnClickListener
                }
                batchId = prev.batchId
                batchName = prev.batchName
                dayNumber = CheckupSessionManager.getNextDayForBatch(ctx, prev.batchId)
            }

            CheckupSessionManager.startSession(
                context = ctx,
                durationMinutes = selectedHours * 60,
                barnZone = barnZone,
                batchId = batchId,
                batchName = batchName,
                dayNumber = dayNumber
            )
            updateSessionUI(isMonitoring = true)
            Toast.makeText(
                ctx,
                "Started $batchName • Day $dayNumber ($selectedHours hr baseline scan)",
                Toast.LENGTH_SHORT
            ).show()
            dialog.dismiss()
        }

        dialog.show()
    }

    private fun updateSessionUI(isMonitoring: Boolean = context?.let { CheckupSessionManager.isSessionActive(it) } ?: false) {
        val ctx = context ?: return
        if (_binding == null) return

        val active = isMonitoring && CheckupSessionManager.isSessionActive(ctx)
        if (active) {
            val batchId = CheckupSessionManager.getActiveBatchId(ctx)
            val batchName = CheckupSessionManager.getActiveBatchName(ctx).ifBlank { "Active Batch" }
            val dayNum = CheckupSessionManager.getActiveDayNumber(ctx)
            val targetHours = (CheckupSessionManager.getDurationMinutes(ctx) / 60).coerceIn(1, 7)
            val nextSess = CheckupSessionManager.getNextSessionIndexForToday(ctx, batchId)
            val priorDaySec = CheckupSessionManager.getTodayDayGroup(ctx, batchId)?.totalRecordedSec ?: 0.0

            binding.tvSessionTitle.text = "Scan Monitoring Active"
            binding.tvSessionSubtitle.text = if (priorDaySec > 0.0) {
                "Day $dayNum • Session $nextSess (Prior today: ${MonitoringCalendar.formatDurationCompact(priorDaySec)} / ${targetHours}h)"
            } else {
                "Recording Day $dayNum • Session $nextSess ($targetHours hr target)"
            }
            binding.viewSessionDot.backgroundTintList = ContextCompat.getColorStateList(ctx, R.color.accent_green)
            binding.layoutActiveSessionBanner.visibility = View.VISIBLE
            binding.tvSessionTimerLabel.text = "Session $nextSess Elapsed / Target (${targetHours}h):"
            binding.tvSessionBatchBadge.visibility = View.VISIBLE
            binding.tvSessionBatchBadge.text = "$batchName • Day $dayNum • S$nextSess"
            binding.btnScanMonitoring.text = "Stop Scanning"
            binding.btnScanMonitoring.backgroundTintList = ContextCompat.getColorStateList(ctx, R.color.critical)
            startSessionTicker()
        } else {
            binding.tvSessionTitle.text = "AI Health Checkup"
            binding.tvSessionSubtitle.text = "Record 1–7 hr daily baseline & behavior verdict"
            binding.viewSessionDot.backgroundTintList = ContextCompat.getColorStateList(ctx, R.color.text_muted)
            binding.layoutActiveSessionBanner.visibility = View.VISIBLE
            binding.tvSessionTimerLabel.text = "Monitoring duration:"
            binding.tvSessionCountdown.text = "--:--"
            binding.tvSessionBatchBadge.visibility = View.GONE
            binding.btnScanMonitoring.text = "Scan Monitoring"
            binding.btnScanMonitoring.backgroundTintList = ContextCompat.getColorStateList(ctx, R.color.primary)
            stopSessionTicker()
        }
    }

    private fun startSessionTicker() {
        if (sessionTickerJob?.isActive == true) return
        sessionTickerJob = viewLifecycleOwner.lifecycleScope.launch(Dispatchers.Main) {
            while (isActive) {
                val ctx = context ?: break
                if (_binding != null && CheckupSessionManager.isSessionActive(ctx)) {
                    if (CheckupSessionManager.isSessionExpired(ctx)) {
                        finishAndStoreMonitoringSession(ctx)
                        break
                    }
                    val elapsedSec = CheckupSessionManager.getElapsedSeconds(ctx).coerceAtLeast(0L)
                    val h = elapsedSec / 3600
                    val m = (elapsedSec % 3600) / 60
                    val s = elapsedSec % 60
                    binding.tvSessionCountdown.text = if (h > 0) {
                        String.format(Locale.getDefault(), "%02d:%02d:%02d", h, m, s)
                    } else {
                        String.format(Locale.getDefault(), "%02d:%02d", m, s)
                    }
                } else {
                    updateSessionUI(isMonitoring = false)
                    break
                }
                delay(1000)
            }
        }
    }

    private fun stopSessionTicker() {
        sessionTickerJob?.cancel()
        sessionTickerJob = null
    }

    private fun finishAndStoreMonitoringSession(ctx: Context) {
        if (!CheckupSessionManager.isSessionActive(ctx)) return

        val status = latestAiStatus
        val detectedCount = status?.flockCount ?: (binding.tvTelemetryCountVal.text.toString().toIntOrNull() ?: 0)
        val healthyCount = status?.healthyCount ?: detectedCount
        val illCount = (status?.unhealthyCount ?: 0) + (status?.warningCount ?: 0)
        val details = (status?.detections ?: emptyList()).mapNotNull { d ->
            val trackId = d.trackId ?: return@mapNotNull null
            if (trackId <= 0) return@mapNotNull null
            ChickenSessionDetail(
                chickenId = trackId,
                anomalyScore = d.anomalyScore ?: 0,
                anomalyTier = d.anomalyTier ?: "Normal",
                behavior = d.behavior.orEmpty(),
                geminiSummary = d.geminiSummary.orEmpty(),
                geminiVerified = d.geminiVerified == true,
                identityId = d.identityId.orEmpty(),
                assignedColorName = d.assignedColorName.orEmpty(),
                assignedColorHex = d.assignedColorHex.orEmpty(),
                visualSummary = d.visualSummary.orEmpty(),
                baselineStatus = d.baselineStatus.orEmpty()
            )
        }

        val barnZone = FarmZoneManager.getActiveZone(ctx)

        CheckupSessionManager.stopSession(
            context = ctx,
            totalFlock = detectedCount,
            healthyCount = healthyCount,
            illCount = illCount,
            barnZone = barnZone,
            chickenDetails = details
        ) { session ->
            val safeActivity = activity ?: return@stopSession
            safeActivity.runOnUiThread {
                if (!isAdded || safeActivity.isFinishing || safeActivity.isDestroyed) return@runOnUiThread
                val baseline = session.dayBaseline
                val baselineText = if (baseline != null && baseline.sampleCount > 0) {
                    val feedDur = MonitoringCalendar.formatDurationCompact(baseline.feedingDurationSec)
                    val drinkDur = MonitoringCalendar.formatDurationCompact(baseline.drinkingDurationSec)
                    "Walk ${baseline.walkPct}% • Peck ${baseline.peckPct}% • Rest ${baseline.restPct}% • Stand ${baseline.standPct}%" +
                        "\nFeeder: Eating ${baseline.eatingPct}% (${baseline.feedingEvents}x, $feedDur) • Waterer: Drinking ${baseline.drinkingPct}% (${baseline.drinkingEvents}x, $drinkDur)"
                } else {
                    "Health Index: ${session.healthIndex}"
                }
                val updatedBatch = CheckupSessionManager.getAllBatches(safeActivity)
                    .firstOrNull { it.batchId == session.effectiveBatchId }
                val dayGroup = updatedBatch?.days?.firstOrNull { it.dateKey == session.effectiveDateKey }
                val summaryDialog = BottomSheetDialog(safeActivity)
                val summarySheet = DialogConfirmActionBinding.inflate(layoutInflater)
                summaryDialog.setContentView(summarySheet.root)

                val reasonLine = if (baseline != null && baseline.verdictReason.isNotBlank()) {
                    "\nReason: ${baseline.verdictReason}"
                } else {
                    ""
                }
                val sessionWindow = listOf(session.effectiveStartTimeText, session.effectiveEndTimeText)
                    .filter { it.isNotBlank() }
                    .joinToString(" – ")
                val recordedStr = MonitoringCalendar.formatDuration(session.effectiveDurationSec)
                val targetStr = MonitoringCalendar.formatTargetDuration(session.effectiveTargetMinutes)

                summarySheet.tvConfirmTitle.text = "Day ${session.dayNumber} • Session ${session.sessionIndexInDay} Saved"
                summarySheet.tvConfirmSubtitle.text = "${session.effectiveBatchName} • ${session.effectiveDayVerdict}"
                val videoLine = if (session.videoPath.isNotBlank()) {
                    "\nVideo: Saved on PC (${session.videoPath})"
                } else {
                    "\nVideo: Not recorded (camera was offline)"
                }
                val dayProgressLine = if (dayGroup != null) {
                    "\nDay ${dayGroup.dayNumber} Total: ${MonitoringCalendar.formatDuration(dayGroup.totalRecordedSec)} / ${MonitoringCalendar.formatTargetDuration(dayGroup.dailyTargetMinutes)} (${dayGroup.sessions.size} session(s))"
                } else {
                    ""
                }
                val combinedLine = if (updatedBatch != null) {
                    "\n${updatedBatch.combinedSummary.title}: ${updatedBatch.combinedSummary.overallVerdict}"
                } else {
                    ""
                }
                summarySheet.tvConfirmMessage.text =
                    "Session Time: $sessionWindow ($recordedStr)\n" +
                        "Session Target: $targetStr$dayProgressLine$combinedLine\n\n" +
                        "Baseline: $baselineText$reasonLine\n" +
                        "Birds Scanned: ${session.totalFlock} (${session.healthyCount} normal, ${session.illCount} flagged)$videoLine"
                summarySheet.cardConfirmWarning.visibility = View.GONE
                summarySheet.btnConfirmNegative.text = "Close"
                summarySheet.btnConfirmPositive.text = "View History"
                summarySheet.btnConfirmNegative.setOnClickListener { summaryDialog.dismiss() }
                summarySheet.btnConfirmPositive.setOnClickListener {
                    summaryDialog.dismiss()
                    (safeActivity as? MainActivity)?.navigateToTab(R.id.navigation_history)
                }
                summaryDialog.show()
            }
        }

        updateSessionUI(isMonitoring = false)
    }

    private fun showScheduleCheckupDialog() {
        val ctx = context ?: return
        val dialog = BottomSheetDialog(ctx)
        val dialogBinding = DialogScheduleCheckupBinding.inflate(layoutInflater)
        dialog.setContentView(dialogBinding.root)

        var selectedHour = CheckupSessionManager.getScheduledHour(ctx)
        var selectedMinute = CheckupSessionManager.getScheduledMinute(ctx)
        var selectedDuration = CheckupSessionManager.getScheduledDuration(ctx)
        var selectedRepeat = CheckupSessionManager.getScheduledRepeat(ctx)
        val isEnabled = CheckupSessionManager.isScheduleEnabled(ctx)

        dialogBinding.switchScheduleActive.isChecked = isEnabled

        fun updateTimeDisplay() {
            val amPm = if (selectedHour >= 12) "PM" else "AM"
            val displayHour = if (selectedHour % 12 == 0) 12 else selectedHour % 12
            dialogBinding.tvSelectedTime.text = String.format(Locale.getDefault(), "%02d:%02d %s", displayHour, selectedMinute, amPm)
        }
        updateTimeDisplay()

        // Time Picker Click
        dialogBinding.cardPickTime.setOnClickListener {
            val picker = MaterialTimePicker.Builder()
                .setTimeFormat(TimeFormat.CLOCK_12H)
                .setHour(selectedHour)
                .setMinute(selectedMinute)
                .setTitleText("Select Checkup Time")
                .setTheme(R.style.ThemeOverlay_PoultrySense_TimePicker)
                .build()
//

            picker.addOnPositiveButtonClickListener {
                selectedHour = picker.hour
                selectedMinute = picker.minute
                updateTimeDisplay()
            }
            picker.show(parentFragmentManager, "CHECKUP_TIME_PICKER")
        }

        // Duration Chips Pre-selection
        when (selectedDuration) {
            5 -> dialogBinding.chipDur5.isChecked = true
            10 -> dialogBinding.chipDur10.isChecked = true
            15 -> dialogBinding.chipDur15.isChecked = true
            30 -> dialogBinding.chipDur30.isChecked = true
            60 -> dialogBinding.chipDur60.isChecked = true
            120 -> dialogBinding.chipDur120.isChecked = true
            0 -> dialogBinding.chipDurContinuous.isChecked = true
            else -> dialogBinding.chipDur30.isChecked = true
        }

        // Repeat Chips Pre-selection
        when (selectedRepeat) {
            "Daily" -> dialogBinding.chipRepeatDaily.isChecked = true
            "Weekdays" -> dialogBinding.chipRepeatWeekdays.isChecked = true
            "Once" -> dialogBinding.chipRepeatOnce.isChecked = true
            else -> dialogBinding.chipRepeatDaily.isChecked = true
        }

        // Duration change listener
        dialogBinding.chipGroupDuration.setOnCheckedStateChangeListener { _, checkedIds ->
            selectedDuration = when {
                checkedIds.contains(R.id.chipDur5) -> 5
                checkedIds.contains(R.id.chipDur10) -> 10
                checkedIds.contains(R.id.chipDur15) -> 15
                checkedIds.contains(R.id.chipDur30) -> 30
                checkedIds.contains(R.id.chipDur60) -> 60
                checkedIds.contains(R.id.chipDur120) -> 120
                checkedIds.contains(R.id.chipDurContinuous) -> 0
                else -> 30
            }
        }

        // Repeat change listener
        dialogBinding.chipGroupRepeat.setOnCheckedStateChangeListener { _, checkedIds ->
            selectedRepeat = when {
                checkedIds.contains(R.id.chipRepeatDaily) -> "Daily"
                checkedIds.contains(R.id.chipRepeatWeekdays) -> "Weekdays"
                checkedIds.contains(R.id.chipRepeatOnce) -> "Once"
                else -> "Daily"
            }
        }

        // Cancel
        dialogBinding.btnCancelSchedule.setOnClickListener {
            dialog.dismiss()
        }

        // Save
        dialogBinding.btnSaveSchedule.setOnClickListener {
            val enabled = dialogBinding.switchScheduleActive.isChecked
            CheckupSessionManager.setScheduleEnabled(ctx, enabled)
            CheckupSessionManager.saveSchedule(
                context = ctx,
                hour = selectedHour,
                minute = selectedMinute,
                durationMinutes = selectedDuration,
                repeatMode = selectedRepeat,
                enabled = enabled,
                dateMillis = System.currentTimeMillis()
            )
            updateSessionUI()
            Toast.makeText(ctx, "Checkup schedule saved!", Toast.LENGTH_SHORT).show()
            dialog.dismiss()
        }

        dialog.show()
    }

    // ─── Cute Chicken Mascot Side-Popup & Auto-Detect Actions ───

    private fun setupCuteMascotAlert() {
        binding.btnDismissMascotAlert.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
            hideCuteMascotAlert()
        }

        binding.btnMascotAutoDetect.setOnClickListener {
            it.performHapticFeedback(HapticFeedbackConstants.KEYBOARD_TAP)
            triggerAutoDiscovery()
        }
    }

    private fun triggerAutoDiscovery() {
        val ctx = context ?: return
        binding.tvMascotTitle.text = "Searching Wi-Fi..."
        binding.tvMascotMessage.text = "Scanning network for your AI Camera Hub. Please ensure PC server is running..."
        binding.btnMascotAutoDetect.isEnabled = false

        viewLifecycleOwner.lifecycleScope.launch {
            try {
                val discoveredIp = AiServerScanner.discoverServer(ctx) { progress ->
                    if (_binding != null) {
                        binding.tvMascotMessage.text = progress
                    }
                }

                if (_binding == null) return@launch
                binding.btnMascotAutoDetect.isEnabled = true

                if (discoveredIp != null) {
                    val isRemote = discoveredIp.startsWith("100.") || discoveredIp.startsWith("http", ignoreCase = true)
                    ServerPreferences.saveIp(ctx, discoveredIp, isRemoteOverride = isRemote)
                    binding.tvMascotTitle.text = "Found AI Hub"
                    binding.tvMascotMessage.text = "Connected to $discoveredIp! Resuming camera stream..."
                    Toast.makeText(ctx, "Connected to AI Hub: $discoveredIp", Toast.LENGTH_SHORT).show()
                    delay(1200)
                    hideCuteMascotAlert()
                    startCameraStream()
                } else {
                    binding.tvMascotTitle.text = "Hub Not Found"
                    binding.tvMascotMessage.text = "Couldn't reach AI Hub on Wi-Fi. Make sure your PC server is running and retry!"
                }
            } catch (e: Exception) {
                if (_binding != null) {
                    binding.btnMascotAutoDetect.isEnabled = true
                    binding.tvMascotTitle.text = "Scan Error"
                    binding.tvMascotMessage.text = "Error scanning network. Please check Wi-Fi connection."
                }
            }
        }
    }

    private fun showCuteMascotAlert(title: String, message: String, isOfflinePrompt: Boolean = false) {
        if (_binding == null) return
        if (isOfflinePrompt && hasShownOfflineMascotAlert) return
        if (isOfflinePrompt) {
            hasShownOfflineMascotAlert = true
        }

        binding.tvMascotTitle.text = title
        binding.tvMascotMessage.text = message

        if (binding.cardCuteMascotAlert.visibility != View.VISIBLE) {
            binding.cardCuteMascotAlert.visibility = View.VISIBLE
            binding.cardCuteMascotAlert.alpha = 0f
            binding.cardCuteMascotAlert.translationX = 350f
            binding.cardCuteMascotAlert.animate()
                .alpha(1f)
                .translationX(0f)
                .setDuration(380)
                .setInterpolator(OvershootInterpolator(1.05f))
                .start()
        }

        startChickenBobbing()
    }

    private fun hideCuteMascotAlert() {
        if (_binding == null) return
        stopChickenBobbing()
        binding.cardCuteMascotAlert.animate()
            .alpha(0f)
            .translationX(350f)
            .setDuration(240)
            .withEndAction {
                if (_binding != null) {
                    binding.cardCuteMascotAlert.visibility = View.GONE
                }
            }
            .start()
    }

    private fun startChickenBobbing() {
        chickenBobAnimator?.cancel()
        chickenBobAnimator = ObjectAnimator.ofFloat(
            binding.imgMascotChicken,
            "translationY",
            0f, -8f, 0f
        ).apply {
            duration = 1000
            repeatMode = ValueAnimator.REVERSE
            repeatCount = ValueAnimator.INFINITE
            interpolator = AccelerateDecelerateInterpolator()
            start()
        }
    }

    private fun stopChickenBobbing() {
        chickenBobAnimator?.cancel()
        chickenBobAnimator = null
        _binding?.imgMascotChicken?.translationY = 0f
    }

    private fun shakeView(view: View) {
        val anim = ObjectAnimator.ofFloat(view, "translationX", 0f, -24f, 24f, -18f, 18f, -10f, 10f, 0f)
        anim.duration = 480
        anim.interpolator = AccelerateDecelerateInterpolator()
        anim.start()
    }

    override fun onDestroyView() {
        FarmZoneManager.removeListener(zoneListener)
        super.onDestroyView()
        stopChickenBobbing()
        stopSessionTicker()
        stopSensorListener()
        stopCameraStream()
        lastSyncedZoneId = null
        lastSyncedCameraIndex = -1
        _binding = null
    }
}
