from __future__ import annotations

from io import BytesIO
from threading import RLock, Thread, current_thread
import time
import wave
from typing import Any, Callable

import numpy as np

from .synth import render_states_continuous_pcm16
from .pressure_control import PressureControl
from .funscript_balance import scale_stereo
from .mp3_track import (
    AudioTrack,
    CROSSFADE_SECONDS,
    apply_gain_ramp_pcm16,
    compute_sync_action,
)


MONITOR_GAIN = 0.10
MONITOR_MAX_GAIN = 1.00
MONITOR_BLOCK_SECONDS = 0.10
MP3_BLOCK_SECONDS = 0.03
MONITOR_SAMPLE_RATE = 44100
MONITOR_STREAM_LATENCY = "high"
MP3_STREAM_LATENCY = 0.06
MP3_ANALYSER_BLOCK_COUNT = 6
MEDIA_SAFETY_RAMP_SECONDS = 10.0

# Human operators normally alter one perceptual dimension, listen briefly, then
# move to the next. Keep intensity last so character changes can settle before
# level changes. Both lanes move together within each perceptual dimension.
STAGED_PARAMETER_GROUPS = (
    ("freq",),
    ("amFreq", "secondaryAmFreq"),
    ("amDepth", "secondaryAmDepth"),
    ("fmType", "fmDepth", "fmFreq"),
    ("volume", "rampTarget"),
)


class MonitorError(RuntimeError):
    pass


def _sounddevice():
    try:
        import sounddevice as sd
        return sd
    except Exception as exc:
        raise MonitorError("Python package 'sounddevice' is not available") from exc


def validate_output_device(index: int, name: str, query: Callable[[], Any] | None = None) -> int:
    devices = list((query or _sounddevice().query_devices)())
    if not 0 <= int(index) < len(devices):
        raise MonitorError("The latched PortAudio endpoint is no longer present")
    item = devices[int(index)]
    if int(item.get("max_output_channels", 0)) < 2 or str(item.get("name", "")) != str(name):
        raise MonitorError("The latched PortAudio index/name pair has changed")
    return int(index)


def staged_state_plan(left: dict, right: dict, target_left: dict, target_right: dict,
                      transition_seconds: float) -> list[tuple[dict, dict]]:
    """Build one-parameter-at-a-time, smoothly stepped monitor states."""
    current = [dict(left), dict(right)]
    targets = [dict(target_left), dict(target_right)]
    changed_groups = [
        group for group in STAGED_PARAMETER_GROUPS
        if any(current[lane].get(key) != targets[lane].get(key)
               for lane in (0, 1) for key in group)
    ]
    if not changed_groups:
        return [(dict(target_left), dict(target_right))]
    # Spread each dimension across enough monitor blocks to preserve the requested
    # transition duration. Short blocks keep transport and volume controls responsive.
    steps = max(2, int(round(
        float(transition_seconds) / (len(changed_groups) * MONITOR_BLOCK_SECONDS)
    )))
    plan: list[tuple[dict, dict]] = []
    for group in changed_groups:
        starts = [dict(current[0]), dict(current[1])]
        for step in range(1, steps + 1):
            fraction = step / steps
            staged = [dict(current[0]), dict(current[1])]
            for lane in (0, 1):
                for key in group:
                    if key not in targets[lane]:
                        continue
                    old = starts[lane].get(key, targets[lane][key])
                    new = targets[lane][key]
                    if isinstance(old, (int, float)) and isinstance(new, (int, float)):
                        staged[lane][key] = old + (new - old) * fraction
                    elif step == steps:
                        staged[lane][key] = new
            plan.append((staged[0], staged[1]))
        for lane in (0, 1):
            for key in group:
                if key in targets[lane]:
                    current[lane][key] = targets[lane][key]
    # Carry any non-perceptual metadata into the settled final state.
    plan[-1] = (dict(target_left), dict(target_right))
    return plan


def resolve_stream_sample_rate(sd: Any, device: int, fallback: int = MONITOR_SAMPLE_RATE) -> int:
    """Choose a device-supported sample rate (prefers 44100 Hz, falls back to device native rate for WASAPI)."""
    candidates: list[int] = [int(fallback)]
    try:
        devices = list(sd.query_devices())
        if 0 <= int(device) < len(devices):
            native = int(round(float(devices[int(device)].get("default_samplerate") or 0)))
            if 8000 <= native <= 96000 and native not in candidates:
                candidates.append(native)
    except Exception:
        pass
    check_fn = getattr(sd, "check_output_settings", None)
    if callable(check_fn):
        for rate in candidates:
            try:
                check_fn(device=device, channels=2, dtype="int16", samplerate=rate)
                return rate
            except Exception:
                continue
    return candidates[-1] if len(candidates) > 1 and not callable(check_fn) else candidates[0]


def format_output_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "mme error 6" in low or "no driver installed" in low or "paerrorcode -9999" in low:
        return (
            f"{msg} — Bluetooth/MME driver dropped; re-arm (starts with safety ramp) "
            "or switch to the [Windows WASAPI] entry for this device."
        )
    return msg


class HeadphoneMonitor:
    """Explicitly armed continuous audible monitor on one exact endpoint."""

    def __init__(self) -> None:
        self.armed = False
        self.pressure_control = PressureControl()
        self.last_error = ""
        self.underflow_count = 0
        self._lock = RLock()
        self._generation = 0
        self._worker: Thread | None = None
        self._active_sample_rate = MONITOR_SAMPLE_RATE
        self._left: dict = {}
        self._right: dict = {}
        self._target_left: dict = {}
        self._target_right: dict = {}
        self._plan: list[tuple[dict, dict]] = []
        self._paused = True
        self._gain = MONITOR_GAIN
        self._balance = (1.0, 1.0)
        self._analyser_blocks: tuple[bytes, ...] = ()
        # External audio track (MP3/WAV/FLAC/OGG) state
        self._mp3_mode = False
        self._audio_track: AudioTrack | None = None
        self._retired_tracks: list[AudioTrack] = []
        self._audio_clock_external = False
        self._audio_clock_pos_ms = 0.0
        self._audio_clock_rate = 1.0
        self._audio_clock_updated_at = 0.0
        self._audio_pending_seek_ms: float | None = None
        self._audio_last_drift_ms = 0.0
        self._audio_last_rate = 1.0
        self._audio_hard_seek_count = 0
        # Automatic media-switch safety ramp (0.0 -> 1.0 of channel trim over duration)
        self._safety_ramp_factor = 1.0
        self._safety_ramp_duration = MEDIA_SAFETY_RAMP_SECONDS
        self._safety_ramp_just_reset = False

    def trigger_safety_ramp(self, duration_seconds: float = MEDIA_SAFETY_RAMP_SECONDS) -> None:
        """Reset output multiplier to 0% and ramp smoothly to 100% of trims while playing."""
        with self._lock:
            dur = max(0.0, float(duration_seconds))
            self._safety_ramp_duration = dur
            if dur <= 0.0:
                self._safety_ramp_factor = 1.0
                self._safety_ramp_just_reset = False
            else:
                self._safety_ramp_factor = 0.0
                self._safety_ramp_just_reset = True

    def reset_safety_ramp(self) -> None:
        with self._lock:
            self._safety_ramp_factor = 1.0
            self._safety_ramp_just_reset = False

    def set_mp3_mode(self, enabled: bool) -> None:
        with self._lock:
            self._mp3_mode = bool(enabled)

    def _drain_retired_tracks(self) -> None:
        with self._lock:
            retired = list(self._retired_tracks)
            self._retired_tracks.clear()
        for old in retired:
            try:
                old.close()
            except Exception:
                pass

    def set_audio_track(self, track: AudioTrack | None, *, close_previous: bool = False) -> None:
        """Attach, hot-swap, or detach an AudioTrack safely (even while armed)."""
        to_close: AudioTrack | None = None
        with self._lock:
            old = self._audio_track
            if close_previous and old is not None and old is not track:
                if self.armed:
                    self._retired_tracks.append(old)
                else:
                    to_close = old
            self._audio_track = track
            if track is not None:
                self._mp3_mode = True
            self._audio_clock_pos_ms = track.position_ms if track is not None else 0.0
            self._audio_clock_rate = 1.0
            self._audio_clock_updated_at = time.monotonic()
            self._audio_pending_seek_ms = None
            self._audio_last_drift_ms = 0.0
            self._audio_last_rate = 1.0
            self._audio_hard_seek_count = 0
        if to_close is not None:
            try:
                to_close.close()
            except Exception:
                pass

    def sync_audio_clock(
        self,
        position_ms: float,
        rate: float = 1.0,
        *,
        external_clock: bool = True,
        now: float | None = None,
    ) -> None:
        """Update the target playback clock for synchronized MP3 output."""
        with self._lock:
            self._audio_clock_external = bool(external_clock)
            self._audio_clock_pos_ms = max(0.0, float(position_ms))
            self._audio_clock_rate = float(rate) if rate and rate > 0 else 1.0
            self._audio_clock_updated_at = time.monotonic() if now is None else float(now)

    def clear_external_clock(self) -> None:
        with self._lock:
            self._audio_clock_external = False
            self._audio_clock_rate = 1.0
            self._audio_last_drift_ms = 0.0

    def seek_audio(self, position_ms: float, *, crossfade: bool = True) -> None:
        """Seek the active MP3 track cleanly (with crossfade when armed & audible)."""
        with self._lock:
            target = max(0.0, float(position_ms))
            if self.armed and self._audio_track is not None:
                self._audio_pending_seek_ms = target
            elif self._audio_track is not None:
                self._audio_track.seek_ms(target, crossfade=False)
            self._audio_clock_pos_ms = target
            self._audio_clock_updated_at = time.monotonic()

    def audio_position_ms(self) -> int:
        with self._lock:
            if self._audio_track is None:
                return 0
            if self._audio_pending_seek_ms is not None:
                return int(round(self._audio_pending_seek_ms))
            return int(round(self._audio_track.position_ms))

    def audio_eof(self) -> bool:
        with self._lock:
            return bool(self._audio_track is not None and self._audio_track.eof)

    def _render_mp3_block(
        self,
        track: AudioTrack,
        *,
        block_frames: int,
        fade_frames: int,
        paused: bool,
        target_gain: float,
        output_gain: float,
        last_rate: float,
        stream_sample_rate: int = MONITOR_SAMPLE_RATE,
    ) -> tuple[bytes, float, float]:
        """Render one stereo int16 PCM block from `track` with clickless fades & sync."""
        with self._lock:
            pending_seek = self._audio_pending_seek_ms
            self._audio_pending_seek_ms = None
            ext_clock = self._audio_clock_external
            clock_pos = self._audio_clock_pos_ms
            clock_rate = self._audio_clock_rate
            clock_ts = self._audio_clock_updated_at

        sr_ratio = float(track.sample_rate) / float(max(1, int(stream_sample_rate)))

        if pending_seek is not None:
            track.seek_ms(pending_seek, crossfade=(not paused and output_gain > 0.0))

        if paused:
            if output_gain <= 0.0:
                silence = np.zeros((block_frames, 2), dtype="<i2").tobytes()
                return silence, 0.0, last_rate
            # Clickless fade-out (~15 ms) then silence; stop advancing cursor afterward.
            tail_len = min(block_frames, fade_frames)
            raw_tail = track.read_resampled(tail_len, rate=last_rate * sr_ratio)
            padded = np.zeros((block_frames, 2), dtype=np.int16)
            padded[:tail_len] = raw_tail
            frames = apply_gain_ramp_pcm16(padded, output_gain, 0.0, ramp_frames=tail_len)
            return frames, 0.0, last_rate

        effective_rate = 1.0
        drift_ms = 0.0
        if ext_clock:
            elapsed_s = min(0.25, max(0.0, time.monotonic() - clock_ts))
            projected_target_ms = clock_pos + elapsed_s * clock_rate * 1000.0
            needs_seek, effective_rate, drift_ms = compute_sync_action(
                track.position_ms, projected_target_ms, clock_rate
            )
            if needs_seek:
                track.seek_ms(projected_target_ms, crossfade=(output_gain > 0.0))
                drift_ms = 0.0
                with self._lock:
                    self._audio_hard_seek_count += 1
        with self._lock:
            self._audio_last_drift_ms = drift_ms
            self._audio_last_rate = effective_rate

        samples = track.read_resampled(block_frames, rate=effective_rate * sr_ratio)
        # On resume from 0 gain, use ~15 ms clickless fade-in; for volume tweaks ramp across block.
        ramp_len = fade_frames if output_gain == 0.0 and target_gain > 0.0 else block_frames
        frames = apply_gain_ramp_pcm16(samples, output_gain, target_gain, ramp_frames=ramp_len)
        return frames, target_gain, effective_rate

    def arm(self, device_index: int, device_name: str, left: dict, right: dict, *,
            gain: float = MONITOR_GAIN, start_paused: bool = True,
            audio_track: AudioTrack | None = None, mp3_mode: bool | None = None,
            safety_ramp_seconds: float = MEDIA_SAFETY_RAMP_SECONDS) -> None:
        self.pressure_control.target()
        if self.pressure_control.fault:
            raise MonitorError(self.pressure_control.fault)
        validate_output_device(device_index, device_name)
        with self._lock:
            prev_worker = self._worker
            self.armed = False
            self._generation += 1
        if prev_worker is not None and prev_worker is not current_thread() and prev_worker.is_alive():
            prev_worker.join(timeout=0.6)
        with self._lock:
            if audio_track is not None:
                self._audio_track = audio_track
                self._mp3_mode = True
            elif mp3_mode is not None:
                self._mp3_mode = bool(mp3_mode)
            else:
                self._mp3_mode = self._audio_track is not None
            is_mp3 = bool(self._mp3_mode)
            self.armed = True
            self.last_error = ""
            self.underflow_count = 0
            self._left, self._right = dict(left), dict(right)
            self._target_left, self._target_right = dict(left), dict(right)
            self._plan = []
            self._paused = bool(start_paused)
            self._gain = min(MONITOR_MAX_GAIN, max(0.0, float(gain)))
            ramp_dur = max(0.0, float(safety_ramp_seconds))
            if ramp_dur > 0.0:
                self._safety_ramp_factor = 0.0
                self._safety_ramp_duration = ramp_dur
                self._safety_ramp_just_reset = True
            else:
                self._safety_ramp_factor = 1.0
                self._safety_ramp_duration = 0.0
                self._safety_ramp_just_reset = False
            self._analyser_blocks = ()
            self._generation += 1
            generation = self._generation

        def worker() -> None:
            try:
                sd = _sounddevice()
                device = validate_output_device(device_index, device_name, sd.query_devices)
                stream_sr = resolve_stream_sample_rate(sd, device, MONITOR_SAMPLE_RATE)
                with self._lock:
                    self._active_sample_rate = stream_sr
                phase_state: dict[str, dict[str, float]] = {}
                output_gain = 0.0
                output_balance = (1.0, 1.0)
                prev_left_state: dict[str, Any] | None = None
                prev_right_state: dict[str, Any] | None = None
                last_rate = 1.0
                stream_latency = MP3_STREAM_LATENCY if is_mp3 else MONITOR_STREAM_LATENCY
                block_seconds = MP3_BLOCK_SECONDS if is_mp3 else MONITOR_BLOCK_SECONDS
                mp3_block_frames = int(round(MP3_BLOCK_SECONDS * stream_sr))
                mp3_fade_frames = max(1, int(round(CROSSFADE_SECONDS * stream_sr)))
                keep_blocks = MP3_ANALYSER_BLOCK_COUNT if is_mp3 else 2

                with sd.RawOutputStream(samplerate=stream_sr, channels=2, dtype="int16", device=device,
                                        latency=stream_latency) as stream:
                    while True:
                        self._drain_retired_tracks()
                        with self._lock:
                            if not self.armed or generation != self._generation:
                                return
                            if not is_mp3 and self._plan:
                                self._left, self._right = self._plan.pop(0)
                            left_state, right_state = dict(self._left), dict(self._right)
                            paused = self._paused
                            target_gain = 0.0 if paused else self._gain
                            balance = self._balance
                            track = self._audio_track if is_mp3 else None
                            just_reset = self._safety_ramp_just_reset
                            self._safety_ramp_just_reset = False
                            ramp_start = self._safety_ramp_factor
                            if (
                                not paused
                                and (not is_mp3 or track is not None)
                                and ramp_start < 1.0
                                and self._safety_ramp_duration > 0.0
                            ):
                                ramp_end = min(1.0, ramp_start + block_seconds / self._safety_ramp_duration)
                                self._safety_ramp_factor = ramp_end
                            else:
                                ramp_end = ramp_start

                        if is_mp3:
                            if track is not None:
                                frames, output_gain, last_rate = self._render_mp3_block(
                                    track,
                                    block_frames=mp3_block_frames,
                                    fade_frames=mp3_fade_frames,
                                    paused=paused,
                                    target_gain=target_gain,
                                    output_gain=output_gain,
                                    last_rate=last_rate,
                                    stream_sample_rate=stream_sr,
                                )
                            else:
                                frames = np.zeros((mp3_block_frames, 2), dtype="<i2").tobytes()
                                output_gain = 0.0
                        else:
                            frames = render_states_continuous_pcm16(
                                left_state, right_state, phase_state=phase_state,
                                duration_s=MONITOR_BLOCK_SECONDS,
                                sample_rate=stream_sr, preview_gain=target_gain,
                                start_preview_gain=output_gain,
                                start_left_state=prev_left_state,
                                start_right_state=prev_right_state,
                            )
                            prev_left_state = left_state
                            prev_right_state = right_state
                            output_gain = target_gain

                        start_balance = (0.0, 0.0) if (just_reset or ramp_start == 0.0) else output_balance
                        target_balance = (balance[0] * ramp_end, balance[1] * ramp_end)
                        frames = scale_stereo(frames, start_balance, target_balance)
                        output_balance = target_balance
                        frames = self.pressure_control.pcm16(frames)
                        underflowed = stream.write(frames)
                        with self._lock:
                            if generation != self._generation:
                                return
                            if underflowed:
                                self.underflow_count += 1
                            if not paused and not self._paused and (not is_mp3 or track is not None):
                                self._analyser_blocks = (*self._analyser_blocks[-(keep_blocks - 1):], frames)
            except Exception as exc:
                with self._lock:
                    if generation == self._generation:
                        self.last_error = format_output_error(exc)
                        self.armed = False
                        self._analyser_blocks = ()
            finally:
                self._drain_retired_tracks()

        t = Thread(target=worker, name="signal-lab-continuous-monitor", daemon=True)
        with self._lock:
            self._worker = t
        t.start()

    def update_states(self, left: dict, right: dict, transition_seconds: float = 10.0) -> None:
        with self._lock:
            target_left, target_right = dict(left), dict(right)
            if target_left == self._target_left and target_right == self._target_right:
                return
            self._target_left, self._target_right = target_left, target_right
            self._plan = staged_state_plan(
                self._left, self._right, target_left, target_right, transition_seconds
            )

    def set_live_states(self, left: dict, right: dict) -> None:
        """Apply coupled real-time synth states immediately (e.g. Funscript Orchestra at 20 Hz)
        while preserving carrier/AM/FM phase continuity across audio blocks."""
        with self._lock:
            self._left, self._right = dict(left), dict(right)
            self._target_left, self._target_right = dict(left), dict(right)
            self._plan = []

    def set_gain(self, gain: float) -> None:
        with self._lock:
            self._gain = min(MONITOR_MAX_GAIN, max(0.0, float(gain)))

    def set_balance(self, balance: tuple[float, float]) -> None:
        with self._lock:
            self._balance = balance

    def analyser_snapshot(self) -> tuple[bytes, int] | None:
        with self._lock:
            blocks = self._analyser_blocks
            sr = self._active_sample_rate
        return (b"".join(blocks), sr) if blocks else None

    def pause(self) -> None:
        with self._lock:
            self._paused = True
            self._analyser_blocks = ()

    def resume(self) -> None:
        with self._lock:
            if self.armed:
                self._paused = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            source_mode = "mp3" if (self._mp3_mode or self._audio_track is not None) else "synth"
            rem_s = max(0.0, (1.0 - self._safety_ramp_factor) * self._safety_ramp_duration)
            return {
                "pressure_control": self.pressure_control.snapshot(),
                "armed": bool(self.armed),
                "paused": bool(self._paused),
                "audible": bool(self.armed and not self._paused and self._gain > 0),
                "underflow_count": self.underflow_count,
                "gain_percent": round(self._gain * 100.0, 1),
                "source_mode": source_mode,
                "safety_ramp_factor": round(self._safety_ramp_factor, 4),
                "safety_ramp_remaining_s": round(rem_s, 1),
                "audio_position_ms": round(self._audio_track.position_ms, 1) if self._audio_track is not None else None,
                "audio_drift_ms": round(self._audio_last_drift_ms, 1) if self._audio_track is not None else None,
                "audio_rate": round(self._audio_last_rate, 4) if self._audio_track is not None else None,
                "audio_hard_seeks": self._audio_hard_seek_count if self._audio_track is not None else 0,
            }

    def disarm(self) -> None:
        with self._lock:
            self.armed = False
            self._paused = True
            self._generation += 1
            self._plan = []
            self._analyser_blocks = ()
            worker = self._worker
            self._worker = None
        if worker is not None and worker is not current_thread() and worker.is_alive():
            worker.join(timeout=0.6)
        self._drain_retired_tracks()

    def stop(self) -> None:
        self.disarm()
