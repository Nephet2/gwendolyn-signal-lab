from __future__ import annotations

import math
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

import av
import numpy as np

from player.audio_monitor import HeadphoneMonitor, MONITOR_MAX_GAIN
from player.mp3_track import (
    AudioTrack,
    CROSSFADE_SECONDS,
    TARGET_SAMPLE_RATE,
    apply_gain_ramp_pcm16,
    compute_sync_action,
    matching_audio_file,
)


def _write_test_wav(path: Path, *, sample_rate: int = 44100, duration_s: float = 2.0,
                    freq_l: float = 440.0, freq_r: float = 660.0, amp: float = 0.6) -> None:
    n = int(round(sample_rate * duration_s))
    t = np.arange(n, dtype=np.float64) / sample_rate
    left = np.sin(2.0 * math.pi * freq_l * t) * amp
    right = np.sin(2.0 * math.pi * freq_r * t) * amp
    stereo = np.column_stack((left, right))
    pcm = np.clip(np.rint(stereo * 32767.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())


def _write_step_wav(path: Path, *, sample_rate: int = 44100, duration_s: float = 2.0) -> None:
    """First half constant +20000, second half constant -20000 for testing seek crossfades."""
    n = int(round(sample_rate * duration_s))
    half = n // 2
    stereo = np.empty((n, 2), dtype="<i2")
    stereo[:half] = 20000
    stereo[half:] = -20000
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(stereo.tobytes())


def _write_test_mp3(path: Path, *, sample_rate: int = 48000, duration_s: float = 2.0,
                    channels: int = 2, freq: float = 500.0) -> None:
    layout = "stereo" if channels == 2 else "mono"
    n = int(round(sample_rate * duration_s))
    t = np.arange(n, dtype=np.float32) / sample_rate
    sig = (np.sin(2.0 * math.pi * freq * t) * 0.5).astype(np.float32)
    with av.open(str(path), mode="w", format="mp3") as container:
        stream = container.add_stream("libmp3lame", rate=sample_rate)
        stream.layout = layout
        chunk = 1152
        for start in range(0, n, chunk):
            part = sig[start:start + chunk]
            if len(part) < chunk:
                part = np.pad(part, (0, chunk - len(part)))
            if channels == 2:
                arr = np.vstack((part, part * 0.5))
            else:
                arr = part.reshape(1, -1)
            frame = av.AudioFrame.from_ndarray(arr, format="fltp", layout=layout)
            frame.sample_rate = sample_rate
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)


class _FakeRawOutputStream:
    def __init__(self, writes: list[bytes], **kwargs):
        self.writes = writes
        self.kwargs = kwargs

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def write(self, data: bytes):
        self.writes.append(data)
        time.sleep(0.005)
        return False


class _FakeSoundDevice:
    def __init__(self, writes: list[bytes]):
        self.writes = writes
        self.last_kwargs: dict = {}

    def query_devices(self):
        return [{"name": "Test Headphones", "max_output_channels": 2}]

    def RawOutputStream(self, **kwargs):
        self.last_kwargs = dict(kwargs)
        return _FakeRawOutputStream(self.writes, **kwargs)


class Mp3PlaybackTests(unittest.TestCase):
    def test_matching_audio_file_windows_and_uri(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "Session 01.mp4"
            mp3 = root / "Session 01.mp3"
            video.write_bytes(b"")
            mp3.write_bytes(b"")
            self.assertEqual(matching_audio_file(str(video)), mp3)
            self.assertEqual(matching_audio_file(video.as_uri()), mp3)
            self.assertIsNone(matching_audio_file(str(root / "Missing.mp4")))

    def test_compute_sync_action_deadband_drift_and_hard_seek(self):
        # Within deadband (<= 20 ms)
        seek, rate, drift = compute_sync_action(1000.0, 1015.0, 1.0)
        self.assertFalse(seek)
        self.assertAlmostEqual(rate, 1.0, places=5)
        self.assertAlmostEqual(drift, 15.0, places=5)

        # Moderate positive drift (100 ms): gently speed up
        seek, rate, drift = compute_sync_action(1000.0, 1100.0, 1.0)
        self.assertFalse(seek)
        self.assertGreater(rate, 1.0)
        self.assertLessEqual(rate, 1.06)

        # Moderate negative drift (-100 ms) at 2.0x playback rate: gently slow down from 2.0x
        seek, rate, drift = compute_sync_action(1100.0, 1000.0, 2.0)
        self.assertFalse(seek)
        self.assertLess(rate, 2.0)
        self.assertGreater(rate, 1.85)

        # Large drift (> 250 ms): trigger hard seek
        seek, rate, drift = compute_sync_action(1000.0, 1400.0, 0.5)
        self.assertTrue(seek)
        self.assertAlmostEqual(rate, 0.5, places=5)
        self.assertAlmostEqual(drift, 400.0, places=5)

    def test_mp3_decode_resamples_to_44100_stereo(self):
        with tempfile.TemporaryDirectory() as folder:
            mp3_path = Path(folder) / "tone_48k_mono.mp3"
            _write_test_mp3(mp3_path, sample_rate=48000, duration_s=1.5, channels=1, freq=440.0)
            for prefer_ffmpeg, expected_backend in ((False, "pyav"), (True, "ffmpeg")):
                with self.subTest(backend=expected_backend):
                    track = AudioTrack(mp3_path, prefer_ffmpeg=prefer_ffmpeg)
                    try:
                        self.assertEqual(track.backend_name, expected_backend)
                        self.assertEqual(track.sample_rate, TARGET_SAMPLE_RATE)
                        self.assertGreaterEqual(track.duration_ms, 1300)
                        block = track.read_resampled(4410, rate=1.0)
                        self.assertEqual(block.shape, (4410, 2))
                        self.assertEqual(block.dtype, np.int16)
                        self.assertGreater(np.max(np.abs(block)), 1000)
                        self.assertLess(np.max(np.abs(block[:, 0].astype(int) - block[:, 1].astype(int))), 5)
                        # Verify seek works on both backends
                        track.seek_ms(750.0, crossfade=True)
                        sought = track.read_resampled(1323, rate=1.0)
                        self.assertEqual(sought.shape, (1323, 2))
                        self.assertGreater(np.max(np.abs(sought)), 1000)
                    finally:
                        track.close()

    def test_seek_crossfade_prevents_hard_discontinuity(self):
        with tempfile.TemporaryDirectory() as folder:
            wav_path = Path(folder) / "step.wav"
            _write_step_wav(wav_path, duration_s=2.0)
            track = AudioTrack(wav_path)
            try:
                # Read near 200 ms (value = +20000)
                track.seek_ms(200.0, crossfade=False)
                before = track.read_resampled(500, rate=1.0)
                self.assertEqual(int(before[-1, 0]), 20000)

                # Hard seek to 1500 ms (value = -20000) WITH crossfade
                track.seek_ms(1500.0, crossfade=True)
                after = track.read_resampled(2000, rate=1.0)
                # First sample after seek starts near +20000 (no instantaneous 40,000 jump!)
                self.assertLess(abs(int(after[0, 0]) - int(before[-1, 0])), 100)
                # Maximum adjacent sample step across the entire crossfade is tiny
                max_step = int(np.max(np.abs(np.diff(after[:, 0].astype(np.int32)))))
                self.assertLess(max_step, 120)
                # After the ~15 ms (661 samples) crossfade finishes, settled at -20000
                fade_len = int(round(CROSSFADE_SECONDS * TARGET_SAMPLE_RATE))
                self.assertEqual(int(after[fade_len + 10, 0]), -20000)
            finally:
                track.close()

    def test_variable_rate_resampling_preserves_continuity(self):
        with tempfile.TemporaryDirectory() as folder:
            wav_path = Path(folder) / "sine.wav"
            _write_test_wav(wav_path, duration_s=2.0, freq_l=200.0, freq_r=300.0)
            track = AudioTrack(wav_path)
            try:
                b1 = track.read_resampled(1323, rate=1.5)
                b2 = track.read_resampled(1323, rate=1.5)
                # Position advanced by 2 * 1323 * 1.5 / 44100 = 90 ms
                self.assertAlmostEqual(track.position_ms, 90.0, delta=0.2)
                # Continuity across block boundary (no click!)
                boundary_step = abs(int(b2[0, 0]) - int(b1[-1, 0]))
                self.assertLess(boundary_step, 2000)
            finally:
                track.close()

    def test_headphone_monitor_mp3_chain_enforces_safety_trims_civet_and_analyser(self):
        with tempfile.TemporaryDirectory() as folder:
            mp3_path = Path(folder) / "signal.mp3"
            _write_test_mp3(mp3_path, sample_rate=44100, duration_s=2.0, channels=2, freq=500.0)
            track = AudioTrack(mp3_path)
            writes: list[bytes] = []
            fake_sd = _FakeSoundDevice(writes)
            monitor = HeadphoneMonitor()
            try:
                with patch("player.audio_monitor._sounddevice", return_value=fake_sd):
                    monitor.set_audio_track(track)
                    # Try requesting gain above 100% -> must clamp to MONITOR_MAX_GAIN (1.00)
                    monitor.set_gain(1.25)
                    self.assertAlmostEqual(monitor.status()["gain_percent"], MONITOR_MAX_GAIN * 100.0)
                    # Asymmetric L/R trim: left 100%, right 0%
                    monitor.set_balance((1.0, 0.0))
                    monitor.arm(0, "Test Headphones", {}, {}, gain=0.50, start_paused=False, audio_track=track, safety_ramp_seconds=0.0)
                    self.assertAlmostEqual(monitor.status()["gain_percent"], 50.0)

                    # Let several 30 ms blocks render
                    deadline = time.monotonic() + 2.0
                    while len(writes) < 5 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertGreaterEqual(len(writes), 5)
                    # Check analyser snapshot populated automatically
                    snap = monitor.analyser_snapshot()
                    self.assertIsNotNone(snap)
                    pcm_bytes, sr = snap
                    self.assertEqual(sr, TARGET_SAMPLE_RATE)
                    arr = np.frombuffer(pcm_bytes, dtype="<i2").reshape(-1, 2)
                    # Left channel active, right channel muted by balance/trim!
                    self.assertGreater(np.max(np.abs(arr[:, 0])), 1000)
                    self.assertLess(np.max(np.abs(arr[-1323:, 1])), 10)
                    # Peak amplitude strictly <= 50% full scale (plus tiny rounding margin)
                    self.assertLessEqual(int(np.max(np.abs(arr))), 17000)

                    # Test pause stops cursor advancement
                    monitor.pause()
                    time.sleep(0.05)
                    paused_pos = monitor.audio_position_ms()
                    time.sleep(0.08)
                    self.assertEqual(monitor.audio_position_ms(), paused_pos)

                    # Test external clock hard-seek (> 250 ms jump)
                    monitor.sync_audio_clock(1200.0, rate=1.0, external_clock=True)
                    monitor.resume()
                    deadline = time.monotonic() + 2.0
                    while monitor.status()["audio_hard_seeks"] < 1 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertGreaterEqual(monitor.status()["audio_hard_seeks"], 1)
                    self.assertGreaterEqual(monitor.audio_position_ms(), 1150)

                    # Test Civet safety fault disarms MP3 monitor cleanly
                    monitor.pressure_control.enabled = True
                    monitor.pressure_control.fault = "Civet disconnected or readings stale. Output is held at zero."
                    deadline = time.monotonic() + 2.0
                    while monitor.armed and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertFalse(monitor.armed)
                    self.assertIn("Civet", monitor.last_error)
            finally:
                monitor.disarm()
                track.close()

    def test_apply_gain_ramp_pcm16_bounds(self):
        samples = np.full((100, 2), 20000, dtype=np.int16)
        out = np.frombuffer(apply_gain_ramp_pcm16(samples, 0.0, 0.5, ramp_frames=50), dtype="<i2").reshape(-1, 2)
        self.assertEqual(int(out[0, 0]), 0)
        self.assertEqual(int(out[49, 0]), 10000)
        self.assertEqual(int(out[99, 0]), 10000)

    def test_safety_ramp_builds_from_zero_and_holds_when_paused_and_hotswaps_track(self):
        with tempfile.TemporaryDirectory() as folder:
            mp3_a = Path(folder) / "track_a.mp3"
            mp3_b = Path(folder) / "track_b.mp3"
            _write_test_mp3(mp3_a, sample_rate=44100, duration_s=2.0, channels=2, freq=400.0)
            _write_test_mp3(mp3_b, sample_rate=44100, duration_s=2.0, channels=2, freq=800.0)
            track_a = AudioTrack(mp3_a)
            track_b = AudioTrack(mp3_b)
            writes: list[bytes] = []
            fake_sd = _FakeSoundDevice(writes)
            monitor = HeadphoneMonitor()
            try:
                with patch("player.audio_monitor._sounddevice", return_value=fake_sd):
                    monitor.set_audio_track(track_a)
                    monitor.set_balance((0.8, 0.6))
                    # Use short 0.15s ramp in test so we verify 0% -> 100% deterministically
                    monitor.trigger_safety_ramp(0.15)
                    self.assertAlmostEqual(monitor.status()["safety_ramp_factor"], 0.0)

                    # Start paused: ramp must NOT advance while paused
                    monitor.arm(0, "Test Headphones", {}, {}, gain=0.40, start_paused=True, audio_track=track_a)
                    time.sleep(0.05)
                    self.assertAlmostEqual(monitor.status()["safety_ramp_factor"], 0.0)

                    # Resume: ramp builds gradually from 0.0 toward 1.0
                    monitor.resume()
                    deadline = time.monotonic() + 2.0
                    while monitor.status()["safety_ramp_factor"] < 1.0 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertAlmostEqual(monitor.status()["safety_ramp_factor"], 1.0)
                    self.assertTrue(monitor.armed)

                    # Hot-swap to track_b while staying armed + trigger fresh 10s safety ramp
                    monitor.trigger_safety_ramp(10.0)
                    monitor.set_audio_track(track_b, close_previous=True)
                    before_writes = len(writes)
                    deadline = time.monotonic() + 2.0
                    while len(writes) < before_writes + 2 and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(monitor.armed)
                    # Early block of 10s ramp must be very quiet (< 5% of peak)
                    first_new = np.frombuffer(writes[before_writes], dtype="<i2").reshape(-1, 2)
                    self.assertLess(int(np.max(np.abs(first_new))), 1500)
                    self.assertLess(monitor.status()["safety_ramp_factor"], 0.2)
            finally:
                monitor.disarm()
                track_a.close()
                track_b.close()


if __name__ == "__main__":
    unittest.main()
