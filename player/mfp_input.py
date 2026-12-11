"""MultiFunPlayer (MFP) local T-code WebSocket receiver for Signal Lab.

Listens on `ws://<host>:<port>/ws` (default 127.0.0.1:12355) for RFC 6455 text
frames containing T-code commands (primarily `L0xxxxIyy`), tracks live L0 position
(0-100), instantaneous velocity, rolling stroke cadence (Hz), and energy (0-1),
and decays velocity smoothly to zero when stationary.
"""
from __future__ import annotations

import base64
import binascii
import collections
from dataclasses import dataclass
import hashlib
import re
import socket
import struct
from threading import Event, Lock, Thread
import time
from typing import Callable


DEFAULT_MFP_PORT = 12355
_TCODE_SCAN_RE = re.compile(r"([A-Za-z][0-9])([0-9]+?)(?:I([0-9]+))?(?=[A-Za-z][0-9]|[\s,;|]|$)")


@dataclass(frozen=True)
class TCodeCommand:
    axis: str
    value: float      # normalized 0.0 .. 1.0
    interval_ms: int = 0


def parse_tcode_message(message: str) -> list[TCodeCommand]:
    """Parse whitespace-separated or concatenated T-code packets (e.g. `L05000I100`)."""
    commands: list[TCodeCommand] = []
    for match in _TCODE_SCAN_RE.finditer(str(message or "").strip()):
        axis, digits, interval = match.groups()
        value = int(digits) / (10 ** len(digits))
        commands.append(
            TCodeCommand(axis.upper(), min(1.0, max(0.0, value)), int(interval or 0))
        )
    return commands


class _WebSocketConn:
    MAX_HEADER = 8192
    MAX_MESSAGE = 65536

    def __init__(self, sock: socket.socket, running: Callable[[], bool], on_alive=lambda: None) -> None:
        self.sock = sock
        self.running = running
        self.buffer = bytearray()
        self.on_alive = on_alive
        self.last_rx = time.monotonic()
        self.last_ping = 0.0

    def _read(self, size: int, deadline: float | None = None) -> bytes:
        while len(self.buffer) < size:
            if not self.running():
                raise EOFError
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("WebSocket handshake timed out")
            try:
                data = self.sock.recv(min(4096, size - len(self.buffer)))
            except socket.timeout:
                now = time.monotonic()
                if now - self.last_rx > 30.0:
                    raise TimeoutError("WebSocket heartbeat lost")
                if now - self.last_ping > 5.0:
                    try:
                        self._send_control(9, b"sl")
                    except OSError as exc:
                        raise EOFError from exc
                    self.last_ping = now
                continue
            if not data:
                raise EOFError
            self.last_rx = time.monotonic()
            self.on_alive()
            self.buffer.extend(data)
        out = bytes(self.buffer[:size])
        del self.buffer[:size]
        return out

    def handshake(self) -> bool:
        deadline = time.monotonic() + 3.0
        header = bytearray()
        try:
            while not header.endswith(b"\r\n\r\n"):
                if len(header) >= self.MAX_HEADER:
                    raise ValueError("Header too large")
                header.extend(self._read(1, deadline))
            lines = header.decode("ascii").split("\r\n")
            method, raw_path, version = lines[0].split()
            clean_path = raw_path.split("?", 1)[0].rstrip("/") or "/"
            if method != "GET" or clean_path not in ("/", "/ws", "/tcode") or version != "HTTP/1.1":
                raise ValueError(f"Unsupported WebSocket endpoint: {raw_path}")
            fields: dict[str, str] = {}
            for line in lines[1:]:
                if line:
                    name, value = line.split(":", 1)
                    name = name.strip().lower()
                    if name in fields:
                        raise ValueError("Duplicate header")
                    fields[name] = value.strip()
            if (
                fields.get("upgrade", "").lower() != "websocket"
                or "upgrade" not in fields.get("connection", "").lower().replace(" ", "").split(",")
                or fields.get("sec-websocket-version") != "13"
                or not fields.get("host")
            ):
                raise ValueError("Invalid upgrade")
            key = fields.get("sec-websocket-key", "")
            if len(base64.b64decode(key, validate=True)) != 16:
                raise ValueError("Invalid key")
        except (ValueError, UnicodeError, binascii.Error, TimeoutError):
            try:
                self.sock.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            return False
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        )
        self.sock.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
        )
        return True

    def _send_control(self, opcode: int, payload: bytes) -> None:
        self.sock.sendall(bytes((0x80 | opcode, len(payload))) + payload)

    def _close(self, code: int) -> None:
        try:
            self._send_control(8, struct.pack("!H", code))
        except OSError:
            pass

    def receive(self, on_text: Callable[[str], None]) -> None:
        message = bytearray()
        fragmented = False
        while self.running():
            first, second = self._read(2)
            final, opcode = bool(first & 0x80), first & 0x0F
            length = second & 0x7F
            control = opcode >= 8
            if first & 0x70 or not second & 0x80 or opcode not in (0, 1, 2, 8, 9, 10):
                self._close(1002)
                return
            if control and (not final or length > 125):
                self._close(1002)
                return
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
                if length < 126:
                    self._close(1002)
                    return
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
                if length < 65536 or length >> 63:
                    self._close(1002)
                    return
            if length > self.MAX_MESSAGE or (not control and len(message) + length > self.MAX_MESSAGE):
                self._close(1009)
                return
            mask = self._read(4)
            payload = bytes(value ^ mask[i % 4] for i, value in enumerate(self._read(length)))
            if opcode == 8:
                self._send_control(8, payload[:2] if len(payload) >= 2 else b"")
                return
            if opcode == 9:
                self._send_control(10, payload)
                continue
            if opcode == 10:
                self.last_rx = time.monotonic()
                continue
            if (opcode == 0 and not fragmented) or (opcode in (1, 2) and fragmented):
                self._close(1002)
                return
            message.extend(payload)
            if final:
                try:
                    text = message.decode("utf-8")
                except UnicodeError:
                    self._close(1007)
                    return
                on_text(text)
                message.clear()
                fragmented = False
            else:
                fragmented = True


@dataclass(frozen=True)
class MfpSnapshot:
    connected: bool
    active: bool
    position: float       # 0 .. 100
    velocity_pts_s: float
    stroke_hz: float
    energy: float         # 0 .. 1
    packet_count: int
    lookahead_energy: float = 0.0


class MfpReceiver:
    """Thread-safe local WebSocket listener for MultiFunPlayer T-code `L0` input."""

    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_MFP_PORT, on_log: Callable[[str], None] | None = None) -> None:
        self.host = str(host or "127.0.0.1")
        self.port = int(port)
        self.on_log = on_log
        self.stop = Event()
        self.error: str = ""
        self._lock = Lock()
        self._connected = False
        self._first_rx_logged = False
        self._last_rx = 0.0
        self._last_move = 0.0
        self._pos = 50.0
        self._vel = 0.0
        self._packet_count = 0
        self._samples: collections.deque[tuple[float, float]] = collections.deque(maxlen=64)
        self._server_sock: socket.socket | None = None
        self._ready = Event()
        self._thread = Thread(target=self._serve, name="signal-lab-mfp-ws", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.5)

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}/ws"

    def close(self) -> None:
        self.stop.set()
        with self._lock:
            srv = self._server_sock
            self._server_sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        if self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def _emit(self, msg: str) -> None:
        if callable(self.on_log):
            try:
                self.on_log(msg)
            except Exception:
                pass

    def feed_text(self, text: str, now: float | None = None) -> bool:
        """Process one incoming T-code packet. Returns True if `L0` was updated."""
        cmds = parse_tcode_message(text)
        if not cmds:
            return False
        ts = time.monotonic() if now is None else float(now)
        updated_l0 = False
        first_rx = False
        with self._lock:
            self._last_rx = ts
            self._packet_count += 1
            if not self._first_rx_logged:
                self._first_rx_logged = True
                first_rx = True
            for cmd in cmds:
                if cmd.axis != "L0":
                    continue
                new_pos = cmd.value * 100.0
                moved = abs(new_pos - self._pos) >= 0.05
                dt = ts - self._last_move if self._last_move > 0 else (cmd.interval_ms / 1000.0 if cmd.interval_ms > 0 else 0.05)
                dt = max(0.01, min(1.0, dt))
                vel = (new_pos - self._pos) / dt
                self._pos = new_pos
                self._vel = max(-600.0, min(600.0, vel))
                if moved or (ts - self._last_move) <= 0.45:
                    self._last_move = ts
                self._samples.append((ts, new_pos))
                updated_l0 = True
        if first_rx:
            self._emit(f"MFP WEBSOCKET first T-code packet received: {text.strip()[:80]!r}")
        return updated_l0

    @staticmethod
    def _window_metrics(pts: list[tuple[float, float]], decay: float) -> tuple[float, float]:
        if len(pts) < 2 or decay <= 0.0:
            return 0.0, 0.0
        span_s = max(0.15, pts[-1][0] - pts[0][0])
        travel = 0.0
        reversals = 0
        prev_dir = 0
        for i in range(len(pts) - 1):
            dp = pts[i + 1][1] - pts[i][1]
            travel += abs(dp)
            if abs(dp) >= 3.0:
                d = 1 if dp > 0 else -1
                if prev_dir and d != prev_dir:
                    reversals += 1
                prev_dir = d
        mean_speed = travel / span_s
        travel_hz = mean_speed / 160.0
        rev_hz = (reversals * 0.5) / span_s if reversals > 0 else 0.0
        stroke_hz = (max(travel_hz, rev_hz) if rev_hz > 0 else travel_hz) * decay
        energy = min(1.0, max(0.0, mean_speed / 280.0)) * decay
        return stroke_hz, energy

    def snapshot(self, *, reverse: bool = False, lookahead_s: float = 0.0, now: float | None = None) -> MfpSnapshot:
        ts = time.monotonic() if now is None else float(now)
        delay = max(0.0, min(3.5, float(lookahead_s)))
        with self._lock:
            connected = bool(self._connected)
            last_move = self._last_move
            pos = self._pos
            vel = self._vel
            packets = self._packet_count
            # Keep up to 5.0s of samples so 0-3s lookahead buffers cleanly
            while self._samples and ts - self._samples[0][0] > 5.0:
                self._samples.popleft()
            pts = list(self._samples)

        age_move = ts - last_move if last_move > 0 else 999.0
        # Stop promptly (~0.5s) when MFP stops sending L0 motion, and immediately if disconnected.
        active = bool(connected and packets > 0 and age_move <= 0.50)
        if age_move > 0.25:
            # Smoothly decay velocity/energy to zero when MFP holds position
            decay = max(0.0, 1.0 - (age_move - 0.25) / 0.35)
            vel *= decay
        else:
            decay = 1.0

        eval_ts = ts - delay
        if delay > 0.05 and len(pts) >= 2:
            # Sample delayed playback position at eval_ts
            if eval_ts <= pts[0][0]:
                pos = pts[0][1]
                vel = 0.0
            else:
                for i in range(len(pts) - 1):
                    t0, p0 = pts[i]
                    t1, p1 = pts[i + 1]
                    if t0 <= eval_ts <= t1:
                        dt = max(1e-4, t1 - t0)
                        frac = (eval_ts - t0) / dt
                        pos = p0 + (p1 - p0) * frac
                        vel = (p1 - p0) / dt
                        break
            now_pts = [p for p in pts if eval_ts - 1.6 <= p[0] <= eval_ts]
            ahead_pts = [p for p in pts if p[0] >= eval_ts]
            stroke_hz, energy = self._window_metrics(now_pts, decay)
            _, lookahead_energy = self._window_metrics(ahead_pts, decay)
            lookahead_energy = max(energy, lookahead_energy)
        else:
            now_pts = [p for p in pts if ts - p[0] <= 1.6]
            stroke_hz, energy = self._window_metrics(now_pts, decay)
            lookahead_energy = energy

        if reverse:
            pos = 100.0 - pos
            vel = -vel

        return MfpSnapshot(
            connected=connected,
            active=active,
            position=round(pos, 2),
            velocity_pts_s=round(vel, 1),
            stroke_hz=round(stroke_hz, 3),
            energy=round(energy, 4),
            packet_count=packets,
            lookahead_energy=round(lookahead_energy, 4),
        )

    def _serve(self) -> None:
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen(2)
            srv.settimeout(0.3)
            with self._lock:
                self._server_sock = srv
        except OSError as exc:
            self.error = f"MFP port {self.port} unavailable ({exc})"
            self._ready.set()
            return
        self._ready.set()

        try:
            while not self.stop.is_set():
                try:
                    conn, _addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                conn.settimeout(0.5)
                ws = _WebSocketConn(conn, lambda: not self.stop.is_set(), on_alive=lambda: None)
                try:
                    if not ws.handshake():
                        self._emit("MFP WEBSOCKET rejected non-matching handshake")
                        continue
                    with self._lock:
                        self._connected = True
                    self._emit(f"MFP WEBSOCKET client connected on {self.url}")
                    ws.receive(lambda msg: self.feed_text(msg))
                except (OSError, TimeoutError, EOFError) as exc:
                    self._emit(f"MFP WEBSOCKET client closed ({exc.__class__.__name__})")
                finally:
                    with self._lock:
                        self._connected = False
                    try:
                        conn.close()
                    except OSError:
                        pass
        finally:
            try:
                srv.close()
            except OSError:
                pass
