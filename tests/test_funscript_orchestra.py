from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
import wave

import numpy as np

from player.audio_monitor import HeadphoneMonitor
from player.funscript_balance import BalanceCurve
from player.funscript_orchestra import (
    FunscriptOrchestra,
    ORCHESTRA_STYLES,
    estimate_window_dynamics,
)
from player.presets import SignalPreset
from player.synth import render_states_continuous
from player.texture_modes import MODES


def _make_curve(actions: list[dict]) -> BalanceCurve:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "demo.funscript"
        p.write_text(json.dumps({"actions": actions}), encoding="utf-8")
        return BalanceCurve.load(p)


class FunscriptOrchestraTests(unittest.TestCase):
    def test_mode_registered_and_all_five_styles_respect_preset_and_harmony(self):
        self.assertIn("Funscript Orchestra", MODES)
        preset = SignalPreset()  # Balanced defaults (500-1600 Hz, AM 0.1-12 Hz, etc.)
        # 2 Hz rhythmic strokes (250 ms half-stroke, 500 ms full cycle)
        actions = [{"at": i * 250, "pos": 90 if i % 2 else 10} for i in range(20)]
        curve = _make_curve(actions)

        for style in ORCHESTRA_STYLES:
            orch = FunscriptOrchestra(style.key)
            frame = orch.evaluate(curve, 2125, preset)
            L, R = frame.left, frame.right

            # Strict preset safety bounds on both channels
            for lane in (L, R):
                self.assertGreaterEqual(lane["freq"], preset.frequency_min_hz)
                self.assertLessEqual(lane["freq"], preset.frequency_max_hz)
                self.assertGreaterEqual(lane["amFreq"], preset.am_rate_min_hz)
                self.assertLessEqual(lane["amFreq"], preset.am_rate_max_hz)
                self.assertGreaterEqual(lane["volume"], preset.volume_min)
                self.assertLessEqual(lane["volume"], preset.volume_max)
                # Carrier + FM never escapes preset frequency band
                self.assertGreaterEqual(lane["freq"] - lane["fmDepth"], preset.frequency_min_hz - 0.01)
                self.assertLessEqual(lane["freq"] + lane["fmDepth"], preset.frequency_max_hz + 0.01)

            # Orchestral harmonic relationships
            carrier_ratio = R["freq"] / L["freq"]
            self.assertAlmostEqual(carrier_ratio, style.carrier_ratio, delta=0.02, msg=style.key)
            tempo_ratio = R["amFreq"] / L["amFreq"]
            self.assertTrue(
                abs(tempo_ratio - style.tempo_ratio) < 0.02 or abs(tempo_ratio - (1.0 / style.tempo_ratio)) < 0.02,
                f"{style.key}: unexpected tempo_ratio {tempo_ratio}",
            )
            # Unified secondary AM & FM shimmer rates
            self.assertEqual(L["secondaryAmFreq"], R["secondaryAmFreq"])
            self.assertEqual(L["fmFreq"], R["fmFreq"])

    def test_window_dynamics_distinguishes_stillness_from_fast_strokes(self):
        # First 3s flat hold at 50, then 2 Hz vigorous strokes from 4s..8s
        actions = [
            {"at": 0, "pos": 50},
            {"at": 3000, "pos": 50},
        ] + [{"at": 4000 + i * 250, "pos": 95 if i % 2 else 5} for i in range(16)]
        curve = _make_curve(actions)
        preset = SignalPreset()

        hz_still, en_still = estimate_window_dynamics(curve, 1500)
        hz_fast, en_fast = estimate_window_dynamics(curve, 6000)
        self.assertLess(en_still, 0.05)
        self.assertGreater(en_fast, 0.5)
        self.assertGreater(hz_fast, 1.5)

        orch = FunscriptOrchestra("shimmer_swell")
        f_still = orch.evaluate(curve, 1500, preset)
        orch.reset()
        f_fast = orch.evaluate(curve, 6250, preset)
        self.assertGreater(f_fast.left["amDepth"], f_still.left["amDepth"] + 15.0)
        self.assertGreater(f_fast.left["fmDepth"], f_still.left["fmDepth"])

    def test_subharmonic_folding_preserves_harmony_at_high_am_ceiling(self):
        preset = SignalPreset(am_rate_max_hz=3.0)
        # Fast 2.5 Hz strokes -> 2:1 would be 5.0 Hz (> 3.0 max), so Channel B folds to 1:2 (1.25 Hz)
        actions = [{"at": i * 200, "pos": 95 if i % 2 else 5} for i in range(20)]
        curve = _make_curve(actions)
        orch = FunscriptOrchestra("octave_counterpoint")
        frame = orch.evaluate(curve, 2000, preset)
        self.assertLessEqual(frame.right["amFreq"], preset.am_rate_max_hz)
        ratio = frame.right["amFreq"] / frame.left["amFreq"]
        self.assertTrue(abs(ratio - 0.5) < 0.05 or abs(ratio - 2.0) < 0.05, f"Unexpected ratio {ratio}")

    def test_continuous_phase_audio_render_and_monitor_live_states(self):
        actions = [{"at": i * 250, "pos": 90 if i % 2 else 10} for i in range(12)]
        curve = _make_curve(actions)
        preset = SignalPreset()
        orch = FunscriptOrchestra("hemiola_weave")
        phase_state: dict[str, dict[str, float]] = {}
        mon = HeadphoneMonitor()

        chunks = []
        for step in range(10):
            frame = orch.evaluate(curve, 500 + step * 50, preset)
            mon.set_live_states(frame.left, frame.right)
            wav_bytes = render_states_continuous(
                frame.left, frame.right,
                phase_state=phase_state,
                duration_s=0.05,
                sample_rate=44100,
                preview_gain=0.10,
                start_preview_gain=0.10,
            )
            with wave.open(BytesIO(wav_bytes), "rb") as w:
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).reshape(-1, 2)
                chunks.append(pcm)
        all_pcm = np.vstack(chunks)
        # Non-silent stereo output on both channels
        self.assertGreater(int(np.max(np.abs(all_pcm[:, 0]))), 500)
        self.assertGreater(int(np.max(np.abs(all_pcm[:, 1]))), 500)

    def test_signal_lab_ui_funscript_orchestra_integration(self):
        import tkinter as tk
        from player.signal_lab import SignalLab

        try:
            app = SignalLab()
            app.withdraw()
        except tk.TclError:
            self.skipTest("No Tk display available")
        try:
            actions = [{"at": i * 250, "pos": 90 if i % 2 else 10} for i in range(16)]
            app.balance_curve = _make_curve(actions)
            app.balance_name = "demo.funscript"
            app.texture_mode.set("Funscript Orchestra")
            app._change_texture_mode()
            app.position_ms = 1250
            left, right = app._monitor_states()
            self.assertTrue(left and right)
            self.assertGreater(right["freq"], left["freq"])
            self.assertIn("Funscript Orchestra", app.monitor_state())

            # Switch orchestral style live
            app.orchestra_style.set("Octave Counterpoint (2:1)")
            app._orchestra_style_changed()
            left2, right2 = app._monitor_states()
            ratio = right2["amFreq"] / left2["amFreq"]
            self.assertTrue(abs(ratio - 2.0) < 0.05 or abs(ratio - 0.5) < 0.05, f"Unexpected 2:1/1:2 ratio: {ratio}")

            # Phase 1: Reverse funscript flips position (100 - pos) & seek +/- 10s works
            app.reverse_funscript.set(True)
            app._reverse_funscript_changed()
            p_rev = app._balance_position(0)
            app.reverse_funscript.set(False)
            p_fwd = app._balance_position(0)
            self.assertAlmostEqual(p_rev + p_fwd, 100.0, places=2)

            app.position_ms = 1000
            app._seek_by(2.0)
            self.assertEqual(app.position_ms, 3000)
            app._seek_by(-1.5)
            self.assertEqual(app.position_ms, 1500)

            # Context-sensitive source subpanels & Channel A/B meter bars
            for m in ("Manual", "Reference JSON", "Funscript + JSON", "Funscript Orchestra", "MP3 File", "Gwendolyn"):
                app.texture_mode.set(m)
                app._refresh_source_panel()
            app.texture_mode.set("Funscript Orchestra")
            app._change_texture_mode()
            self.assertIsNotNone(app.left_meter)
            self.assertIsNotNone(app.right_meter)
            self.assertEqual(set(app.preset_range_sliders.keys()), {"freq", "vol", "am_rate", "am_depth", "fm_depth"})
            self.assertGreaterEqual(len(app.orchestra.symphony.channels), 4)
            self.assertIsNotNone(app.symphony_panel)
        finally:
            app.destroy()

    def test_symphony_mixer_and_volume_response_engine(self):
        from player.presets import SignalPreset
        from player.symphony import SymphonyEngine, VolumeResponseSettings

        vol_cfg = VolumeResponseSettings(
            enabled=True,
            ramp_speed_ratio=20.0,
            fall_time_s=2.0,
            rest_level=0.30,
            rest_after_s=1.0,
            return_ramp_s=0.5,
            reversal_window_s=0.5,
            primary_ceiling=0.90,
        )
        eng = SymphonyEngine(volume_settings=vol_cfg, mixer_enabled=True)
        preset = SignalPreset(volume_min=20.0, volume_max=80.0)

        # Vigorous motion drives ramp_level up near 1.0
        for ms in range(0, 1500, 100):
            ramp_hi, vol_hi = eng.update_volume_response(time_ms=ms, raw_energy=0.95, ahead_energy=0.95, preset=preset)
        # Sustained stillness past rest_after_s + reversal_window_s decays toward rest_level
        for ms in range(1500, 6000, 100):
            ramp_lo, vol_lo = eng.update_volume_response(time_ms=ms, raw_energy=0.0, ahead_energy=0.0, preset=preset)
        self.assertGreater(ramp_hi, ramp_lo)
        self.assertGreater(vol_hi, vol_lo)

        # Apply Invert Counterpoint preset and evaluate channels
        eng.apply_mix_preset("Invert Counterpoint")
        ch = eng.evaluate_channels(dt_s=0.1, pos_norm=0.8, speed_norm=0.9, cadence_norm=0.7, ramp_level=0.9)
        self.assertEqual(set(ch.keys()), {"freq", "am_rate", "am_depth", "fm_depth"})
        for val in ch.values():
            self.assertGreaterEqual(val, 0.0)
            self.assertLessEqual(val, 1.0)

        # Orchestra honors mixer_enabled=True
        orch = FunscriptOrchestra("velvet_unison")
        orch.symphony.mixer_enabled = True
        orch.symphony.apply_mix_preset("Kinetic Pulse")
        fr = orch.evaluate_live(pos=75.0, vel=180.0, stroke_hz=2.5, energy=0.85, preset=preset)
        self.assertTrue(fr.left["active"])
        self.assertGreaterEqual(fr.left["volume"], preset.volume_min)
        self.assertLessEqual(fr.left["volume"], preset.volume_max)

        # Stopping/pausing settles Primary response cleanly to rest_level (not stuck at 1.0)
        for step in range(25):
            settled = eng.settle_to_rest(wall_s=10.0 + step * 0.2)
        self.assertLess(abs(settled - vol_cfg.apply_shape(vol_cfg.rest_level)), 0.05)

    def test_volume_response_curve_with_lookahead_swells_before_motion(self):
        from player.funscript_balance import BalanceCurve
        from player.funscript_orchestra import FunscriptOrchestra, VolumeResponseConfig
        from player.presets import SignalPreset

        # Stillness 0..5000ms, fast strokes 5000..8000ms
        actions = [
            {"at": 0, "pos": 50},
            {"at": 4800, "pos": 50},
            {"at": 5000, "pos": 10},
            {"at": 5250, "pos": 90},
            {"at": 5500, "pos": 10},
            {"at": 5750, "pos": 90},
            {"at": 6000, "pos": 10},
        ]
        curve = _make_curve(actions)
        preset = SignalPreset(volume_min=20.0, volume_max=80.0, volume_start=40.0)
        cfg = VolumeResponseConfig(enabled=True, floor_percent=10.0, ceiling_percent=100.0, shape="Smooth", lookahead_s=2.0)

        orch_no_la = FunscriptOrchestra("velvet_unison")
        cfg_no_la = VolumeResponseConfig(enabled=True, floor_percent=10.0, ceiling_percent=100.0, shape="Smooth", lookahead_s=0.0)
        frame_idle = orch_no_la.evaluate(curve, 3800, preset, volume_config=cfg_no_la)

        orch_la = FunscriptOrchestra("velvet_unison")
        # Step through so smoother has samples, reaching t=3800ms (1.2s before fast burst)
        for ms in range(0, 3850, 100):
            frame_ahead = orch_la.evaluate(curve, ms, preset, volume_config=cfg)

        self.assertGreater(frame_ahead.left["volume"], frame_idle.left["volume"])
        self.assertGreaterEqual(frame_ahead.left["volume"], preset.volume_min)
        self.assertLessEqual(frame_ahead.left["volume"], preset.volume_max)

    def test_semantic_presets_ten_styles_and_director_controls(self):
        from player.director_bridge import CommandError, DirectorState
        from player.presets import DEFAULT_SEMANTIC_PRESETS, PresetStore
        from player.audio_monitor import MONITOR_MAX_GAIN

        self.assertGreaterEqual(len(ORCHESTRA_STYLES), 10)
        self.assertAlmostEqual(MONITOR_MAX_GAIN, 1.0)
        names = [p.name for p in DEFAULT_SEMANTIC_PRESETS]
        self.assertEqual(names, ["Smoothest", "Smooth", "Normal", "Rough", "Roughest"])
        normal = next(p for p in DEFAULT_SEMANTIC_PRESETS if p.name == "Normal")
        self.assertEqual((normal.frequency_min_hz, normal.frequency_max_hz), (500.0, 1000.0))

        with tempfile.TemporaryDirectory() as td:
            store = PresetStore(Path(td) / "presets.json")
            ds = DirectorState(store)
            ds.update_live({"playing": True, "source": "reference_session", "level_band": {"enabled": True, "left_enabled": True, "right_enabled": False}})
            res = ds.select_preset({"name": "Roughest"})
            self.assertEqual(res["name"], "Roughest")
            self.assertEqual(store.active().name, "Roughest")
            lvl = ds.level({"left": 5.0})
            self.assertEqual(lvl["left"], 5.0)
            self.assertIsNone(lvl["right"])
            with self.assertRaises(CommandError):
                ds.level({"right": 5.0})

        # Verify FM shimmer and AM depth stay inside preset min..max bounds even at 0 energy
        orch = FunscriptOrchestra("velvet_unison")
        p_test = SignalPreset(fm_depth_min_percent=20.0, fm_depth_max_percent=60.0, am_depth_min_percent=18.0, am_depth_max_percent=70.0)
        fr_idle = orch.evaluate_live(pos=50.0, vel=0.0, stroke_hz=0.0, energy=0.0, preset=p_test)
        fm_pct_actual = 100.0 * fr_idle.left["fmDepth"] / fr_idle.left["freq"]
        self.assertGreaterEqual(fm_pct_actual, 19.9)
        self.assertLessEqual(fm_pct_actual, 60.1)
        self.assertGreaterEqual(fr_idle.left["amDepth"], 18.0)


if __name__ == "__main__":
    unittest.main()
