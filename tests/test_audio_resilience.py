from __future__ import annotations

import threading
import time
import types
import unittest
from unittest.mock import patch

from player import audio_devices as AD
from player import audio_monitor as AM


class AudioResilienceTests(unittest.TestCase):
    def test_enumerate_sorts_wasapi_before_directsound_and_mme(self):
        fake_apis = [
            {"name": "MME"},
            {"name": "Windows DirectSound"},
            {"name": "Windows WASAPI"},
        ]
        fake_devs = [
            {"name": "Headphones (BT-05)", "max_output_channels": 2, "hostapi": 0},
            {"name": "Headphones (BT-05)", "max_output_channels": 2, "hostapi": 1},
            {"name": "Headphones (BT-05)", "max_output_channels": 2, "hostapi": 2},
        ]
        fake_sd = types.SimpleNamespace(
            query_devices=lambda: fake_devs,
            query_hostapis=lambda: fake_apis,
        )
        with patch.dict("sys.modules", {"sounddevice": fake_sd}):
            ordered = AD.enumerate_output_devices()
        self.assertEqual([d.hostapi for d in ordered], ["Windows WASAPI", "Windows DirectSound", "MME"])
        self.assertEqual([d.index for d in ordered], [2, 1, 0])

    def test_resolve_stream_sample_rate_falls_back_to_wasapi_48000(self):
        def check_output_settings(*, device, channels, dtype, samplerate):
            if samplerate == 44100:
                raise RuntimeError("Invalid sample rate")

        fake_sd = types.SimpleNamespace(
            query_devices=lambda: [{"name": "BT-05", "max_output_channels": 2, "default_samplerate": 48000.0}],
            check_output_settings=check_output_settings,
        )
        self.assertEqual(AM.resolve_stream_sample_rate(fake_sd, 0, 44100), 48000)

    def test_format_output_error_adds_wasapi_hint_for_mme_error_6(self):
        msg = AM.format_output_error(
            RuntimeError("Unanticipated host error [PaErrorCode -9999]: 'There is no driver installed on your system.' [MME error 6]")
        )
        self.assertIn("Windows WASAPI", msg)
        self.assertIn("safety ramp", msg)

    def test_disarm_joins_previous_worker_before_returning(self):
        closed = threading.Event()
        entered = threading.Event()

        class FakeStream:
            def __enter__(self):
                entered.set()
                return self

            def __exit__(self, *exc):
                time.sleep(0.05)
                closed.set()
                return False

            def write(self, frames):
                time.sleep(0.02)
                return False

        fake_sd = types.SimpleNamespace(
            query_devices=lambda: [{"name": "BT-05", "max_output_channels": 2, "default_samplerate": 44100.0}],
            RawOutputStream=lambda **kwargs: FakeStream(),
        )
        mon = AM.HeadphoneMonitor()
        state = {"active": True, "volume": 10, "freq": 600, "amType": "none", "amDepth": 0, "amFreq": 0,
                 "secondaryAmType": "none", "secondaryAmDepth": 0, "secondaryAmFreq": 0,
                 "fmType": "none", "fmDepth": 0, "fmFreq": 0, "rampTarget": 10, "rampRate": 0}
        with patch.object(AM, "_sounddevice", return_value=fake_sd):
            mon.arm(0, "BT-05", state, state, gain=0.05, start_paused=True)
            self.assertTrue(entered.wait(timeout=1.0))
            mon.disarm()
            self.assertTrue(closed.is_set(), "disarm() must wait for stream exit before returning")


if __name__ == "__main__":
    unittest.main()
