"""Stereo 44.1 kHz audio track reader (PyAV primary, FFmpeg fallback) with crossfade seek & drift sync."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import RLock
from urllib.parse import urlsplit
from urllib.request import url2pathname

import numpy as np


TARGET_SAMPLE_RATE = 44100
TARGET_CHANNELS = 2
BYTES_PER_FRAME = TARGET_CHANNELS * 2  # stereo int16
CROSSFADE_SECONDS = 0.015
DRIFT_DEADBAND_MS = 20.0
HARD_SEEK_THRESHOLD_MS = 250.0
MAX_DRIFT_RATE_ADJUST = 0.06
DRIFT_PROPORTIONAL_GAIN = 0.5
MIN_PLAYBACK_RATE = 0.25
MAX_PLAYBACK_RATE = 4.0
SEEK_PREROLL_SECONDS = 0.25
AUDIO_EXTENSIONS = (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus")

_FFMPEG_FALLBACK_CANDIDATES = (
    Path(r"C:\AI\ffmpeg8\bin\ffmpeg.exe"),
    Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _try_av():
    try:
        import av
        return av
    except Exception:
        return None


def find_ffmpeg() -> str | None:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in _FFMPEG_FALLBACK_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    return None


def _find_ffprobe(ffmpeg_exe: str) -> str | None:
    sibling = Path(ffmpeg_exe).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if sibling.is_file():
        return str(sibling)
    return shutil.which("ffprobe")


def matching_audio_file(resource: str, extensions: tuple[str, ...] = (".mp3",)) -> Path | None:
    """Find a matching sidecar audio file (default .mp3) next to a video resource."""
    resource = str(resource or "").strip()
    if not resource:
        return None
    if resource.lower().startswith("file:"):
        uri = urlsplit(resource)
        prefix = f"//{uri.netloc}" if uri.netloc.lower() not in ("", "localhost") else ""
        resource = url2pathname(prefix + uri.path)
    path = Path(resource)
    if not path.is_absolute() or not path.name:
        return None
    for ext in extensions:
        candidate = path.with_suffix(ext)
        if candidate.is_file():
            return candidate
    return None


def compute_sync_action(
    track_pos_ms: float,
    target_pos_ms: float,
    base_rate: float = 1.0,
) -> tuple[bool, float, float]:
    """Compute drift control action: (needs_hard_seek, effective_rate, drift_ms)."""
    drift_ms = float(target_pos_ms) - float(track_pos_ms)
    try:
        rate = float(base_rate)
        if not math.isfinite(rate) or rate <= 0:
            rate = 1.0
    except (TypeError, ValueError):
        rate = 1.0
    clamped_base = min(MAX_PLAYBACK_RATE, max(MIN_PLAYBACK_RATE, rate))
    if abs(drift_ms) > HARD_SEEK_THRESHOLD_MS:
        return True, clamped_base, drift_ms
    if abs(drift_ms) <= DRIFT_DEADBAND_MS:
        return False, clamped_base, drift_ms
    adjust = (drift_ms / 1000.0) * DRIFT_PROPORTIONAL_GAIN
    adjust = max(-MAX_DRIFT_RATE_ADJUST, min(MAX_DRIFT_RATE_ADJUST, adjust))
    effective_rate = min(MAX_PLAYBACK_RATE, max(MIN_PLAYBACK_RATE, clamped_base * (1.0 + adjust)))
    return False, effective_rate, drift_ms


def apply_gain_ramp_pcm16(
    samples: np.ndarray,
    start_gain: float,
    end_gain: float,
    *,
    ramp_frames: int | None = None,
) -> bytes:
    """Apply a smooth linear gain ramp across int16 stereo samples (shape N x 2)."""
    n = int(samples.shape[0])
    if n == 0:
        return b""
    start_g = max(0.0, float(start_gain))
    end_g = max(0.0, float(end_gain))
    if start_g == 0.0 and end_g == 0.0:
        return np.zeros((n, TARGET_CHANNELS), dtype="<i2").tobytes()
    data = samples.astype(np.float32, copy=False)
    if start_g == end_g:
        scaled = data * end_g
    else:
        span = n if ramp_frames is None else max(1, min(n, int(ramp_frames)))
        gains = np.empty(n, dtype=np.float32)
        if span == 1:
            gains[0] = end_g
        else:
            gains[:span] = np.linspace(start_g, end_g, span, dtype=np.float32)
        if span < n:
            gains[span:] = end_g
        scaled = data * gains[:, None]
    clipped = np.clip(np.rint(scaled), -32768.0, 32767.0).astype("<i2")
    return clipped.tobytes()


class _PyAvDecoder:
    """In-process streaming decoder using PyAV."""

    backend_name = "pyav"

    def __init__(self, av_mod, path: Path, sample_rate: int) -> None:
        self._av = av_mod
        self.path = path
        self.sample_rate = sample_rate
        self._container = av_mod.open(str(path))
        if not self._container.streams.audio:
            self._container.close()
            raise ValueError(f"No audio stream found in {path.name}")
        self._stream = self._container.streams.audio[0]
        self.source_sample_rate = int(self._stream.rate or sample_rate)
        self.source_channels = int(self._stream.channels or TARGET_CHANNELS)
        self.codec_name = str(getattr(self._stream.codec_context, "name", "") or "audio")
        self.duration_ms = self._probe_duration_ms()
        self._resampler = self._new_resampler()
        self._frame_iter = self._container.decode(audio=0)

    def _new_resampler(self):
        return self._av.AudioResampler(format="s16", layout="stereo", rate=self.sample_rate)

    def _probe_duration_ms(self) -> int:
        if self._stream.duration is not None and self._stream.time_base is not None:
            seconds = float(self._stream.duration * self._stream.time_base)
            if math.isfinite(seconds) and seconds > 0:
                return int(round(seconds * 1000.0))
        if self._container.duration is not None and self._container.duration > 0:
            seconds = float(self._container.duration) / float(self._av.time_base)
            if math.isfinite(seconds) and seconds > 0:
                return int(round(seconds * 1000.0))
        return 0

    def _resample_to_array(self, frame) -> np.ndarray:
        resampled = self._resampler.resample(frame)
        chunks = [
            rf.to_ndarray().reshape(rf.samples, TARGET_CHANNELS)
            for rf in resampled
            if rf.samples > 0
        ]
        if not chunks:
            return np.empty((0, TARGET_CHANNELS), dtype=np.int16)
        return chunks[0] if len(chunks) == 1 else np.concatenate(chunks, axis=0)

    def read_chunk(self) -> tuple[np.ndarray, bool]:
        """Return (samples, eof)."""
        try:
            frame = next(self._frame_iter)
        except StopIteration:
            return self._resample_to_array(None), True
        except Exception:
            return np.empty((0, TARGET_CHANNELS), dtype=np.int16), True
        return self._resample_to_array(frame), False

    def seek_to_frame(self, target_frame: int) -> tuple[np.ndarray, int, bool]:
        """Seek to `target_frame`; return (initial_buf, buf_start_frame, eof)."""
        target_frame = max(0, int(target_frame))
        seek_s = max(0.0, target_frame / self.sample_rate - SEEK_PREROLL_SECONDS)

        for attempt_s in (seek_s, 0.0):
            if self._stream.time_base is not None:
                seek_pts = int(round(attempt_s / float(self._stream.time_base)))
                try:
                    self._container.seek(seek_pts, stream=self._stream, backward=True, any_frame=False)
                except Exception:
                    self._container.seek(0)
            else:
                try:
                    self._container.seek(int(round(attempt_s * float(self._av.time_base))), backward=True)
                except Exception:
                    self._container.seek(0)

            self._resampler = self._new_resampler()
            self._frame_iter = self._container.decode(audio=0)
            buf = np.empty((0, TARGET_CHANNELS), dtype=np.int16)
            buf_start = target_frame
            next_frame = target_frame
            decoded_origin: int | None = None

            while True:
                try:
                    frame = next(self._frame_iter)
                except StopIteration:
                    tail = self._resample_to_array(None)
                    if len(tail) > 0:
                        buf = tail if len(buf) == 0 else np.concatenate((buf, tail), axis=0)
                    return buf, buf_start, True
                if decoded_origin is None:
                    if frame.pts is not None and frame.time_base is not None:
                        decoded_origin = max(0, int(round(float(frame.pts * frame.time_base) * self.sample_rate)))
                    else:
                        decoded_origin = int(round(attempt_s * self.sample_rate))
                    buf_start = decoded_origin
                    next_frame = decoded_origin
                    if attempt_s > 0.0 and decoded_origin > target_frame + 128:
                        break
                chunk = self._resample_to_array(frame)
                if len(chunk) > 0:
                    buf = chunk if len(buf) == 0 else np.concatenate((buf, chunk), axis=0)
                    next_frame += len(chunk)
                if next_frame >= target_frame:
                    drop = max(0, target_frame - buf_start)
                    if drop > 0:
                        if drop < len(buf):
                            buf = buf[drop:]
                            buf_start += drop
                        else:
                            buf = np.empty((0, TARGET_CHANNELS), dtype=np.int16)
                            buf_start = target_frame
                    return buf, buf_start, False
            if attempt_s == 0.0:
                return buf, buf_start, False
        return np.empty((0, TARGET_CHANNELS), dtype=np.int16), target_frame, True

    def close(self) -> None:
        try:
            self._container.close()
        except Exception:
            pass


class _FfmpegDecoder:
    """Zero-dependency streaming fallback decoder using ffmpeg CLI."""

    backend_name = "ffmpeg"

    def __init__(self, ffmpeg_exe: str, path: Path, sample_rate: int) -> None:
        self._ffmpeg = ffmpeg_exe
        self.path = path
        self.sample_rate = sample_rate
        if not path.is_file():
            raise FileNotFoundError(f"Audio file not found: {path}")
        self.source_sample_rate = sample_rate
        self.source_channels = TARGET_CHANNELS
        self.codec_name = path.suffix.lstrip(".").lower() or "audio"
        self.duration_ms = 0
        self._proc: subprocess.Popen | None = None
        self._probe()
        self._spawn(0.0)

    def _probe(self) -> None:
        ffprobe = _find_ffprobe(self._ffmpeg)
        if ffprobe:
            try:
                out = subprocess.run(
                    [
                        ffprobe,
                        "-v", "error",
                        "-select_streams", "a:0",
                        "-show_entries", "stream=codec_name,sample_rate,channels,duration:format=duration",
                        "-of", "json",
                        str(self.path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    creationflags=_NO_WINDOW,
                )
                if out.returncode == 0 and out.stdout.strip():
                    data = json.loads(out.stdout)
                    streams = data.get("streams") or []
                    if not streams:
                        raise ValueError(f"No audio stream found in {self.path.name}")
                    st = streams[0]
                    self.codec_name = str(st.get("codec_name") or self.codec_name)
                    if st.get("sample_rate"):
                        self.source_sample_rate = int(float(st["sample_rate"]))
                    if st.get("channels"):
                        self.source_channels = int(st["channels"])
                    dur_raw = st.get("duration") or (data.get("format") or {}).get("duration")
                    if dur_raw is not None:
                        dur_s = float(dur_raw)
                        if math.isfinite(dur_s) and dur_s > 0:
                            self.duration_ms = int(round(dur_s * 1000.0))
                    return
            except ValueError:
                raise
            except Exception:
                pass
        # Fallback probe via `ffmpeg -i` stderr parsing
        try:
            proc = subprocess.run(
                [self._ffmpeg, "-nostdin", "-hide_banner", "-i", str(self.path)],
                capture_output=True,
                text=True,
                timeout=5.0,
                creationflags=_NO_WINDOW,
            )
            text = proc.stderr or ""
            m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
            if m_dur:
                h, m, s = int(m_dur.group(1)), int(m_dur.group(2)), float(m_dur.group(3))
                self.duration_ms = int(round((h * 3600 + m * 60 + s) * 1000.0))
            m_aud = re.search(r"Audio:\s*([A-Za-z0-9_]+).*?(\d+)\s*Hz", text)
            if m_aud:
                self.codec_name = m_aud.group(1)
                self.source_sample_rate = int(m_aud.group(2))
        except Exception:
            pass

    def _stop_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass

    def _spawn(self, start_seconds: float) -> None:
        self._stop_proc()
        cmd = [self._ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error"]
        if start_seconds > 0.0:
            # Output-accurate seek: fast input seek slightly before target, then exact decode.
            cmd.extend(["-ss", f"{start_seconds:.6f}"])
        cmd.extend([
            "-i", str(self.path),
            "-vn", "-sn", "-dn",
            "-f", "s16le",
            "-acodec", "pcm_s16le",
            "-ac", str(TARGET_CHANNELS),
            "-ar", str(self.sample_rate),
            "pipe:1",
        ])
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )

    def read_chunk(self) -> tuple[np.ndarray, bool]:
        if self._proc is None or self._proc.stdout is None:
            return np.empty((0, TARGET_CHANNELS), dtype=np.int16), True
        raw = self._proc.stdout.read(4096 * BYTES_PER_FRAME)
        if not raw:
            self._stop_proc()
            return np.empty((0, TARGET_CHANNELS), dtype=np.int16), True
        usable = (len(raw) // BYTES_PER_FRAME) * BYTES_PER_FRAME
        if usable == 0:
            return np.empty((0, TARGET_CHANNELS), dtype=np.int16), False
        arr = np.frombuffer(raw[:usable], dtype="<i2").reshape(-1, TARGET_CHANNELS).copy()
        return arr, False

    def seek_to_frame(self, target_frame: int) -> tuple[np.ndarray, int, bool]:
        target_frame = max(0, int(target_frame))
        self._spawn(target_frame / float(self.sample_rate))
        chunk, eof = self.read_chunk()
        return chunk, target_frame, eof

    def close(self) -> None:
        self._stop_proc()


class AudioTrack:
    """Thread-safe streaming stereo 44.1 kHz int16 decoder with crossfade seek & resampling."""

    def __init__(
        self,
        path: str | Path,
        sample_rate: int = TARGET_SAMPLE_RATE,
        *,
        prefer_ffmpeg: bool = False,
    ) -> None:
        self.path = Path(path)
        self.sample_rate = int(sample_rate)
        self._lock = RLock()
        self._closed = False
        self._decoder = self._open_decoder(prefer_ffmpeg=prefer_ffmpeg)
        self.backend_name = self._decoder.backend_name
        self.source_sample_rate = self._decoder.source_sample_rate
        self.source_channels = self._decoder.source_channels
        self.codec_name = self._decoder.codec_name
        self.duration_ms = self._decoder.duration_ms
        self._buf = np.empty((0, TARGET_CHANNELS), dtype=np.int16)
        self._buf_start_frame = 0
        self._next_decoded_frame = 0
        self._cursor_pos = 0.0
        self._eof = False
        self._crossfade_tail: np.ndarray | None = None

    def _open_decoder(self, *, prefer_ffmpeg: bool = False):
        if not prefer_ffmpeg:
            av_mod = _try_av()
            if av_mod is not None:
                return _PyAvDecoder(av_mod, self.path, self.sample_rate)
        ffmpeg_exe = find_ffmpeg()
        if ffmpeg_exe is not None:
            return _FfmpegDecoder(ffmpeg_exe, self.path, self.sample_rate)
        raise RuntimeError(
            "Neither PyAV ('av') nor 'ffmpeg' was found; install PyAV or add ffmpeg to PATH for MP3 playback"
        )

    @property
    def position_ms(self) -> float:
        with self._lock:
            return (self._cursor_pos / self.sample_rate) * 1000.0

    @property
    def eof(self) -> bool:
        with self._lock:
            return self._eof and self._cursor_pos >= (self._buf_start_frame + len(self._buf))

    def info(self) -> dict[str, object]:
        with self._lock:
            return {
                "path": str(self.path),
                "name": self.path.name,
                "backend": self.backend_name,
                "codec": self.codec_name,
                "source_sample_rate": self.source_sample_rate,
                "source_channels": self.source_channels,
                "output_sample_rate": self.sample_rate,
                "duration_ms": self.duration_ms,
                "position_ms": round(self.position_ms, 1),
            }

    def _decode_until(self, required_end_frame: int) -> None:
        while not self._eof and (self._buf_start_frame + len(self._buf)) < required_end_frame:
            chunk, eof = self._decoder.read_chunk()
            if len(chunk) > 0:
                if len(self._buf) == 0:
                    self._buf = chunk
                else:
                    self._buf = np.concatenate((self._buf, chunk), axis=0)
                self._next_decoded_frame += len(chunk)
            if eof:
                self._eof = True
                if self.duration_ms <= 0:
                    self.duration_ms = int(round((self._buf_start_frame + len(self._buf)) * 1000.0 / self.sample_rate))
                break

    def _trim_consumed(self) -> None:
        keep_from = max(self._buf_start_frame, int(math.floor(self._cursor_pos)) - 64)
        drop = keep_from - self._buf_start_frame
        if drop > 4096:
            self._buf = self._buf[drop:]
            self._buf_start_frame = keep_from

    def _read_raw_tail(self, count: int) -> np.ndarray:
        if count <= 0:
            return np.empty((0, TARGET_CHANNELS), dtype=np.float32)
        start = int(math.floor(self._cursor_pos))
        self._decode_until(start + count)
        offset = start - self._buf_start_frame
        if offset < 0 or offset >= len(self._buf):
            return np.zeros((count, TARGET_CHANNELS), dtype=np.float32)
        available = self._buf[offset:offset + count]
        if len(available) == count:
            return available.astype(np.float32, copy=True)
        out = np.zeros((count, TARGET_CHANNELS), dtype=np.float32)
        out[:len(available)] = available
        return out

    def seek_ms(self, target_ms: float, *, crossfade: bool = True) -> None:
        """Seek accurately to `target_ms` with an optional ~15 ms clickless crossfade."""
        with self._lock:
            if self._closed:
                return
            clamped_ms = max(0.0, float(target_ms))
            if self.duration_ms > 0:
                clamped_ms = min(clamped_ms, float(self.duration_ms))
            target_frame = (clamped_ms / 1000.0) * self.sample_rate
            fade_frames = int(round(CROSSFADE_SECONDS * self.sample_rate))

            if crossfade and abs(target_frame - self._cursor_pos) > 1.0:
                self._crossfade_tail = self._read_raw_tail(fade_frames)
            elif not crossfade:
                self._crossfade_tail = None

            buf_end = self._buf_start_frame + len(self._buf)
            if self._buf_start_frame <= target_frame <= buf_end and len(self._buf) > 0:
                self._cursor_pos = target_frame
                if target_frame < buf_end:
                    self._eof = False
                return

            buf, buf_start, eof = self._decoder.seek_to_frame(int(math.floor(target_frame)))
            self._buf = buf
            self._buf_start_frame = buf_start
            self._next_decoded_frame = buf_start + len(buf)
            self._eof = eof
            self._cursor_pos = target_frame

    def read_resampled(self, num_frames: int, rate: float = 1.0) -> np.ndarray:
        """Read `num_frames` stereo int16 samples at `rate`, applying any pending seek crossfade."""
        with self._lock:
            n = int(num_frames)
            if n <= 0 or self._closed:
                return np.empty((0, TARGET_CHANNELS), dtype=np.int16)
            try:
                eff_rate = float(rate)
                if not math.isfinite(eff_rate) or eff_rate <= 0:
                    eff_rate = 1.0
            except (TypeError, ValueError):
                eff_rate = 1.0
            eff_rate = min(MAX_PLAYBACK_RATE, max(MIN_PLAYBACK_RATE, eff_rate))

            end_cursor = self._cursor_pos + n * eff_rate
            required_end_frame = int(math.floor(end_cursor)) + 2
            self._decode_until(required_end_frame)

            out = np.zeros((n, TARGET_CHANNELS), dtype=np.float32)
            buf_len = len(self._buf)
            if buf_len > 0:
                if abs(eff_rate - 1.0) < 1e-6 and abs(self._cursor_pos - round(self._cursor_pos)) < 1e-6:
                    start_idx = int(round(self._cursor_pos)) - self._buf_start_frame
                    if start_idx < buf_len:
                        src_start = max(0, start_idx)
                        dst_start = max(0, -start_idx)
                        copy_len = min(n - dst_start, buf_len - src_start)
                        if copy_len > 0:
                            out[dst_start:dst_start + copy_len] = self._buf[src_start:src_start + copy_len]
                else:
                    src_positions = (self._cursor_pos - self._buf_start_frame) + np.arange(n, dtype=np.float64) * eff_rate
                    idx0 = np.floor(src_positions).astype(np.int64)
                    frac = (src_positions - idx0).astype(np.float32)[:, None]
                    valid0 = (idx0 >= 0) & (idx0 < buf_len)
                    if np.any(valid0):
                        i0 = np.clip(idx0, 0, buf_len - 1)
                        i1 = np.clip(idx0 + 1, 0, buf_len - 1)
                        s0 = self._buf[i0].astype(np.float32)
                        s1 = self._buf[i1].astype(np.float32)
                        interp = s0 * (1.0 - frac) + s1 * frac
                        out[valid0] = interp[valid0]

            if self._crossfade_tail is not None and len(self._crossfade_tail) > 0:
                k = min(n, len(self._crossfade_tail))
                total_fade = max(1, int(round(CROSSFADE_SECONDS * self.sample_rate)))
                done = max(0, total_fade - len(self._crossfade_tail))
                alpha = (np.arange(done, done + k, dtype=np.float32) / float(total_fade))[:, None]
                alpha = np.clip(alpha, 0.0, 1.0)
                out[:k] = self._crossfade_tail[:k] * (1.0 - alpha) + out[:k] * alpha
                if k >= len(self._crossfade_tail):
                    self._crossfade_tail = None
                else:
                    self._crossfade_tail = self._crossfade_tail[k:]

            self._cursor_pos = end_cursor
            self._trim_consumed()
            return np.clip(np.rint(out), -32768.0, 32767.0).astype(np.int16)

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._decoder.close()
                self._buf = np.empty((0, TARGET_CHANNELS), dtype=np.int16)
                self._crossfade_tail = None
