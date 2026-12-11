"""Real-time L0 Funscript -> Dual-Channel Orchestral Audio Synth engine.

Turns any single-axis L0 `.funscript` (synced with MPC-HC / VLC / HereSphere or
played standalone) into two harmonically linked stereo channels (Channel A & B)
treated as instruments in an orchestra:

- L0 Position (0-100) glides Channel A's carrier smoothly across the active
  preset's frequency range while Channel B shadows it in warm harmonic resonance
  (1.10x - 1.18x interval — resonant warmth, never discordant clashing).
- L0 Live Stroke Cadence & Velocity drive Channel A's pulse tempo (`amFreq`) and
  depth (`amDepth`), while Channel B accompanies on a clean musical polyrhythm
  ratio (`1:1`, `2:1`, `3:2`, `4:3`) that locks back onto shared downbeats.
- L0 Energy blooms unified dual-lane FM shimmer (`fmFreq` 100% matched across
  both channels) during intense passages and settles to clean velvet during
  slow holds or stillness.
- All outputs strictly obey the active operator-owned `SignalPreset` limits.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import math
from typing import Any

from .funscript_balance import BalanceCurve
from .presets import SignalPreset
from .symphony import SymphonyEngine


@dataclass(frozen=True)
class OrchestraStyle:
    key: str
    label: str
    carrier_ratio: float      # Channel B / Channel A carrier harmony (Sir Thorn median ~1.13)
    tempo_ratio: float        # Channel B / Channel A AM polyrhythm (1:1, 2:1, 3:2, 4:3)
    idle_am_hz: float         # Gentle resting pulse Hz when script is still
    min_am_depth: float       # Base pulse depth % at stillness
    max_am_depth: float       # Peak pulse depth % at high velocity
    depth_bias_b: float       # Lead/accompaniment depth delta on Channel B (-15..+15)
    secondary_depth_scale: float  # Fraction of energy mapped to secondary AM breathing
    fm_scale: float           # Fraction of preset max FM depth used at peak energy
    carrier_span_frac: float  # How much of the preset frequency span L0 position sweeps


ORCHESTRA_STYLES: tuple[OrchestraStyle, ...] = (
    OrchestraStyle(
        key="velvet_unison",
        label="Velvet Unison (1:1)",
        carrier_ratio=1.12,
        tempo_ratio=1.0,
        idle_am_hz=0.45,
        min_am_depth=16.0,
        max_am_depth=72.0,
        depth_bias_b=-6.0,
        secondary_depth_scale=0.35,
        fm_scale=0.45,
        carrier_span_frac=0.76,
    ),
    OrchestraStyle(
        key="octave_counterpoint",
        label="Octave Counterpoint (2:1)",
        carrier_ratio=1.16,
        tempo_ratio=2.0,
        idle_am_hz=0.50,
        min_am_depth=18.0,
        max_am_depth=76.0,
        depth_bias_b=-8.0,
        secondary_depth_scale=0.40,
        fm_scale=0.50,
        carrier_span_frac=0.72,
    ),
    OrchestraStyle(
        key="hemiola_weave",
        label="Hemiola Weave (3:2)",
        carrier_ratio=1.14,
        tempo_ratio=1.5,
        idle_am_hz=0.55,
        min_am_depth=18.0,
        max_am_depth=74.0,
        depth_bias_b=-5.0,
        secondary_depth_scale=0.45,
        fm_scale=0.55,
        carrier_span_frac=0.74,
    ),
    OrchestraStyle(
        key="shimmer_swell",
        label="Shimmer Swell (FM)",
        carrier_ratio=1.10,
        tempo_ratio=1.0,
        idle_am_hz=0.40,
        min_am_depth=14.0,
        max_am_depth=58.0,
        depth_bias_b=-4.0,
        secondary_depth_scale=0.50,
        fm_scale=0.85,
        carrier_span_frac=0.78,
    ),
    OrchestraStyle(
        key="call_and_response",
        label="Call & Response (4:3)",
        carrier_ratio=1.15,
        tempo_ratio=4.0 / 3.0,
        idle_am_hz=0.50,
        min_am_depth=18.0,
        max_am_depth=70.0,
        depth_bias_b=-10.0,
        secondary_depth_scale=0.35,
        fm_scale=0.45,
        carrier_span_frac=0.74,
    ),
    OrchestraStyle(
        key="tidal_surge",
        label="Tidal Surge (Slow Swell)",
        carrier_ratio=1.08,
        tempo_ratio=0.75,
        idle_am_hz=0.32,
        min_am_depth=10.0,
        max_am_depth=54.0,
        depth_bias_b=-4.0,
        secondary_depth_scale=0.70,
        fm_scale=0.35,
        carrier_span_frac=0.84,
    ),
    OrchestraStyle(
        key="syncopated_spark",
        label="Syncopated Spark (5:4)",
        carrier_ratio=1.17,
        tempo_ratio=1.25,
        idle_am_hz=0.65,
        min_am_depth=22.0,
        max_am_depth=84.0,
        depth_bias_b=-6.0,
        secondary_depth_scale=0.30,
        fm_scale=0.60,
        carrier_span_frac=0.70,
    ),
    OrchestraStyle(
        key="deep_undertow",
        label="Deep Undertow (Sub)",
        carrier_ratio=1.06,
        tempo_ratio=0.5,
        idle_am_hz=0.30,
        min_am_depth=14.0,
        max_am_depth=64.0,
        depth_bias_b=4.0,
        secondary_depth_scale=0.55,
        fm_scale=0.25,
        carrier_span_frac=0.55,
    ),
    OrchestraStyle(
        key="flutter_cascade",
        label="Flutter Cascade (FM)",
        carrier_ratio=1.13,
        tempo_ratio=1.5,
        idle_am_hz=0.55,
        min_am_depth=16.0,
        max_am_depth=68.0,
        depth_bias_b=-7.0,
        secondary_depth_scale=0.45,
        fm_scale=0.95,
        carrier_span_frac=0.80,
    ),
    OrchestraStyle(
        key="crescendo_lock",
        label="Crescendo Lock (1:1+)",
        carrier_ratio=1.11,
        tempo_ratio=1.0,
        idle_am_hz=0.42,
        min_am_depth=12.0,
        max_am_depth=88.0,
        depth_bias_b=-2.0,
        secondary_depth_scale=0.45,
        fm_scale=0.75,
        carrier_span_frac=0.88,
    ),
)

STYLE_BY_KEY: dict[str, OrchestraStyle] = {s.key: s for s in ORCHESTRA_STYLES}
STYLE_BY_LABEL: dict[str, OrchestraStyle] = {s.label: s for s in ORCHESTRA_STYLES}
DEFAULT_STYLE_KEY = "velvet_unison"


def resolve_style(key_or_label: str | None) -> OrchestraStyle:
    raw = str(key_or_label or "").strip()
    if raw in STYLE_BY_KEY:
        return STYLE_BY_KEY[raw]
    if raw in STYLE_BY_LABEL:
        return STYLE_BY_LABEL[raw]
    low = raw.lower()
    for s in ORCHESTRA_STYLES:
        if low in (s.key.lower(), s.label.lower()):
            return s
    return STYLE_BY_KEY[DEFAULT_STYLE_KEY]


VOLUME_CURVE_SHAPES: tuple[str, ...] = ("Linear", "Smooth", "Exponential")


@dataclass(frozen=True)
class VolumeResponseConfig:
    enabled: bool = True
    floor_percent: float = 15.0
    ceiling_percent: float = 100.0
    shape: str = "Smooth"
    lookahead_s: float = 2.0
    attack_s: float = 0.6
    release_s: float = 1.4

    def apply_shape(self, x: float) -> float:
        x = _clamp(float(x), 0.0, 1.0)
        kind = str(self.shape or "Smooth").lower()
        if kind == "linear":
            return x
        if kind == "exponential":
            return x ** 1.8
        return x * x * (3.0 - 2.0 * x)


@dataclass(frozen=True)
class OrchestraFrame:
    left: dict[str, Any]
    right: dict[str, Any]
    position: float
    velocity_pts_s: float
    stroke_hz: float
    energy: float
    style_label: str


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def estimate_window_dynamics(
    curve: BalanceCurve,
    time_ms: float,
    *,
    lookback_ms: float = 1200.0,
    lookahead_ms: float = 400.0,
) -> tuple[float, float]:
    """Return (stroke_hz, window_energy_0_to_1) around `time_ms`.

    Uses actual funscript action segments inside `[time_ms - lookback_ms, time_ms + lookahead_ms]`
    so turnaround frames (where instantaneous velocity momentarily crosses zero) still maintain
    smooth, realistic stroke cadence and musical energy.
    """
    times = curve.times
    positions = curve.positions
    n = len(times)
    if n < 2:
        return 0.0, 0.0

    t0 = max(0.0, float(time_ms) - lookback_ms)
    t1 = float(time_ms) + lookahead_ms
    lo = max(0, bisect_left(times, t0) - 1)
    hi = min(n - 1, bisect_right(times, t1))
    if hi <= lo:
        return 0.0, 0.0

    total_travel = 0.0
    total_ms = 0.0
    reversals = 0
    prev_dir = 0
    for idx in range(lo, hi):
        dt = times[idx + 1] - times[idx]
        if dt <= 0:
            continue
        dp = positions[idx + 1] - positions[idx]
        # Clip segment contribution to [t0, t1]
        seg_a = max(t0, float(times[idx]))
        seg_b = min(t1, float(times[idx + 1]))
        if seg_b <= seg_a:
            continue
        frac = (seg_b - seg_a) / float(dt)
        travel = abs(dp) * frac
        total_travel += travel
        total_ms += (seg_b - seg_a)
        if abs(dp) >= 4.0:
            cur_dir = 1 if dp > 0 else -1
            if prev_dir and cur_dir != prev_dir:
                reversals += 1
            prev_dir = cur_dir

    if total_ms <= 1.0 or total_travel < 1.5:
        return 0.0, 0.0

    window_s = max(0.25, total_ms / 1000.0)
    mean_speed = total_travel / window_s  # points / second
    # 1 full stroke cycle (~140-200 pts up+down) => cycles/s; combine travel speed & reversal cadence
    travel_hz = mean_speed / 160.0
    reversal_hz = (reversals * 0.5) / window_s if reversals > 0 else 0.0
    stroke_hz = max(travel_hz, reversal_hz) if reversal_hz > 0 else travel_hz
    # Smooth energy curve: ~20 pts/s = gentle (0.12), ~160 pts/s = lively (0.65), ~320+ pts/s = peak (1.0)
    energy = _clamp(mean_speed / 280.0, 0.0, 1.0)
    return round(stroke_hz, 3), round(energy, 4)


class FunscriptOrchestra:
    """Stateful smoother converting L0 funscript samples into phase-friendly dual-channel states."""

    def __init__(self, style: str = DEFAULT_STYLE_KEY) -> None:
        self.style: OrchestraStyle = resolve_style(style)
        self._smooth_pos: float | None = None
        self._smooth_energy: float = 0.0
        self._smooth_vol_energy: float = 0.0
        self._smooth_hz: float = self.style.idle_am_hz
        self._last_ms: float | None = None
        self.symphony = SymphonyEngine()

    def set_style(self, style: str) -> OrchestraStyle:
        self.style = resolve_style(style)
        return self.style

    def reset(self) -> None:
        self._smooth_pos = None
        self._smooth_energy = 0.0
        self._smooth_vol_energy = 0.0
        self._smooth_hz = self.style.idle_am_hz
        self._last_ms = None
        self.symphony.reset()

    def evaluate_live(
        self,
        *,
        pos: float,
        vel: float,
        stroke_hz: float,
        energy: float,
        preset: SignalPreset,
        lookahead_energy: float | None = None,
        volume_config: VolumeResponseConfig | None = None,
        volume_left: float | None = None,
        volume_right: float | None = None,
        intensity_scale: float = 1.0,
        now_ms: float | None = None,
    ) -> OrchestraFrame:
        """Compute harmonically coupled (left, right) states from live L0 telemetry (e.g. MFP)."""
        import time as _time
        ts_ms = _time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
        return self._evaluate_core(
            pos=pos,
            vel=vel,
            win_hz=stroke_hz,
            win_energy=energy,
            ahead_energy=energy if lookahead_energy is None else float(lookahead_energy),
            time_ms=ts_ms,
            preset=preset,
            volume_config=volume_config,
            volume_left=volume_left,
            volume_right=volume_right,
            intensity_scale=intensity_scale,
        )

    def evaluate(
        self,
        curve: BalanceCurve,
        time_ms: float,
        preset: SignalPreset,
        *,
        interpolation: str = "Gradient",
        volume_config: VolumeResponseConfig | None = None,
        volume_left: float | None = None,
        volume_right: float | None = None,
        intensity_scale: float = 1.0,
        reverse: bool = False,
    ) -> OrchestraFrame:
        """Compute harmonically coupled (left, right) Signal Lab synth states at `time_ms`."""
        pos, vel = curve.sample(time_ms, interpolation)
        if reverse:
            pos = 100.0 - pos
            vel = -vel
        win_hz, win_energy = estimate_window_dynamics(curve, time_ms)
        ahead_energy = win_energy
        if volume_config is not None and volume_config.enabled and volume_config.lookahead_s > 0.05:
            la_ms = float(volume_config.lookahead_s) * 1000.0
            _, e_mid = estimate_window_dynamics(curve, time_ms + la_ms * 0.5)
            _, e_far = estimate_window_dynamics(curve, time_ms + la_ms)
            ahead_energy = max(win_energy, e_mid, e_far)
        return self._evaluate_core(
            pos=pos,
            vel=vel,
            win_hz=win_hz,
            win_energy=win_energy,
            ahead_energy=ahead_energy,
            time_ms=time_ms,
            preset=preset,
            volume_config=volume_config,
            volume_left=volume_left,
            volume_right=volume_right,
            intensity_scale=intensity_scale,
        )

    def _evaluate_core(
        self,
        *,
        pos: float,
        vel: float,
        win_hz: float,
        win_energy: float,
        ahead_energy: float = 0.0,
        time_ms: float,
        preset: SignalPreset,
        volume_config: VolumeResponseConfig | None = None,
        volume_left: float | None = None,
        volume_right: float | None = None,
        intensity_scale: float = 1.0,
    ) -> OrchestraFrame:
        inst_energy = _clamp(abs(vel) / 300.0, 0.0, 1.0)
        raw_energy = _clamp(0.70 * float(win_energy) + 0.30 * inst_energy, 0.0, 1.0)
        vol_target = _clamp(max(raw_energy, float(ahead_energy)), 0.0, 1.0)

        # Exponential smoothing (resets cleanly on large seeks > 1.5s)
        am_min = float(preset.am_rate_min_hz)
        am_max = float(preset.am_rate_max_hz)
        idle_hz = am_min + (am_max - am_min) * _clamp((self.style.idle_am_hz - 0.2) / 1.5, 0.05, 0.5)
        target_hz = win_hz if win_hz > 0.05 else idle_hz
        is_reset = self._smooth_pos is None or self._last_ms is None or abs(time_ms - self._last_ms) > 1500.0
        dt_s = 0.05 if is_reset else _clamp(abs(time_ms - self._last_ms) / 1000.0, 0.005, 0.25)
        if is_reset:
            self._smooth_pos = pos
            self._smooth_energy = raw_energy
            self._smooth_vol_energy = vol_target
            self._smooth_hz = target_hz
        else:
            self._smooth_pos += 0.42 * (pos - self._smooth_pos)
            self._smooth_energy += 0.25 * (raw_energy - self._smooth_energy)
            self._smooth_hz += 0.22 * (target_hz - self._smooth_hz)
            tau = (
                max(0.05, float(volume_config.attack_s))
                if vol_target >= self._smooth_vol_energy
                else max(0.05, float(volume_config.release_s))
            ) if volume_config is not None else 0.8
            alpha = 1.0 - math.exp(-dt_s / tau)
            self._smooth_vol_energy += alpha * (vol_target - self._smooth_vol_energy)
        self._last_ms = float(time_ms)

        st = self.style
        energy = _clamp(self._smooth_energy * max(0.25, min(1.5, float(intensity_scale))), 0.0, 1.0)
        norm_pos = _clamp(self._smooth_pos / 100.0, 0.0, 1.0)

        ramp_level, sym_vol_pct = self.symphony.update_volume_response(
            time_ms=time_ms,
            raw_energy=raw_energy,
            ahead_energy=ahead_energy,
            preset=preset,
        )
        cadence_norm = _clamp((self._smooth_hz - am_min) / max(0.1, am_max - am_min), 0.0, 1.0)
        mix_vals = self.symphony.evaluate_channels(
            dt_s=dt_s,
            pos_norm=norm_pos,
            speed_norm=energy,
            cadence_norm=cadence_norm,
            ramp_level=ramp_level,
        )

        # 1. Shared Key — Resonant Carrier Glide inside preset frequency bounds
        f_min = float(preset.frequency_min_hz)
        f_max = float(preset.frequency_max_hz)
        # Keep headroom for Channel B harmonic ratio (f_B = f_A * st.carrier_ratio <= f_max)
        a_max = min(f_max, f_max / max(1.0, st.carrier_ratio))
        if a_max <= f_min:
            a_max = f_max
        freq_a = _clamp(f_min + (a_max - f_min) * mix_vals["freq"], f_min, a_max)
        freq_b = _clamp(freq_a * st.carrier_ratio, f_min, f_max)

        # 2. Conducted Tempo Grid — Polyrhythmic Pulse Rate & Depth
        am_a = _clamp(am_min + (am_max - am_min) * mix_vals["am_rate"], am_min, am_max)
        am_b_raw = am_a * st.tempo_ratio
        if am_b_raw > am_max and st.tempo_ratio > 1.0:
            # Fold down to matching sub-harmonic (e.g., 2:1 -> 1:2, 3:2 -> 2:3) so harmony never breaks
            am_b_raw = am_a / st.tempo_ratio
        am_b = _clamp(am_b_raw, am_min, am_max)

        am_d_min = float(preset.am_depth_min_percent)
        am_d_max = float(preset.am_depth_max_percent)
        depth_a = _clamp(am_d_min + (am_d_max - am_d_min) * mix_vals["am_depth"], am_d_min, am_d_max)
        # Call & Response shifts slight rhythmic emphasis smoothly with L0 stroke position
        pan_bias = (norm_pos - 0.5) * 14.0 if st.key == "call_and_response" else 0.0
        depth_b = _clamp(depth_a + st.depth_bias_b + pan_bias, am_d_min, am_d_max)

        # 3. Unified Breathing Sub-Rhythm (Secondary AM) & Ensemble FM Shimmer
        sam_min = float(preset.secondary_am_rate_min_hz)
        sam_max = float(preset.secondary_am_rate_max_hz)
        sam_rate = _clamp(am_a * 0.5, sam_min, sam_max)
        sam_d_min = float(preset.secondary_am_depth_min_percent)
        sam_d_max = float(preset.secondary_am_depth_max_percent)
        sam_depth = _clamp(sam_d_max * st.secondary_depth_scale * energy, sam_d_min, sam_d_max)

        fm_rate = round(max(0.05, sam_rate * 0.5), 3)
        fm_lo = float(preset.fm_depth_min_percent)
        fm_hi = float(preset.fm_depth_max_percent)
        fm_pct = _clamp(fm_lo + max(0.0, fm_hi - fm_lo) * mix_vals["fm_depth"], fm_lo, fm_hi)
        fm_depth_a = round(min(freq_a * fm_pct / 100.0, max(0.0, freq_a - f_min), max(0.0, f_max - freq_a)), 3)
        fm_depth_b = round(min(freq_b * fm_pct / 100.0, max(0.0, freq_b - f_min), max(0.0, f_max - freq_b)), 3)

        if self.symphony.volume.enabled and volume_left is None and volume_right is None:
            vol_l = sym_vol_pct
            vol_r = sym_vol_pct
        elif volume_config is not None and volume_config.enabled and volume_left is None and volume_right is None:
            shaped = volume_config.apply_shape(self._smooth_vol_energy)
            v_span = float(preset.volume_max) - float(preset.volume_min)
            v_floor = float(preset.volume_min) + v_span * _clamp(volume_config.floor_percent / 100.0, 0.0, 1.0)
            v_ceil = float(preset.volume_min) + v_span * _clamp(volume_config.ceiling_percent / 100.0, 0.0, 1.0)
            v_auto = v_floor + max(0.0, v_ceil - v_floor) * shaped
            vol_l = v_auto
            vol_r = v_auto
        else:
            vol_l = float(preset.volume_start if volume_left is None else volume_left)
            vol_r = float(preset.volume_start if volume_right is None else volume_right)

        left_state = {
            "active": True,
            "volume": round(_clamp(vol_l, preset.volume_min, preset.volume_max), 3),
            "freq": round(freq_a, 2),
            "amType": "sine",
            "amDepth": round(depth_a, 2),
            "amFreq": round(am_a, 3),
            "secondaryAmType": "sine",
            "secondaryAmDepth": round(sam_depth, 2),
            "secondaryAmFreq": round(sam_rate, 3),
            "fmType": "sine" if fm_depth_a > 0.05 else "none",
            "fmDepth": fm_depth_a if fm_depth_a > 0.05 else 0.0,
            "fmFreq": fm_rate if fm_depth_a > 0.05 else 0.0,
            "rampTarget": round(_clamp(vol_l, preset.volume_min, preset.volume_max), 3),
            "rampRate": 0.0,
        }
        right_state = {
            "active": True,
            "volume": round(_clamp(vol_r, preset.volume_min, preset.volume_max), 3),
            "freq": round(freq_b, 2),
            "amType": "sine",
            "amDepth": round(depth_b, 2),
            "amFreq": round(am_b, 3),
            "secondaryAmType": "sine",
            "secondaryAmDepth": round(sam_depth, 2),
            "secondaryAmFreq": round(sam_rate, 3),
            "fmType": "sine" if fm_depth_b > 0.05 else "none",
            "fmDepth": fm_depth_b if fm_depth_b > 0.05 else 0.0,
            "fmFreq": fm_rate if fm_depth_b > 0.05 else 0.0,
            "rampTarget": round(_clamp(vol_r, preset.volume_min, preset.volume_max), 3),
            "rampRate": 0.0,
        }
        return OrchestraFrame(
            left=left_state,
            right=right_state,
            position=round(pos, 2),
            velocity_pts_s=round(vel, 1),
            stroke_hz=round(am_a, 3),
            energy=round(energy, 3),
            style_label=st.label,
        )
