package com.example.poultrysense.data

import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.database.DatabaseReference

/**
 * Every live-alert node is partitioned by Firebase account UID:
 *
 *   active_alerts/{uid}/chicken_#
 *   persistent_alerts/{uid}/identity
 *   diagnostic_verdicts/{uid}/latest
 *
 * The Python vision server writes through the unauthenticated REST API, so it
 * cannot use the per-user security rules. Instead the signed-in app publishes
 * its UID to `system_control/alert_owner_uid`; the server reads that value and
 * writes only into that account's partition. A second account therefore never
 * inherits the first account's live alerts or verdict history.
 */
object AlertScope {

    fun currentUid(): String? = try {
        FirebaseAuth.getInstance().currentUser?.uid?.takeIf { it.isNotBlank() }
    } catch (_: Exception) {
        null
    }

    /** Account-scoped reference for an alert root, or null when signed out. */
    fun ref(base: String): DatabaseReference? = try {
        currentUid()?.let { uid ->
            FirebaseConfig.database().getReference(base).child(uid)
        }
    } catch (_: Exception) {
        null
    }

    /**
     * Tells the edge AI server which account owns the live stream. An empty
     * value intentionally sends the server back to its legacy (global) nodes,
     * which are no longer read by signed-in clients.
     */
    fun publishOwnerUid(uid: String? = currentUid()) {
        try {
            FirebaseConfig.database()
                .getReference("system_control")
                .child("alert_owner_uid")
                .setValue(uid.orEmpty())
        } catch (_: Exception) {
            // Offline: the value will be republished the next time the app opens.
        }
    }
}
