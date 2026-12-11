"""Symphony Mixer & Volume Response engine for Signal Lab's Funscript Orchestra.

Adapts Vector-style multi-source modulation mixing and lookahead volume
response envelopes to Signal Lab's continuous dual-channel AM/FM synth:
  - Volume & Response produces a smooth `ramp_level` (0..1) and lane volume
    using rest detection, reversal window hold, fall time, return ramp, and
    selectable response curve shapes.
  - Symphony Mixer blends Primary and Secondary telemetry sources (`Ramp level`,
    `Position (L0)`, `Speed`, `Cadence`) with optional inversion, Mix %, per-channel
    Lag (ms), and Range [min, max] scaling inside the active `SignalPreset`.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import time
from typing import Any

from .presets import SignalPreset


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else hi if val > hi else val


MODULATION_SOURCES: tuple[str, ...] = (
    "Ramp level",
    "Position (L0)",
    "Speed",
    "Cadence",
)

RESPONSE_SHAPES: tuple[str, ...] = ("Linear", "Smooth", "Exponential")


@dataclass
class VolumeResponseSettings:
    enabled: bool = True
    ramp_speed_ratio: float = 20.0
    fall_time_s: float = 5.0
    rest_level: float = 0.40
    rest_after_s: float = 1.8
    return_ramp_s: float = 1.0
    reversal_window_s: float = 2.0
    shape: str = "Smooth"
    lookahead_s: float = 2.0
    primary_min: float = 0.0
    primary_max: float = 1.0
    primary_ceiling: float = 0.80

    def apply_shape(self, x: float) -> float:
        u = _clamp(float(x), 0.0, 1.0)
        kind = str(self.shape or "Smooth").lower()
        if kind == "linear":
            return u
        if kind == "exponential":
            return u ** 1.8
        return u * u * (3.0 - 2.0 * u)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "VolumeResponseSettings":
        if not isinstance(data, dict):
            return cls()
        defaults = cls()
        return cls(
            enabled=bool(data.get("enabled", defaults.enabled)),
            ramp_speed_ratio=_clamp(float(data.get("ramp_speed_ratio", defaults.ramp_speed_ratio)), 1.0, 100.0),
            fall_time_s=_clamp(float(data.get("fall_time_s", defaults.fall_time_s)), 0.1, 30.0),
            rest_level=_clamp(float(data.get("rest_level", defaults.rest_level)), 0.0, 1.0),
            rest_after_s=_clamp(float(data.get("rest_after_s", defaults.rest_after_s)), 0.0, 20.0),
            return_ramp_s=_clamp(float(data.get("return_ramp_s", defaults.return_ramp_s)), 0.05, 15.0),
            reversal_window_s=_clamp(float(data.get("reversal_window_s", defaults.reversal_window_s)), 0.0, 10.0),
            shape=str(data.get("shape") or defaults.shape),
            lookahead_s=_clamp(float(data.get("lookahead_s", defaults.lookahead_s)), 0.0, 3.0),
            primary_min=_clamp(float(data.get("primary_min", defaults.primary_min)), 0.0, 1.0),
            primary_max=_clamp(float(data.get("primary_max", defaults.primary_max)), 0.0, 1.0),
            primary_ceiling=_clamp(float(data.get("primary_ceiling", defaults.primary_ceiling)), 0.05, 1.0),
        )


@dataclass
class MixerChannelConfig:
    key: str
    label: str
    enabled: bool = True
    primary_source: str = "Ramp level"
    primary_invert: bool = False
    secondary_source: str = "Speed"
    secondary_invert: bool = False
    mix_percent: float = 50.0  # 0 = 100% Primary, 100 = 100% Secondary
    lag_ms: float = 0.0
    damping_s: float = 0.0
    min_norm: float = 0.0
    max_norm: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], fallback: "MixerChannelConfig") -> "MixerChannelConfig":
        if not isinstance(data, dict):
            return MixerChannelConfig(**asdict(fallback))
        lo = _clamp(float(data.get("min_norm", fallback.min_norm)), 0.0, 1.0)
        hi = max(lo, _clamp(float(data.get("max_norm", fallback.max_norm)), 0.0, 1.0))
        return cls(
            key=fallback.key,
            label=fallback.label,
            enabled=bool(data.get("enabled", fallback.enabled)),
            primary_source=str(data.get("primary_source") or fallback.primary_source),
            primary_invert=bool(data.get("primary_invert", fallback.primary_invert)),
            secondary_source=str(data.get("secondary_source") or fallback.secondary_source),
            secondary_invert=bool(data.get("secondary_invert", fallback.secondary_invert)),
            mix_percent=_clamp(float(data.get("mix_percent", fallback.mix_percent)), 0.0, 100.0),
            lag_ms=_clamp(float(data.get("lag_ms", fallback.lag_ms)), 0.0, 2000.0),
            damping_s=_clamp(float(data.get("damping_s", fallback.damping_s)), 0.0, 10.0),
            min_norm=lo,
            max_norm=hi,
        )


def default_mixer_channels() -> dict[str, MixerChannelConfig]:
    return {
        "freq": MixerChannelConfig(
            key="freq",
            label="Carrier (freq) · Pitch",
            enabled=True,
            primary_source="Position (L0)",
            primary_invert=False,
            secondary_source="Ramp level",
            secondary_invert=False,
            mix_percent=25.0,
            lag_ms=0.0,
            min_norm=0.0,
            max_norm=1.0,
        ),
        "am_rate": MixerChannelConfig(
            key="am_rate",
            label="AM pulse rate · Rhythm",
            enabled=True,
            primary_source="Cadence",
            primary_invert=False,
            secondary_source="Ramp level",
            secondary_invert=False,
            mix_percent=33.0,
            lag_ms=0.0,
            min_norm=0.0,
            max_norm=1.0,
        ),
        "am_depth": MixerChannelConfig(
            key="am_depth",
            label="AM pulse depth · Attack",
            enabled=True,
            primary_source="Ramp level",
            primary_invert=False,
            secondary_source="Speed",
            secondary_invert=False,
            mix_percent=50.0,
            lag_ms=0.0,
            min_norm=0.0,
            max_norm=1.0,
        ),
        "fm_depth": MixerChannelConfig(
            key="fm_depth",
            label="FM shimmer · Sustain",
            enabled=True,
            primary_source="Speed",
            primary_invert=False,
            secondary_source="Ramp level",
            secondary_invert=False,
            mix_percent=43.0,
            lag_ms=0.0,
            min_norm=0.0,
            max_norm=1.0,
        ),
    }


SYMPHONY_MIX_PRESETS: dict[str, dict[str, dict[str, Any]]] = {
    "Balanced Classic": {
        "freq": {"primary_source": "Position (L0)", "primary_invert": False, "secondary_source": "Ramp level", "secondary_invert": False, "mix_percent": 25.0, "lag_ms": 0.0, "damping_s": 0.0, "min_norm": 0.0, "max_norm": 1.0},
        "am_rate": {"primary_source": "Cadence", "primary_invert": False, "secondary_source": "Ramp level", "secondary_invert": False, "mix_percent": 33.0, "lag_ms": 0.0, "damping_s": 0.0, "min_norm": 0.0, "max_norm": 1.0},
        "am_depth": {"primary_source": "Ramp level", "primary_invert": False, "secondary_source": "Speed", "secondary_invert": False, "mix_percent": 50.0, "lag_ms": 0.0, "damping_s": 0.0, "min_norm": 0.0, "max_norm": 1.0},
        "fm_depth": {"primary_source": "Speed", "primary_invert": False, "secondary_source": "Ramp level", "secondary_invert": False, "mix_percent": 43.0, "lag_ms": 0.0, "damping_s": 0.0, "min_norm": 0.0, "max_norm": 1.0},
    },
    "Velvet Drift": {
        "freq": {"primary_source": "Ramp level", "primary_invert": False, "secondary_source": "Position (L0)", "secondary_invert": False, "mix_percent": 35.0, "lag_ms": 120.0, "min_norm": 0.0, "max_norm": 0.80},
        "am_rate": {"primary_source": "Ramp level", "primary_invert": False, "secondary_source": "Cadence", "secondary_invert": False, "mix_percent": 25.0, "lag_ms": 150.0, "min_norm": 0.0, "max_norm": 0.65},
        "am_depth": {"primary_source": "Ramp level", "primary_invert": False, "secondary_source": "Speed", "secondary_invert": False, "mix_percent": 30.0, "lag_ms": 100.0, "min_norm": 0.05, "max_norm": 0.70},
        "fm_depth": {"primary_source": "Ramp level", "primary_invert": False, "secondary_source": "Position (L0)", "secondary_invert": False, "mix_percent": 20.0, "lag_ms": 180.0, "min_norm": 0.0, "max_norm": 0.60},
    },
    "Kinetic Pulse": {
        "freq": {"primary_source": "Position (L0)", "primary_invert": False, "secondary_source": "Speed", "secondary_invert": False, "mix_percent": 20.0, "lag_ms": 0.0, "min_norm": 0.05, "max_norm": 1.0},
        "am_rate": {"primary_source": "Cadence", "primary_invert": False, "secondary_source": "Speed", "secondary_invert": False, "mix_percent": 40.0, "lag_ms": 0.0, "min_norm": 0.10, "max_norm": 1.0},
        "am_depth": {"primary_source": "Speed", "primary_invert": False, "secondary_source": "Ramp level", "secondary_invert": False, "mix_percent": 35.0, "lag_ms": 0.0, "min_norm": 0.15, "max_norm": 1.0},
        "fm_depth": {"primary_source": "Speed", "primary_invert": False, "secondary_source": "Cadence", "secondary_invert": False, "mix_percent": 30.0, "lag_ms": 40.0, "min_norm": 0.10, "max_norm": 0.95},
    },
    "Invert Counterpoint": {
        "freq": {"primary_source": "Position (L0)", "primary_invert": False, "secondary_source": "Ramp level", "secondary_invert": True, "mix_percent": 30.0, "lag_ms": 60.0, "min_norm": 0.0, "max_norm": 1.0},
        "am_rate": {"primary_source": "Speed", "primary_invert": False, "secondary_source": "Ramp level", "secondary_invert": True, "mix_percent": 40.0, "lag_ms": 60.0, "min_norm": 0.05, "max_norm": 0.95},
        "am_depth": {"primary_source": "Ramp level", "primary_invert": True, "secondary_source": "Speed", "secondary_invert": False, "mix_percent": 50.0, "lag_ms": 40.0, "min_norm": 0.10, "max_norm": 0.90},
        "fm_depth": {"primary_source": "Ramp level", "primary_invert": False, "secondary_source": "Speed", "secondary_invert": True, "mix_percent": 45.0, "lag_ms": 80.0, "min_norm": 0.0, "max_norm": 0.85},
    },
}


class SymphonyEngine:
    """Stateful evaluator for Volume & Response envelope + 4-channel Symphony Mixer."""

    def __init__(
        self,
        volume_settings: VolumeResponseSettings | None = None,
        channels: dict[str, MixerChannelConfig] | None = None,
        mixer_enabled: bool = True,
    ) -> None:
        self.volume = volume_settings or VolumeResponseSettings()
        self.channels: dict[str, MixerChannelConfig] = channels or default_mixer_channels()
        self.mixer_enabled: bool = bool(mixer_enabled)
        self._ramp_level: float = self.volume.rest_level
        self._still_s: float = 0.0
        self._last_motion_time_s: float = 0.0
        self._last_time_ms: float | None = None
        self._last_wall_s: float | None = None
        self._channel_live: dict[str, float] = {k: 0.5 for k in self.channels}
        self._live_primary: float = self.volume.rest_level

    def reset(self) -> None:
        self._ramp_level = self.volume.rest_level
        self._still_s = 0.0
        self._last_motion_time_s = 0.0
        self._last_time_ms = None
        self._last_wall_s = None
        self._channel_live = {k: 0.5 for k in self.channels}
        self._live_primary = self.volume.rest_level

    def settle_to_rest(self, *, wall_s: float | None = None) -> float:
        """Smoothly decay volume response toward `rest_level` when playback/MFP pauses."""
        now_w = time.monotonic() if wall_s is None else float(wall_s)
        dt_s = 0.05 if self._last_wall_s is None else _clamp(now_w - self._last_wall_s, 0.005, 0.25)
        self._last_wall_s = now_w
        v = self.volume
        target = v.rest_level if v.enabled else 0.0
        tau = max(0.05, min(1.5, v.fall_time_s * 0.4))
        alpha = 1.0 - math.exp(-dt_s / tau)
        self._ramp_level += alpha * (target - self._ramp_level)
        shaped = v.apply_shape(self._ramp_level)
        lo_p = min(v.primary_min, v.primary_max)
        hi_p = max(v.primary_min, v.primary_max)
        self._live_primary = _clamp(lo_p + (hi_p - lo_p) * shaped, 0.0, 1.0)
        return self._live_primary

    def apply_mix_preset(self, name: str) -> None:
        spec = SYMPHONY_MIX_PRESETS.get(name)
        if not spec:
            return
        defaults = default_mixer_channels()
        for key, patch in spec.items():
            base = self.channels.get(key) or defaults[key]
            self.channels[key] = MixerChannelConfig.from_dict(patch, base)

    def update_volume_response(
        self,
        *,
        time_ms: float,
        raw_energy: float,
        ahead_energy: float,
        preset: SignalPreset,
        wall_s: float | None = None,
    ) -> tuple[float, float]:
        """Advance Volume & Response envelope and return `(ramp_level_0_1, volume_percent)`."""
        v = self.volume
        now_w = time.monotonic() if wall_s is None else float(wall_s)
        dt_wall = 0.05 if self._last_wall_s is None else _clamp(now_w - self._last_wall_s, 0.005, 0.25)
        self._last_wall_s = now_w

        target_drive = _clamp(max(raw_energy, ahead_energy) * (v.ramp_speed_ratio / 20.0), 0.0, 1.0)
        is_reset = self._last_time_ms is None or abs(time_ms - self._last_time_ms) > 1500.0
        now_s = time_ms / 1000.0
        if is_reset:
            self._still_s = 0.0 if target_drive >= 0.08 else v.rest_after_s
            self._last_motion_time_s = now_s if target_drive >= 0.08 else now_s - v.reversal_window_s - 1.0
            self._ramp_level = target_drive if target_drive >= 0.08 else v.rest_level
        else:
            dt_script = abs(time_ms - self._last_time_ms) / 1000.0
            dt_s = _clamp(dt_script if dt_script > 0.001 else dt_wall, 0.005, 0.25)
            if target_drive >= 0.08:
                self._still_s = 0.0
                self._last_motion_time_s = now_s
            else:
                self._still_s += dt_s

            in_reversal_hold = (now_s - self._last_motion_time_s) <= v.reversal_window_s and dt_script > 0.001
            if v.enabled and self._still_s >= v.rest_after_s and not in_reversal_hold:
                desired = v.rest_level
                tau = max(0.05, v.fall_time_s)
            elif in_reversal_hold and target_drive < self._ramp_level:
                desired = max(v.rest_level, self._ramp_level * 0.96)
                tau = max(0.05, v.fall_time_s)
            else:
                desired = max(v.rest_level, target_drive) if v.enabled else target_drive
                tau = max(0.05, v.return_ramp_s if desired >= self._ramp_level else v.fall_time_s)

            alpha = 1.0 - math.exp(-dt_s / tau)
            self._ramp_level += alpha * (desired - self._ramp_level)

        self._last_time_ms = float(time_ms)
        shaped = v.apply_shape(self._ramp_level)
        lo_p = min(v.primary_min, v.primary_max)
        hi_p = max(v.primary_min, v.primary_max)
        primary = _clamp(lo_p + (hi_p - lo_p) * shaped, 0.0, 1.0)
        self._live_primary = primary

        vol_span = float(preset.volume_max) - float(preset.volume_min)
        vol_pct = float(preset.volume_min) + vol_span * primary * _clamp(v.primary_ceiling, 0.05, 1.0)
        return primary, _clamp(vol_pct, float(preset.volume_min), float(preset.volume_max))

    def _source_value(
        self,
        name: str,
        *,
        pos_norm: float,
        speed_norm: float,
        cadence_norm: float,
        ramp_level: float,
    ) -> float:
        if name == "Position (L0)":
            return pos_norm
        if name == "Speed":
            return speed_norm
        if name == "Cadence":
            return cadence_norm
        return ramp_level

    def evaluate_channels(
        self,
        *,
        dt_s: float,
        pos_norm: float,
        speed_norm: float,
        cadence_norm: float,
        ramp_level: float,
    ) -> dict[str, float]:
        """Compute normalized `[0..1]` live values for each Symphony Mixer channel."""
        results: dict[str, float] = {}
        for key, ch in self.channels.items():
            if not ch.enabled:
                val = 0.5 * (ch.min_norm + ch.max_norm)
                self._channel_live[key] = val
                results[key] = val
                continue
            p_val = self._source_value(
                ch.primary_source,
                pos_norm=pos_norm,
                speed_norm=speed_norm,
                cadence_norm=cadence_norm,
                ramp_level=ramp_level,
            )
            if ch.primary_invert:
                p_val = 1.0 - p_val
            s_val = self._source_value(
                ch.secondary_source,
                pos_norm=pos_norm,
                speed_norm=speed_norm,
                cadence_norm=cadence_norm,
                ramp_level=ramp_level,
            )
            if ch.secondary_invert:
                s_val = 1.0 - s_val
            sec_w = _clamp(ch.mix_percent / 100.0, 0.0, 1.0)
            blended = (1.0 - sec_w) * p_val + sec_w * s_val
            target = _clamp(ch.min_norm + (ch.max_norm - ch.min_norm) * blended, 0.0, 1.0)
            tau_s = max(0.0, ch.lag_ms / 1000.0) + max(0.0, ch.damping_s)
            if tau_s > 0.001:
                alpha = 1.0 - math.exp(-_clamp(dt_s, 0.005, 0.25) / tau_s)
                prev = self._channel_live.get(key, target)
                val = prev + alpha * (target - prev)
            else:
                val = target
            self._channel_live[key] = val
            results[key] = val
        return results

    def live_readouts(self) -> tuple[float, dict[str, float]]:
        return self._live_primary, dict(self._channel_live)
