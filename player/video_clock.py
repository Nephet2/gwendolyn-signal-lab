"""Read-only playback clocks (MPC-HC, VLC, HereSphere) for Signal Lab."""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import socket
import struct
import time
from threading import Event, Thread

from .mpc_clock import MediaSnapshot, poll_mpc, poll_vlc


VIDEO_PLAYERS = ("MPC-HC", "VLC", "HereSphere", "MFP")
PLAYER_DEFAULT_PORTS = {
    "MPC-HC": 13579,
    "VLC": 8080,
    "HereSphere": 23554,
    "MFP": 12355,
}
SYNC_OFFSET_MIN_MS = -1000
SYNC_OFFSET_MAX_MS = 1000


def default_port(player: str) -> int:
    return PLAYER_DEFAULT_PORTS.get(player, 13579)


def clamp_sync_offset_ms(offset_ms: int | float) -> int:
    try:
        value = int(round(float(offset_ms)))
    except (TypeError, ValueError):
        return 0
    return max(SYNC_OFFSET_MIN_MS, min(SYNC_OFFSET_MAX_MS, value))


@dataclass(frozen=True)
class Tick:
    position_ms: int
    playing: bool
    resource: str
    received: float
    rate: float = 1.0


def here_tick(data) -> Tick | None:
    if not isinstance(data, dict):
        raise ValueError("Expected a timestamp object")
    resource = data.get("resource") or data.get("path")
    position, state = data.get("currentTime"), data.get("playerState")
    if not isinstance(resource, str) or not resource.strip():
        return None
    if type(position) not in (int, float) or not math.isfinite(position) or position < 0 or type(state) is not int:
        return None
    rate = data.get("playbackSpeed", 1.0)
    if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0:
        rate = 1.0
    return Tick(round(position * 1000), state == 0, resource, time.monotonic(), float(rate))


def snapshot_to_tick(state: MediaSnapshot, received: float | None = None) -> Tick | None:
    if not state.connected or state.state not in ("playing", "paused"):
        return None
    if state.position_seconds is None or not math.isfinite(state.position_seconds) or state.position_seconds < 0:
        return None
    resource = (state.media_path or state.title or "").strip()
    if not resource:
        return None
    rate = state.rate if math.isfinite(state.rate) and state.rate > 0 else 1.0
    return Tick(
        round(state.position_seconds * 1000),
        state.state == "playing",
        resource,
        time.monotonic() if received is None else received,
        float(rate),
    )


def project_position_ms(tick: Tick, now: float, sync_offset_ms: int = 0) -> int:
    """Project a clock tick forward to `now` and apply clamped sync offset."""
    elapsed = min(0.25, max(0.0, now - tick.received)) if tick.playing else 0.0
    projected = tick.position_ms + round(elapsed * tick.rate * 1000.0) + clamp_sync_offset_ms(sync_offset_ms)
    return max(0, projected)


class VideoClock:
    def __init__(
        self,
        player: str,
        host: str,
        port: int,
        password: str = "",
        sync_offset_ms: int = 0,
    ) -> None:
        self.player = player
        self.host = host
        self.port = int(port)
        self.password = str(password or "")
        self.sync_offset_ms = clamp_sync_offset_ms(sync_offset_ms)
        self.latest: Tick | None = None
        self.last_error: str | None = None
        self.stop = Event()
        Thread(target=self.run, daemon=True, name="signal-lab-video-clock").start()

    def set_sync_offset_ms(self, offset_ms: int | float) -> int:
        self.sync_offset_ms = clamp_sync_offset_ms(offset_ms)
        return self.sync_offset_ms

    def effective_position_ms(self, tick: Tick, now: float | None = None) -> int:
        return project_position_ms(tick, time.monotonic() if now is None else now, self.sync_offset_ms)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                if self.player == "MPC-HC":
                    state = poll_mpc(self.host, self.port)
                    self.last_error = state.error if not state.connected else None
                    self.latest = snapshot_to_tick(state)
                elif self.player == "VLC":
                    state = poll_vlc(self.host, self.port, self.password)
                    self.last_error = state.error if not state.connected else None
                    self.latest = snapshot_to_tick(state)
                else:
                    self.last_error = None
                    self.read_heresphere()
            except (OSError, ValueError, UnicodeError, OverflowError) as exc:
                self.last_error = str(exc)
                self.latest = None
            interval = 0.10 if self.player in ("MPC-HC", "VLC") else 0.5
            self.stop.wait(interval)

    def read_heresphere(self) -> None:
        with socket.create_connection((self.host, self.port), timeout=0.75) as sock:
            sock.settimeout(0.25)
            pending = bytearray()
            next_ping = time.monotonic()
            while not self.stop.is_set():
                now = time.monotonic()
                if now >= next_ping:
                    sock.sendall(bytes(4))
                    next_ping = now + 1
                try:
                    block = sock.recv(8192)
                except socket.timeout:
                    continue
                if not block:
                    break
                pending.extend(block)
                while len(pending) >= 4:
                    length = struct.unpack_from("<i", pending)[0]
                    if not 0 <= length <= 65536:
                        raise ValueError("Invalid HereSphere timestamp length")
                    if len(pending) < 4 + length:
                        break
                    if length:
                        self.latest = here_tick(json.loads(bytes(pending[4:4 + length])))
                    del pending[:4 + length]
            self.latest = None
