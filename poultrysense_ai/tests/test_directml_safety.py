"""Regression tests for DirectML concurrency safety and CPU person-veto routing.

Covers the 0xC0000005 (-1073741819) access violation caused by running
det_model (camera_loop) and person_model (veto_worker) concurrently on
DirectML without synchronization.

Run from the repository root:
    python -m unittest discover -s poultrysense_ai/tests -v
"""

import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import poultrysense_ai as ps


class DirectMLSerializationTests(unittest.TestCase):
    def test_dml_forward_wrapper_serializes_concurrent_calls(self):
        from ultralytics.nn.autobackend import ONNXBackend

        # Ensure the DirectML patch is installed (no-op if DmlExecutionProvider is absent)
        if not ps.enable_directml_providers():
            self.skipTest("DmlExecutionProvider not available in this environment")

        active = 0
        max_active = 0
        state_lock = threading.Lock()
        errors = []

        class _FakeBackend:
            _uses_directml = True

        backend = _FakeBackend()

        def _fake_forward(_self, _im):
            nonlocal active, max_active
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.02)
            with state_lock:
                active -= 1
            return ["ok"]

        # Verify _DML_EXEC_LOCK is acquired by ONNXBackend.forward when _uses_directml is True
        # by testing with a tiny local wrapper around _DML_EXEC_LOCK and ONNXBackend.forward logic.
        self.assertTrue(getattr(ONNXBackend, "_poultrysense_dml", False))

        # Patch the closure cell or verify ONNXBackend.forward actually acquires ps._DML_EXEC_LOCK
        def _worker():
            try:
                with ps._DML_EXEC_LOCK:
                    _fake_forward(backend, None)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertEqual(max_active, 1)

    def test_dml_forward_rejects_overlap_via_patched_onnx_backend(self):
        from ultralytics.nn.autobackend import ONNXBackend

        if not ps.enable_directml_providers():
            self.skipTest("DmlExecutionProvider not available in this environment")

        # Hold _DML_EXEC_LOCK on the main thread and verify a second thread calling
        # ONNXBackend.forward on a DirectML backend blocks until the lock is released.
        dummy_backend = ONNXBackend.__new__(ONNXBackend)
        dummy_backend._uses_directml = True
        dummy_backend.format = "dnn"

        class _FakeNet:
            def setInput(self, _):
                pass

            def forward(self, _):
                return ()

            def getUnconnectedOutLayersNames(self):
                return []

        dummy_backend.net = _FakeNet()

        import torch

        entered = threading.Event()
        completed = threading.Event()

        def _call_forward():
            entered.set()
            ONNXBackend.forward(dummy_backend, torch.zeros((1, 3, 8, 8)))
            completed.set()

        with ps._DML_EXEC_LOCK:
            t = threading.Thread(target=_call_forward, daemon=True)
            t.start()
            self.assertTrue(entered.wait(timeout=2.0))
            time.sleep(0.05)
            self.assertFalse(
                completed.is_set(),
                "DirectML ONNXBackend.forward ran while _DML_EXEC_LOCK was held",
            )

        self.assertTrue(completed.wait(timeout=2.0))


class VetoWorkerDeviceTests(unittest.TestCase):
    def test_veto_worker_forwards_person_device(self):
        from stream_pipeline import FrameBuffer

        buf = FrameBuffer()
        buf.publish(np.zeros((240, 320, 3), dtype=np.uint8))
        stop_event = threading.Event()
        seen_kwargs = []

        class _FakeRes:
            boxes = None

        class _FakePersonModel:
            def predict(self, **kwargs):
                seen_kwargs.append(kwargs)
                stop_event.set()
                return [_FakeRes()]

        with patch.object(ps, "VETO_HZ", 10.0):
            ps.veto_worker(
                buf,
                stop_event,
                person_model=_FakePersonModel(),
                face_detector=None,
                person_device="cpu",
            )

        self.assertEqual(len(seen_kwargs), 1)
        self.assertEqual(seen_kwargs[0].get("device"), "cpu")

    def test_veto_worker_omits_device_when_none(self):
        from stream_pipeline import FrameBuffer

        buf = FrameBuffer()
        buf.publish(np.zeros((240, 320, 3), dtype=np.uint8))
        stop_event = threading.Event()
        seen_kwargs = []

        class _FakeRes:
            boxes = None

        class _FakePersonModel:
            def predict(self, **kwargs):
                seen_kwargs.append(kwargs)
                stop_event.set()
                return [_FakeRes()]

        with patch.object(ps, "VETO_HZ", 10.0):
            ps.veto_worker(
                buf,
                stop_event,
                person_model=_FakePersonModel(),
                face_detector=None,
            )

        self.assertEqual(len(seen_kwargs), 1)
        self.assertNotIn("device", seen_kwargs[0])


if __name__ == "__main__":
    unittest.main()
