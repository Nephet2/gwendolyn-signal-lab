from __future__ import annotations

import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import time
import unittest

from player.mpc_clock import MediaSnapshot, poll_mpc, poll_vlc
from player.video_clock import (
    PLAYER_DEFAULT_PORTS,
    SYNC_OFFSET_MAX_MS,
    SYNC_OFFSET_MIN_MS,
    Tick,
    VIDEO_PLAYERS,
    VideoClock,
    clamp_sync_offset_ms,
    default_port,
    here_tick,
    project_position_ms,
    snapshot_to_tick,
)


class _FakeVlcServer:
    def __init__(self, password: str, status_payload: dict, playlist_payload: dict | None = None):
        self.password = password
        self.status_payload = status_payload
        self.playlist_payload = playlist_payload or {}
        self.auth_headers: list[str | None] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                auth = self.headers.get("Authorization")
                outer.auth_headers.append(auth)
                expected = "Basic " + base64.b64encode(f":{outer.password}".encode("utf-8")).decode("ascii")
                if auth != expected:
                    self.send_response(401)
                    self.end_headers()
                    return
                if self.path == "/requests/status.json":
                    body = json.dumps(outer.status_payload).encode("utf-8")
                elif self.path == "/requests/playlist.json":
                    body = json.dumps(outer.playlist_payload).encode("utf-8")
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class VideoClockTests(unittest.TestCase):
    def test_unified_player_defaults(self):
        self.assertEqual(VIDEO_PLAYERS, ("MPC-HC", "VLC", "HereSphere", "MFP"))
        self.assertEqual(PLAYER_DEFAULT_PORTS, {"MPC-HC": 13579, "VLC": 8080, "HereSphere": 23554, "MFP": 12355})
        self.assertEqual(default_port("MPC-HC"), 13579)
        self.assertEqual(default_port("VLC"), 8080)
        self.assertEqual(default_port("HereSphere"), 23554)
        self.assertEqual(default_port("MFP"), 12355)

    def test_sync_offset_clamping_and_projection(self):
        self.assertEqual(clamp_sync_offset_ms(-5000), SYNC_OFFSET_MIN_MS)
        self.assertEqual(clamp_sync_offset_ms(5000), SYNC_OFFSET_MAX_MS)
        self.assertEqual(clamp_sync_offset_ms(125.4), 125)
        self.assertEqual(clamp_sync_offset_ms("invalid"), 0)

        t0 = 100.0
        tick = Tick(position_ms=10_000, playing=True, resource="video.mp4", received=t0, rate=1.5)
        # 0.1s elapsed at 1.5x = +150ms, plus +200ms offset = 10350ms
        self.assertEqual(project_position_ms(tick, t0 + 0.1, sync_offset_ms=200), 10_350)
        # Paused tick does not project forward, only applies offset (clamped >= 0)
        paused = Tick(position_ms=100, playing=False, resource="video.mp4", received=t0, rate=1.0)
        self.assertEqual(project_position_ms(paused, t0 + 0.2, sync_offset_ms=-500), 0)

    def test_poll_vlc_auth_subsecond_position_and_playlist_uri(self):
        status = {
            "state": "playing",
            "time": 12,
            "length": 200,
            "position": 0.06225,  # 0.06225 * 200 = 12.45s
            "rate": 1.25,
            "currentplid": 7,
            "information": {"category": {"meta": {"filename": "clip.mp4"}}},
        }
        playlist = {
            "ro": "rw",
            "type": "node",
            "children": [
                {
                    "type": "node",
                    "name": "Playlist",
                    "children": [
                        {"id": "7", "current": "current", "uri": "file:///C:/Videos/Test%20Clip.mp4"}
                    ],
                }
            ],
        }
        with _FakeVlcServer("secret123", status, playlist) as srv:
            snap = poll_vlc("127.0.0.1", srv.port, password="secret123")
            self.assertTrue(snap.connected)
            self.assertEqual(snap.player, "VLC")
            self.assertEqual(snap.state, "playing")
            self.assertAlmostEqual(snap.position_seconds, 12.45, places=3)
            self.assertEqual(snap.position_source, "position_fraction")
            self.assertEqual(snap.duration_seconds, 200.0)
            self.assertEqual(snap.rate, 1.25)
            self.assertTrue(snap.media_path.endswith("Test Clip.mp4"))

            # Wrong password fails cleanly
            bad = poll_vlc("127.0.0.1", srv.port, password="wrong")
            self.assertFalse(bad.connected)
            self.assertIsNotNone(bad.error)

    def test_poll_vlc_falls_back_to_time_when_fraction_inconsistent(self):
        status = {
            "state": "paused",
            "time": 42,
            "length": 100,
            "position": 0.90,  # 90s != 42s -> fallback to time=42
            "rate": 1.0,
            "information": {"category": {"meta": {"title": "Live Stream"}}},
        }
        with _FakeVlcServer("", status, {}) as srv:
            snap = poll_vlc("127.0.0.1", srv.port, password="")
            self.assertTrue(snap.connected)
            self.assertEqual(snap.state, "paused")
            self.assertEqual(snap.position_seconds, 42.0)
            self.assertEqual(snap.position_source, "time")
            tick = snapshot_to_tick(snap)
            self.assertIsNotNone(tick)
            self.assertFalse(tick.playing)
            self.assertEqual(tick.position_ms, 42_000)
            self.assertEqual(tick.resource, "Live Stream")

    def test_video_clock_polls_vlc_end_to_end(self):
        status = {
            "state": "playing",
            "time": 5,
            "length": 100,
            "position": 0.055,
            "rate": 1.0,
            "information": {"category": {"meta": {"title": "Demo.mp4"}}},
        }
        with _FakeVlcServer("pw", status, {}) as srv:
            vc = VideoClock("VLC", "127.0.0.1", srv.port, password="pw", sync_offset_ms=-150)
            try:
                deadline = time.monotonic() + 2.0
                while vc.latest is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertIsNotNone(vc.latest)
                self.assertEqual(vc.latest.position_ms, 5500)
                self.assertTrue(vc.latest.playing)
                eff = vc.effective_position_ms(vc.latest, vc.latest.received)
                self.assertEqual(eff, 5350)
            finally:
                vc.stop.set()

    def test_here_tick_parses_speed(self):
        tick = here_tick({"resource": "C:/v.mp4", "currentTime": 3.5, "playerState": 0, "playbackSpeed": 0.5})
        self.assertIsNotNone(tick)
        self.assertEqual(tick.position_ms, 3500)
        self.assertTrue(tick.playing)
        self.assertEqual(tick.rate, 0.5)


if __name__ == "__main__":
    unittest.main()
