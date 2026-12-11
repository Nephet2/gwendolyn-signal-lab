from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import tempfile
import time
import types
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import wave

import av
import numpy as np

from player.director_bridge import DirectorBridge
from player.funscript_balance import BalanceCurve
from player.mini_analyser import MiniAnalyser
from player import signal_lab as sl
from player.signal_lab import SignalLab
from player.video_clock import Tick, clamp_sync_offset_ms, project_position_ms


def _http_json(url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=2.0) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _write_short_mp3(path: Path, duration_s: float = 1.0, sample_rate: int = 44100) -> None:
    n = int(round(sample_rate * duration_s))
    t = np.arange(n, dtype=np.float32) / sample_rate
    sig = (np.sin(2.0 * math.pi * 440.0 * t) * 0.4).astype(np.float32)
    with av.open(str(path), mode="w", format="mp3") as container:
        stream = container.add_stream("libmp3lame", rate=sample_rate)
        stream.layout = "stereo"
        chunk = 1152
        for start in range(0, n, chunk):
            part = sig[start:start + chunk]
            if len(part) < chunk:
                part = np.pad(part, (0, chunk - len(part)))
            frame = av.AudioFrame.from_ndarray(np.vstack((part, part)), format="fltp", layout="stereo")
            frame.sample_rate = sample_rate
            for pkt in stream.encode(frame):
                container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)


class DirectorBridgeMp3Tests(unittest.TestCase):
    def test_director_bridge_reports_mp3_and_refuses_synth_commands(self):
        bridge = DirectorBridge("127.0.0.1", 0)
        bridge.start()
        try:
            host, port = bridge.address
            base = f"http://{host}:{port}"

            # Normal synth mode accepts semantic command
            cmd = {
                "both": {"intensity": 40, "texture": 50, "vibration_rate": 30, "vibration_depth": 40},
                "transition_seconds": 10,
            }
            code, body = _http_json(base + "/v1/director/command", cmd)
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])

            # Switch live telemetry into external MP3 mode
            bridge.state.update_live({
                "source": "mp3_file",
                "monitor_state": "External MP3 file · playing (demo.mp3)",
                "external_audio": {
                    "active": True,
                    "file": "demo.mp3",
                    "duration_ms": 60000,
                    "synth_controlled": False,
                },
                "playing": True,
            })

            code, state = _http_json(base + "/v1/state")
            self.assertEqual(code, 200)
            self.assertEqual(state["live"]["source"], "mp3_file")
            self.assertIn("External MP3 file", state["live"]["monitor_state"])
            self.assertTrue(state["live"]["external_audio"]["active"])
            self.assertFalse(state["live"]["external_audio"]["synth_controlled"])

            # Synth texture, level, heart-tempo, modulation, and reference rotation refuse cleanly
            for endpoint, payload in (
                ("/v1/director/command", cmd),
                ("/v1/director/level", {"both": 5}),
                ("/v1/director/heart-tempo", {"mode": "escalation", "target": "right"}),
                ("/v1/modulation/start", {}),
                ("/v1/director/reference/reserve", {}),
                ("/v1/director/reference/commit", {"token": "abc"}),
            ):
                code, err = _http_json(base + endpoint, payload)
                self.assertEqual(code, 400, f"Expected 400 on {endpoint}, got {code}: {err}")
                self.assertFalse(err["ok"])
                self.assertIn("external audio file", err["message"].lower())

            # Emergency neutral MUST still succeed in MP3 mode!
            code, res = _http_json(base + "/v1/director/neutral", {"reason": "safety stop"})
            self.assertEqual(code, 200)
            self.assertTrue(res["ok"])
        finally:
            bridge.close()


class SignalLabUiTests(unittest.TestCase):
    def test_signal_lab_ui_structure_window_title_video_defaults_and_mp3_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp_settings = Path(folder) / "output_settings.json"
            with patch.object(sl, "OUTPUT_SETTINGS", tmp_settings):
                app = SignalLab()
                try:
                    app.withdraw()
                    app.update_idletasks()

                    # 1. Window title compatibility with Session Desk window_layout.py
                    self.assertTrue(app.title().casefold().startswith("gwendolyn signal lab"))
                    layout_file = Path(r"C:\AI\GwendolynHermesLab\Session-Desk\window_layout.py")
                    if layout_file.is_file():
                        spec = importlib.util.spec_from_file_location("desk_window_layout", layout_file)
                        wl = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(wl)
                        self.assertEqual(wl.role(app.title()), "signal_lab")

                    # 2. Exact 5 clean tabs in expected order
                    tab_titles = [app.notebook.tab(tab_id, "text") for tab_id in app.notebook.tabs()]
                    self.assertEqual(
                        tab_titles,
                        [
                            "Session & Output",
                            "Balance & Motion",
                            "Analyser",
                            "Manual & Presets",
                            "Director, Sensors & Logs",
                        ],
                    )
                    self.assertIsInstance(app.analyser_tab, MiniAnalyser)

                    # 3. Video clock player defaults & VLC password field state
                    app.video_source.set("VLC")
                    app._video_defaults()
                    self.assertEqual(app.video_port.get(), "8080")
                    self.assertEqual(str(app.video_password_entry.cget("state")), "normal")

                    app.video_source.set("HereSphere")
                    app._video_defaults()
                    self.assertEqual(app.video_port.get(), "23554")
                    self.assertEqual(str(app.video_password_entry.cget("state")), "disabled")

                    app.video_source.set("MPC-HC")
                    app._video_defaults()
                    self.assertEqual(app.video_port.get(), "13579")

                    # Sync offset spinbox clamping
                    app.video_sync_offset_ms.set(2500)
                    app._sync_offset_changed()
                    self.assertEqual(app.video_sync_offset_ms.get(), 1000)
                    app._reset_sync_offset()
                    self.assertEqual(app.video_sync_offset_ms.get(), 0)

                    # 4. Auto-load matching .mp3 via _follow_tick + seamless video switch keeps Follow checked & monitor armed
                    video_path = Path(folder) / "SessionClip.mp4"
                    mp3_path = Path(folder) / "SessionClip.mp3"
                    funscript_path = Path(folder) / "SessionClip.funscript"
                    video2_path = Path(folder) / "NextClip.mp4"
                    mp3_2_path = Path(folder) / "NextClip.mp3"
                    funscript2_path = Path(folder) / "NextClip.funscript"
                    video_path.write_bytes(b"")
                    video2_path.write_bytes(b"")
                    _write_short_mp3(mp3_path, duration_s=1.2)
                    _write_short_mp3(mp3_2_path, duration_s=1.5)
                    funscript_path.write_text(
                        json.dumps({"actions": [{"at": 0, "pos": 10}, {"at": 1000, "pos": 90}]}),
                        encoding="utf-8",
                    )
                    funscript2_path.write_text(
                        json.dumps({"actions": [{"at": 0, "pos": 80}, {"at": 1000, "pos": 20}]}),
                        encoding="utf-8",
                    )

                    app.texture_mode.set("MP3 File")
                    app._change_texture_mode()
                    app.auto_load_mp3.set(True)
                    app.follow_video_enabled.set(True)

                    now = time.monotonic()
                    fake_clock = types.SimpleNamespace(
                        player="VLC",
                        sync_offset_ms=50,
                        latest=Tick(position_ms=400, playing=True, resource=str(video_path), received=now, rate=1.0),
                        stop=types.SimpleNamespace(set=lambda: None),
                        effective_position_ms=lambda tick, ts: project_position_ms(tick, ts, 50),
                        set_sync_offset_ms=lambda v: clamp_sync_offset_ms(v),
                    )
                    app.video_clock = fake_clock
                    app._follow_tick(now)

                    self.assertIsNotNone(app.mp3_track)
                    self.assertEqual(app.mp3_track.path.name, "SessionClip.mp3")
                    self.assertIsNotNone(app.balance_curve)
                    self.assertEqual(app.position_ms, 450)
                    self.assertIn("External MP3 file", app.monitor_state())

                    # Simulate monitor armed and ramp settled, then switch video to NextClip.mp4
                    app.headphone_monitor.armed = True
                    app.headphone_monitor.reset_safety_ramp()
                    fake_clock.latest = Tick(position_ms=100, playing=True, resource=str(video2_path), received=now, rate=1.0)
                    app._follow_tick(now)

                    self.assertTrue(app.follow_video_enabled.get())
                    self.assertTrue(app.headphone_monitor.armed)
                    self.assertEqual(app.mp3_track.path.name, "NextClip.mp3")
                    self.assertEqual(app.balance_name, "NextClip.funscript")
                    self.assertEqual(app.position_ms, 150)
                    self.assertAlmostEqual(app.headphone_monitor.status()["safety_ramp_factor"], 0.0)
                    self.assertAlmostEqual(app.headphone_monitor.status()["safety_ramp_remaining_s"], 10.0)
                    app.headphone_monitor.armed = False

                    # Verify Reference JSON switch also keeps monitor armed and triggers 10s safety ramp
                    json_path = Path(folder) / "ref_session.json"
                    json_path.write_text(
                        json.dumps({
                            "meta": {"driverName": "Test", "driverComments": "Ref"},
                            "left": [{"stamp": 2000, "message": {"active": True, "freq": 700, "volume": 50}}],
                            "right": [{"stamp": 2000, "message": {"active": True, "freq": 700, "volume": 50}}],
                        }),
                        encoding="utf-8",
                    )
                    app.texture_mode.set("Reference JSON")
                    app._change_texture_mode()
                    app.headphone_monitor.armed = True
                    app.headphone_monitor.reset_safety_ramp()
                    app._load_path(json_path)
                    self.assertTrue(app.headphone_monitor.armed)
                    self.assertAlmostEqual(app.headphone_monitor.status()["safety_ramp_factor"], 0.0)
                    self.assertAlmostEqual(app.headphone_monitor.status()["safety_ramp_remaining_s"], 10.0)
                    app.headphone_monitor.armed = False
                    app.texture_mode.set("MP3 File")
                    app._change_texture_mode()
                    app._load_mp3_path(mp3_2_path, switch_mode=False)

                    # MotionComparison window opens and draws cleanly
                    app._show_motion_comparison()
                    self.assertIsNotNone(app.motion_comparison_window)
                    app.motion_comparison_window.withdraw()
                    app.motion_comparison_window.redraw()
                    app.motion_comparison_window.destroy()

                    # MiniAnalyser renders all 3 views on stereo PCM without error
                    t = np.arange(4410, dtype=np.float32) / 44100.0
                    pcm = (np.column_stack((np.sin(2 * math.pi * 440 * t), np.cos(2 * math.pi * 660 * t))) * 12000).astype("<i2").tobytes()
                    app.analyser_tab.frozen.set(True)
                    app.analyser_tab.snapshot = (pcm, 44100)
                    for mode in ("Waveform", "Spectrum", "Lissajous"):
                        app.analyser_tab.mode.set(mode)
                        app.analyser_tab.refresh()

                    # Emergency neutral disarms cleanly in MP3 mode
                    app._emergency_neutral()
                    self.assertFalse(app.playing)
                    self.assertFalse(app.headphone_monitor.armed)

                    app._clear_mp3()
                    self.assertIsNone(app.mp3_track)
                finally:
                    app._close()

    def test_director_bridge_stays_alive_when_switching_from_gwendolyn_to_mp3(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp_settings = Path(folder) / "output_settings.json"
            with patch.object(sl, "OUTPUT_SETTINGS", tmp_settings), patch.object(sl, "BRIDGE_PORT", 0):
                app = SignalLab()
                try:
                    app.withdraw()
                    app.update_idletasks()
                    app.texture_mode.set("Gwendolyn")
                    app._change_texture_mode()
                    self.assertIsNotNone(app.bridge)
                    host, port = app.bridge.address
                    base = f"http://{host}:{port}"

                    # Switch to MP3 File: bridge remains alive and reports external MP3 mode
                    mp3_path = Path(folder) / "track.mp3"
                    _write_short_mp3(mp3_path, duration_s=1.0)
                    self.assertTrue(app._load_mp3_path(mp3_path, switch_mode=True))
                    self.assertIsNotNone(app.bridge)

                    code, state = _http_json(base + "/v1/state")
                    self.assertEqual(code, 200)
                    self.assertEqual(state["live"]["source"], "mp3_file")
                    self.assertIn("track.mp3", state["live"]["monitor_state"])
                    self.assertTrue(state["live"]["external_audio"]["active"])

                    # Synth command rejected cleanly
                    cmd = {
                        "both": {"intensity": 40, "texture": 50, "vibration_rate": 30, "vibration_depth": 40},
                        "transition_seconds": 10,
                    }
                    code, err = _http_json(base + "/v1/director/command", cmd)
                    self.assertEqual(code, 400)
                    self.assertFalse(err["ok"])
                finally:
                    app._close()

    def test_gwendolyn_mode_armed_paused_auto_starts_with_10s_safety_ramp(self):
        with tempfile.TemporaryDirectory() as folder:
            tmp_settings = Path(folder) / "output_settings.json"
            with patch.object(sl, "OUTPUT_SETTINGS", tmp_settings), patch.object(sl, "BRIDGE_PORT", 0):
                app = SignalLab()
                try:
                    app.withdraw()
                    app.update_idletasks()
                    app.texture_mode.set("Gwendolyn")
                    app._change_texture_mode()
                    self.assertIsNotNone(app.bridge)
                    host, port = app.bridge.address
                    base = f"http://{host}:{port}"

                    # Arm monitor while paused (user does not need to click Play into silence)
                    app.headphone_monitor.armed = True
                    app.headphone_monitor._paused = True
                    app.headphone_monitor._gain = 0.2
                    app.playing = False
                    app.headphone_monitor.reset_safety_ramp()
                    app._publish_live_state()

                    code, st0 = _http_json(base + "/v1/state")
                    self.assertEqual(code, 200)
                    self.assertEqual(st0["live"]["texture_mode"], "Gwendolyn")
                    self.assertTrue(st0["live"]["ready_for_gwendolyn_start"])
                    self.assertAlmostEqual(st0["live"]["safety_ramp_seconds"], 10.0)
                    self.assertFalse(st0["live"]["headphone_monitor"]["audible"])
                    self.assertIsNone(st0["live"]["left_signal"])
                    self.assertIsNone(st0["live"]["right_signal"])

                    # First Director texture arrives -> auto-starts playback with 10s safety ramp
                    cmd = {
                        "both": {"intensity": 30, "texture": 40, "vibration_rate": 25, "vibration_depth": 50},
                        "transition_seconds": 5,
                    }
                    code, res = _http_json(base + "/v1/director/command", cmd)
                    self.assertEqual(code, 200)
                    self.assertTrue(res["ok"])

                    deadline = time.monotonic() + 1.0
                    st1 = {}
                    while time.monotonic() < deadline:
                        app.update()
                        _, st1 = _http_json(base + "/v1/state")
                        if st1["live"].get("director_texture_request_id") == res["command"]["request_id"]:
                            break
                        time.sleep(0.02)

                    self.assertTrue(app.playing)
                    self.assertFalse(app.headphone_monitor._paused)
                    self.assertEqual(st1["live"]["director_texture_request_id"], res["command"]["request_id"])
                    self.assertTrue(st1["live"]["playing"])
                    self.assertTrue(st1["live"]["headphone_monitor"]["audible"])
                    self.assertAlmostEqual(st1["live"]["headphone_monitor"]["safety_ramp_factor"], 0.0)
                    self.assertAlmostEqual(st1["live"]["headphone_monitor"]["safety_ramp_remaining_s"], 10.0)
                    app.headphone_monitor.armed = False
                finally:
                    app._close()


if __name__ == "__main__":
    unittest.main()
