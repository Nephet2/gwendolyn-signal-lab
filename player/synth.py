from __future__ import annotations

from array import array
from bisect import bisect_right
from io import BytesIO
import math
import wave
from typing import Any

import numpy as np

from .session_model import SignalEvent, SignalSession


TAU = math.tau


def _number(state: dict[str, Any], key: str, default: float = 0.0) -> float:
    value = state.get(key, default)
    try:
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def waveform(name: str, phase: float) -> float:
    cycle = (phase / TAU) % 1.0
    name = str(name or "none").lower()
    if name == "none":
        return 0.0
    if name == "sine":
        return math.sin(phase)
    if name == "square":
        return 1.0 if cycle < 0.5 else -1.0
    if name == "triangle":
        return 1.0 - 4.0 * abs(cycle - 0.5)
    if name == "sawtooth":
        return 2.0 * cycle - 1.0
    raise ValueError(f"Unsupported waveform: {name}")


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


class ChannelRenderer:
    def __init__(
        self,
        events: tuple[SignalEvent, ...],
        offset_ms: int = 0,
        *,
        start_state: dict[str, Any] | None = None,
        end_state: dict[str, Any] | None = None,
        interp_duration_ms: float = 0.0,
    ) -> None:
        if not events:
            raise ValueError("Cannot render an empty signal lane")
        starts = [event.time_ms for event in events]
        self.events = events
        self.index = max(0, bisect_right(starts, offset_ms) - 1)
        self.carrier_phase = 0.0
        self.am_phase = 0.0
        self.fm_phase = 0.0
        self.secondary_am_phase = 0.0
        self._start_state = start_state
        self._end_state = end_state
        self._interp_duration_ms = max(0.0, float(interp_duration_ms))

    def _state(self, position_ms: float) -> tuple[dict[str, Any], float]:
        while self.index + 1 < len(self.events) and position_ms >= self.events[self.index + 1].time_ms:
            self.index += 1
        event = self.events[self.index]
        state = event.message
        volume = _number(state, "volume")
        target = _number(state, "rampTarget", volume)
        rate = max(0.0, _number(state, "rampRate"))
        if rate:
            elapsed_s = max(0.0, (position_ms - event.time_ms) / 1000.0)
            movement = rate * elapsed_s
            volume = min(target, volume + movement) if target >= volume else max(target, volume - movement)
        return state, volume

    def sample(self, position_ms: float, sample_rate: int) -> float:
        if self._start_state is not None and self._end_state is not None and self._interp_duration_ms > 0.0:
            s0 = self._start_state
            s1 = self._end_state
            a0 = bool(s0.get("active", False))
            a1 = bool(s1.get("active", False))
            if not a0 and not a1:
                return 0.0
            t = min(1.0, max(0.0, (position_ms + 1000.0 / sample_rate) / self._interp_duration_ms))
            v0 = _number(s0, "volume") if a0 else 0.0
            v1 = _number(s1, "volume") if a1 else 0.0
            volume = _lerp(v0, v1, t)
            if not a0:
                s0 = s1
            elif not a1:
                s1 = s0
            fm_depth = _lerp(_number(s0, "fmDepth"), _number(s1, "fmDepth"), t)
            fm_hz = max(0.0, _lerp(_number(s0, "fmFreq"), _number(s1, "fmFreq"), t))
            base_freq = _lerp(_number(s0, "freq", 500.0), _number(s1, "freq", 500.0), t)
            am_hz = max(0.0, _lerp(_number(s0, "amFreq"), _number(s1, "amFreq"), t))
            am_depth = min(1.0, max(0.0, _lerp(_number(s0, "amDepth"), _number(s1, "amDepth"), t) / 100.0))
            sec_hz = max(0.0, _lerp(_number(s0, "secondaryAmFreq"), _number(s1, "secondaryAmFreq"), t))
            sec_depth = min(1.0, max(0.0, _lerp(_number(s0, "secondaryAmDepth"), _number(s1, "secondaryAmDepth"), t) / 100.0))
            fm_type = s1.get("fmType", "none")
            am_type = s1.get("amType", "none")
            sec_type = s1.get("secondaryAmType", "none")
        else:
            state, volume = self._state(position_ms)
            if not bool(state.get("active", False)):
                return 0.0
            fm_depth = _number(state, "fmDepth")
            fm_hz = max(0.0, _number(state, "fmFreq"))
            base_freq = _number(state, "freq", 500.0)
            am_hz = max(0.0, _number(state, "amFreq"))
            am_depth = min(1.0, max(0.0, _number(state, "amDepth") / 100.0))
            sec_hz = max(0.0, _number(state, "secondaryAmFreq"))
            sec_depth = min(1.0, max(0.0, _number(state, "secondaryAmDepth") / 100.0))
            fm_type = state.get("fmType", "none")
            am_type = state.get("amType", "none")
            sec_type = state.get("secondaryAmType", "none")

        fm = waveform(fm_type, self.fm_phase) * fm_depth
        carrier_hz = min(sample_rate * 0.45, max(1.0, base_freq + fm))
        self.carrier_phase = (self.carrier_phase + TAU * carrier_hz / sample_rate) % TAU
        self.am_phase = (self.am_phase + TAU * am_hz / sample_rate) % TAU
        self.fm_phase = (self.fm_phase + TAU * fm_hz / sample_rate) % TAU
        self.secondary_am_phase = (self.secondary_am_phase + TAU * sec_hz / sample_rate) % TAU
        envelope = 1.0 - am_depth / 2.0 + waveform(am_type, self.am_phase) * am_depth / 2.0
        secondary_envelope = 1.0 - sec_depth / 2.0 + waveform(sec_type, self.secondary_am_phase) * sec_depth / 2.0
        return math.sin(self.carrier_phase) * min(1.0, max(0.0, volume / 100.0)) * max(0.0, envelope) * max(0.0, secondary_envelope)


def _encode(left: ChannelRenderer, right: ChannelRenderer, *, offset_s: float,
            duration_s: float, sample_rate: int, preview_gain: float,
            start_preview_gain: float | None = None) -> bytes:
    frames = int(round(duration_s * sample_rate))
    pcm = array("h")
    for index in range(frames):
        position_ms = (offset_s + index / sample_rate) * 1000.0
        if start_preview_gain is None or frames <= 1:
            gain = preview_gain
        else:
            gain = start_preview_gain + (preview_gain - start_preview_gain) * index / (frames - 1)
        for renderer in (left, right):
            value = min(1.0, max(-1.0, renderer.sample(position_ms, sample_rate) * gain))
            pcm.append(int(round(value * 32767)))
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())
    return output.getvalue()


def render_session(session: SignalSession, *, offset_s: float, duration_s: float = 10.0,
                   sample_rate: int = 44100, preview_gain: float = 0.05) -> bytes:
    if not 8000 <= int(sample_rate) <= 96000:
        raise ValueError("sample_rate must be between 8000 and 96000")
    if not 0.001 <= float(preview_gain) <= 0.10:
        raise ValueError("preview_gain must be between 0.001 and 0.10")
    offset_s = max(0.0, float(offset_s))
    remaining = session.duration_ms / 1000.0 - offset_s
    duration_s = min(float(duration_s), remaining, 30.0)
    if duration_s <= 0:
        raise ValueError("Preview position is beyond the session duration")
    return _encode(
        ChannelRenderer(session.left, int(offset_s * 1000)),
        ChannelRenderer(session.right, int(offset_s * 1000)),
        offset_s=offset_s, duration_s=duration_s,
        sample_rate=sample_rate, preview_gain=preview_gain,
    )


def render_states(left_state: dict[str, Any], right_state: dict[str, Any], *,
                  duration_s: float = 10.0, sample_rate: int = 44100,
                  preview_gain: float = 0.05) -> bytes:
    duration_ms = int(round(duration_s * 1000))
    left = (SignalEvent(0, duration_ms, dict(left_state)),)
    right = (SignalEvent(0, duration_ms, dict(right_state)),)
    return _encode(ChannelRenderer(left), ChannelRenderer(right), offset_s=0.0,
                   duration_s=duration_s, sample_rate=sample_rate, preview_gain=preview_gain)


def _waveform_np(name: str, phase: np.ndarray) -> np.ndarray:
    kind = str(name or "none").lower()
    if kind == "none":
        return np.zeros_like(phase)
    if kind == "sine":
        return np.sin(phase)
    cycle = np.mod(phase / TAU, 1.0)
    if kind == "square":
        return np.where(cycle < 0.5, 1.0, -1.0)
    if kind == "triangle":
        return 1.0 - 4.0 * np.abs(cycle - 0.5)
    if kind == "sawtooth":
        return 2.0 * cycle - 1.0
    raise ValueError(f"Unsupported waveform: {kind}")


def _render_channel_np(
    end_state: dict[str, Any],
    *,
    start_state: dict[str, Any] | None,
    phase_dict: dict[str, float],
    frames: int,
    sample_rate: int,
) -> tuple[np.ndarray, dict[str, float]]:
    c_ph = float(phase_dict.get("carrier_phase", 0.0))
    a_ph = float(phase_dict.get("am_phase", 0.0))
    f_ph = float(phase_dict.get("fm_phase", 0.0))
    s_ph = float(phase_dict.get("secondary_am_phase", 0.0))
    out_phases = {
        "carrier_phase": c_ph,
        "am_phase": a_ph,
        "fm_phase": f_ph,
        "secondary_am_phase": s_ph,
    }
    if frames <= 0:
        return np.zeros(0, dtype=np.float64), out_phases

    s0 = end_state if start_state is None else start_state
    s1 = end_state
    a0 = bool(s0.get("active", False))
    a1 = bool(s1.get("active", False))
    if not a0 and not a1:
        return np.zeros(frames, dtype=np.float64), out_phases

    t = (np.arange(frames, dtype=np.float64) + 1.0) / frames if start_state is not None else np.ones(frames, dtype=np.float64)
    v0 = _number(s0, "volume") if a0 else 0.0
    v1 = _number(s1, "volume") if a1 else 0.0
    volume = v0 + (v1 - v0) * t
    if not a0:
        s0 = s1
    elif not a1:
        s1 = s0

    def _ramp(key: str, default: float = 0.0) -> np.ndarray:
        x0 = _number(s0, key, default)
        x1 = _number(s1, key, default)
        if x0 == x1 or start_state is None:
            return np.full(frames, x1, dtype=np.float64)
        return x0 + (x1 - x0) * t

    fm_depth = _ramp("fmDepth")
    fm_hz = np.maximum(0.0, _ramp("fmFreq"))
    base_freq = _ramp("freq", 500.0)
    am_hz = np.maximum(0.0, _ramp("amFreq"))
    am_depth = np.clip(_ramp("amDepth") / 100.0, 0.0, 1.0)
    sec_hz = np.maximum(0.0, _ramp("secondaryAmFreq"))
    sec_depth = np.clip(_ramp("secondaryAmDepth") / 100.0, 0.0, 1.0)

    d_fm = (TAU / sample_rate) * fm_hz
    fm_cum = np.cumsum(d_fm)
    fm_eval = np.mod(f_ph + fm_cum - d_fm, TAU)
    out_phases["fm_phase"] = float((f_ph + fm_cum[-1]) % TAU)

    d_am = (TAU / sample_rate) * am_hz
    am_cum = np.cumsum(d_am)
    am_eval = np.mod(a_ph + am_cum - d_am, TAU)
    out_phases["am_phase"] = float((a_ph + am_cum[-1]) % TAU)

    d_sec = (TAU / sample_rate) * sec_hz
    sec_cum = np.cumsum(d_sec)
    sec_eval = np.mod(s_ph + sec_cum - d_sec, TAU)
    out_phases["secondary_am_phase"] = float((s_ph + sec_cum[-1]) % TAU)

    fm_mod = _waveform_np(s1.get("fmType", "none"), fm_eval) * fm_depth
    carrier_hz = np.clip(base_freq + fm_mod, 1.0, sample_rate * 0.45)
    d_car = (TAU / sample_rate) * carrier_hz
    car_eval = np.mod(c_ph + np.cumsum(d_car), TAU)
    out_phases["carrier_phase"] = float(car_eval[-1])

    envelope = np.maximum(0.0, 1.0 - am_depth * 0.5 + _waveform_np(s1.get("amType", "none"), am_eval) * (am_depth * 0.5))
    sec_envelope = np.maximum(
        0.0,
        1.0 - sec_depth * 0.5 + _waveform_np(s1.get("secondaryAmType", "none"), sec_eval) * (sec_depth * 0.5),
    )
    samples = np.sin(car_eval) * np.clip(volume / 100.0, 0.0, 1.0) * envelope * sec_envelope
    return samples, out_phases


def render_states_continuous_pcm16(
    left_state: dict[str, Any],
    right_state: dict[str, Any],
    *,
    phase_state: dict[str, dict[str, float]],
    duration_s: float = 10.0,
    sample_rate: int = 44100,
    preview_gain: float = 0.05,
    start_preview_gain: float | None = None,
    start_left_state: dict[str, Any] | None = None,
    start_right_state: dict[str, Any] | None = None,
) -> bytes:
    """Fast vectorized PCM-16 rendering with continuous oscillator phase and parameter interpolation."""
    frames = max(0, int(round(duration_s * sample_rate)))
    if frames == 0:
        return b""
    left_samples, phase_state["left"] = _render_channel_np(
        dict(left_state),
        start_state=dict(start_left_state) if start_left_state is not None else None,
        phase_dict=phase_state.get("left", {}),
        frames=frames,
        sample_rate=sample_rate,
    )
    right_samples, phase_state["right"] = _render_channel_np(
        dict(right_state),
        start_state=dict(start_right_state) if start_right_state is not None else None,
        phase_dict=phase_state.get("right", {}),
        frames=frames,
        sample_rate=sample_rate,
    )
    if start_preview_gain is None or frames <= 1:
        gain = float(preview_gain)
    else:
        gain = np.linspace(float(start_preview_gain), float(preview_gain), frames, dtype=np.float64)
    stereo = np.empty((frames, 2), dtype=np.float64)
    stereo[:, 0] = np.clip(left_samples * gain, -1.0, 1.0)
    stereo[:, 1] = np.clip(right_samples * gain, -1.0, 1.0)
    pcm = np.rint(stereo * 32767.0).astype("<i2")
    return pcm.tobytes()


def render_states_continuous(left_state: dict[str, Any], right_state: dict[str, Any], *,
                             phase_state: dict[str, dict[str, float]],
                             duration_s: float = 10.0, sample_rate: int = 44100,
                             preview_gain: float = 0.05,
                             start_preview_gain: float | None = None,
                             start_left_state: dict[str, Any] | None = None,
                             start_right_state: dict[str, Any] | None = None) -> bytes:
    """Render a state block while preserving oscillator phases between calls."""
    pcm_bytes = render_states_continuous_pcm16(
        left_state,
        right_state,
        phase_state=phase_state,
        duration_s=duration_s,
        sample_rate=sample_rate,
        preview_gain=preview_gain,
        start_preview_gain=start_preview_gain,
        start_left_state=start_left_state,
        start_right_state=start_right_state,
    )
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm_bytes)
    return output.getvalue()
