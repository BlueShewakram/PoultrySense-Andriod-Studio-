"""Tests for sms-gate.app SMS dispatch, flagged-only scan gating, and PH E.164 normalization.

Run from the repository root:
    python poultrysense_ai/tests/test_sms_gating.py -v
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import poultrysense_ai as ps


class PhoneNormalizationTests(unittest.TestCase):
    def test_converts_local_ph_number_to_e164(self):
        self.assertEqual(ps._normalize_phone_e164("09451904171"), "+639451904171")
        self.assertEqual(ps._normalize_phone_e164("0945-190-4171"), "+639451904171")
        self.assertEqual(ps._normalize_phone_e164(" 0917 123 4567 "), "+639171234567")

    def test_converts_639_without_plus_to_e164(self):
        self.assertEqual(ps._normalize_phone_e164("639451904171"), "+639451904171")

    def test_preserves_existing_e164(self):
        self.assertEqual(ps._normalize_phone_e164("+639451904171"), "+639451904171")
        self.assertEqual(ps._normalize_phone_e164("+15551234567"), "+15551234567")


class SmsGateUrlResolutionTests(unittest.TestCase):
    def test_appends_message_to_local_base_url(self):
        self.assertEqual(
            ps._resolve_sms_gate_url("http://192.168.1.50:8080"),
            "http://192.168.1.50:8080/message",
        )
        self.assertEqual(
            ps._resolve_sms_gate_url("http://192.168.1.50:8080/message/"),
            "http://192.168.1.50:8080/message",
        )

    def test_handles_cloud_api_urls(self):
        self.assertEqual(
            ps._resolve_sms_gate_url("https://api.sms-gate.app/3rdparty/v1"),
            "https://api.sms-gate.app/3rdparty/v1/messages",
        )
        self.assertEqual(
            ps._resolve_sms_gate_url("https://api.sms-gate.app/3rdparty/v1/messages"),
            "https://api.sms-gate.app/3rdparty/v1/messages",
        )


class SmsGateDispatchTests(unittest.TestCase):
    def setUp(self):
        ps.reset_global_cooldown()

    def tearDown(self):
        ps.reset_global_cooldown()

    def test_dispatches_via_sms_gate_with_basic_auth_and_normalized_ph_number(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 202
        mock_resp.json.return_value = {"id": "msg_123", "state": "Pending"}

        env_vars = {
            "SMS_GATE_URL": "http://192.168.1.50:8080",
            "SMS_GATE_USERNAME": "farm_user",
            "SMS_GATE_PASSWORD": "secret",
            "SMS_GATE_SIM_NUMBER": "1",
            "SMS_GATE_DEVICE_ID": "dev_abc",
            "FARMER_ALERT_PHONE_NUMBER": "",
        }
        cloud = {"sms_alerts_enabled": True, "farmer_phone_number": "09451904171"}

        with patch.dict(os.environ, env_vars, clear=False):
            with patch.object(ps, "get_cloud_sms_settings", return_value=cloud):
                with patch.object(ps.requests, "post", return_value=mock_resp) as mock_post:
                    ok = ps._dispatch_sms("Alert test", enforce_cooldown=False)

        self.assertTrue(ok)
        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], "http://192.168.1.50:8080/message")
        self.assertEqual(kwargs["auth"], ("farm_user", "secret"))
        self.assertEqual(
            kwargs["json"],
            {
                "textMessage": {"text": "Alert test"},
                "phoneNumbers": ["+639451904171"],
                "simNumber": 1,
                "deviceId": "dev_abc",
            },
        )

    def test_skips_when_in_app_switch_is_off(self):
        env_vars = {
            "SMS_GATE_URL": "http://192.168.1.50:8080/message",
            "SMS_GATE_USERNAME": "farm_user",
            "SMS_GATE_PASSWORD": "secret",
        }
        cloud = {"sms_alerts_enabled": False, "farmer_phone_number": "09451904171"}
        with patch.dict(os.environ, env_vars, clear=False):
            with patch.object(ps, "get_cloud_sms_settings", return_value=cloud):
                with patch.object(ps.requests, "post") as mock_post:
                    ok = ps._dispatch_sms("Alert test", enforce_cooldown=False)

        self.assertFalse(ok)
        mock_post.assert_not_called()

    def test_returns_false_on_gateway_http_error(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"

        env_vars = {
            "SMS_GATE_URL": "http://192.168.1.50:8080/message",
            "SMS_GATE_USERNAME": "farm_user",
            "SMS_GATE_PASSWORD": "wrong",
            "FARMER_ALERT_PHONE_NUMBER": "+639451904171",
        }
        with patch.dict(os.environ, env_vars, clear=False):
            with patch.object(ps, "get_cloud_sms_settings", return_value=None):
                with patch.object(ps.requests, "post", return_value=mock_resp):
                    ok = ps._dispatch_sms("Alert test", enforce_cooldown=False)

        self.assertFalse(ok)


class ScanSummarySmsGatingTests(unittest.TestCase):
    def test_skips_sms_when_no_birds_flagged(self):
        with patch.object(ps, "_dispatch_sms") as mock_dispatch:
            result = ps.send_scan_summary_sms("Barn 1", total=10, warnings=0, alerts=0, duration_sec=60.0)
        self.assertFalse(result)
        mock_dispatch.assert_not_called()

    def test_sends_gsm7_sms_when_warning_present(self):
        with patch.object(ps, "get_current_climate", return_value=(30.0, 65.0, "30.0°C • 65.0% Hum")):
            with patch.object(ps, "_dispatch_sms", return_value=True) as mock_dispatch:
                result = ps.send_scan_summary_sms("Barn 1", total=10, warnings=1, alerts=0, duration_sec=120.0)
        self.assertTrue(result)
        mock_dispatch.assert_called_once()
        body = mock_dispatch.call_args[0][0]
        self.assertIn("Warnings: 1", body)
        self.assertIn("Action: Review warning birds", body)
        self.assertNotIn("°", body)
        self.assertNotIn("•", body)
        self.assertEqual(mock_dispatch.call_args[1].get("enforce_cooldown"), False)

    def test_sends_alert_sms_when_alert_present(self):
        with patch.object(ps, "get_current_climate", return_value=(None, None, "Unavailable")):
            with patch.object(ps, "_dispatch_sms", return_value=True) as mock_dispatch:
                result = ps.send_scan_summary_sms("Barn 1", total=5, warnings=0, alerts=2, duration_sec=60.0)
        self.assertTrue(result)
        mock_dispatch.assert_called_once()
        body = mock_dispatch.call_args[0][0]
        self.assertIn("Alerts: 2", body)
        self.assertIn("Action: Inspect alert birds now", body)


class ScanStopSmsIntegrationTests(unittest.TestCase):
    def setUp(self):
        with ps._scan_lock:
            ps._scan_state["active"] = True
            ps._scan_state["started_at"] = 1000.0
            ps._scan_state["seen_ids"] = {1, 2}
            ps._scan_state["warning_ids"] = set()
            ps._scan_state["alert_ids"] = set()
            ps._scan_state["critical_immobile_ids"] = set()
            ps._scan_state["chickens"] = {}

    def tearDown(self):
        with ps._scan_lock:
            ps._scan_state["active"] = False
            ps._scan_state["warning_ids"] = set()
            ps._scan_state["alert_ids"] = set()

    def test_scan_stop_skips_sms_when_healthy(self):
        with patch.object(ps, "monitoring_service", None):
            with patch.object(ps, "send_scan_summary_sms") as mock_sms:
                summary = ps.scan_stop("Barn 1")
        self.assertFalse(summary["sms_sent"])
        mock_sms.assert_not_called()

    def test_scan_stop_triggers_sms_when_flagged(self):
        with ps._scan_lock:
            ps._scan_state["warning_ids"] = {1}
        with patch.object(ps, "monitoring_service", None):
            with patch.object(ps, "send_scan_summary_sms", return_value=True) as mock_sms:
                summary = ps.scan_stop("Barn 1")
                for _ in range(50):
                    if mock_sms.called:
                        break
                    import time
                    time.sleep(0.02)
        self.assertTrue(summary["sms_sent"])
        mock_sms.assert_called_once()


if __name__ == "__main__":
    unittest.main()
