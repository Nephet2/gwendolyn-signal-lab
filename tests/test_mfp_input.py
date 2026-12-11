from __future__ import annotations

import base64
import hashlib
import os
import socket
import struct
import time
import unittest

from player.funscript_orchestra import FunscriptOrchestra
from player.mfp_input import MfpReceiver, parse_tcode_message
from player.presets import SignalPreset
from player.video_clock import VIDEO_PLAYERS, default_port


def _send_ws_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    n = len(payload)
    if n < 126:
        header = bytes((0x81, 0x80 | n))
    else:
        header = struct.pack("!BBH", 0x81, 0x80 | 126, n)
    sock.sendall(header + mask + masked)


class MfpInputTests(unittest.TestCase):
    def test_tcode_parser_and_default_port(self):
        self.assertIn("MFP", VIDEO_PLAYERS)
        self.assertEqual(default_port("MFP"), 12355)
        cmds = parse_tcode_message("L07500I100 R12500")
        self.assertEqual(len(cmds), 2)
        self.assertEqual(cmds[0].axis, "L0")
        self.assertAlmostEqual(cmds[0].value, 0.75, places=4)
        self.assertEqual(cmds[0].interval_ms, 100)
        # Concatenated commands also accepted
        cmds2 = parse_tcode_message("L05000L17500")
        self.assertEqual([(c.axis, round(c.value, 2)) for c in cmds2], [("L0", 0.5), ("L1", 0.75)])

    def test_live_websocket_drives_mfp_snapshot_and_orchestra(self):
        # Pick ephemeral port for test isolation
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()

        rx = MfpReceiver("127.0.0.1", port)
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            expected_accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")

            cli = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            try:
                req = (
                    f"GET /ws HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                cli.sendall(req)
                resp = cli.recv(2048).decode("ascii")
                self.assertIn("101 Switching Protocols", resp)
                self.assertIn(expected_accept, resp)

                # Send live L0 stroke sequence
                for idx, val in enumerate((1000, 3500, 6500, 9000, 6000, 2500)):
                    _send_ws_text(cli, f"L0{val:04d}I50")
                    time.sleep(0.03)

                deadline = time.monotonic() + 1.0
                snap = rx.snapshot()
                while snap.packet_count < 6 and time.monotonic() < deadline:
                    time.sleep(0.02)
                    snap = rx.snapshot()

                self.assertTrue(snap.connected)
                self.assertTrue(snap.active)
                self.assertAlmostEqual(snap.position, 25.0, places=1)
                self.assertGreater(snap.stroke_hz, 0.2)
                self.assertGreater(snap.energy, 0.05)

                # Reverse flag flips L0 cleanly
                snap_rev = rx.snapshot(reverse=True)
                self.assertAlmostEqual(snap_rev.position, 75.0, places=1)

                # Feed directly into FunscriptOrchestra.evaluate_live
                orch = FunscriptOrchestra("hemiola_weave")
                frame = orch.evaluate_live(
                    pos=snap.position,
                    vel=snap.velocity_pts_s,
                    stroke_hz=snap.stroke_hz,
                    energy=snap.energy,
                    preset=SignalPreset(),
                )
                self.assertGreater(frame.right["freq"], frame.left["freq"])
                ratio = frame.right["amFreq"] / frame.left["amFreq"]
                self.assertTrue(abs(ratio - 1.5) < 0.05 or abs(ratio - (2.0 / 3.0)) < 0.05, f"Unexpected ratio {ratio}")

                # Stopping MFP motion deactivates within ~0.55s and a stationary keepalive does not re-trigger output
                time.sleep(0.55)
                self.assertFalse(rx.snapshot().active)
                _send_ws_text(cli, "L02500I50")
                time.sleep(0.05)
                self.assertFalse(rx.snapshot().active)
            finally:
                cli.close()
        finally:
            rx.close()

    def test_signal_lab_ui_mfp_selection_and_fixed_state_cards(self):
        import tkinter as tk
        from player.signal_lab import SignalLab

        try:
            app = SignalLab()
            app.withdraw()
        except tk.TclError:
            self.skipTest("No Tk display available")
        try:
            app.video_source.set("MFP")
            app._video_defaults()
            self.assertEqual(app.video_port.get(), "12355")
            # Fixed width label prevents horizontal judder across values
            self.assertEqual(int(app.left_state.cget("width")), 44)
            self.assertEqual(int(app.right_state.cget("width")), 44)

            # Verify _update_balance() & _update_position() with MFP active and orchestra pan off/on
            from player.mfp_input import MfpReceiver
            rx = MfpReceiver(port=0)
            try:
                app.mfp_receiver = rx
                rx._connected = True
                rx.feed_text("L01000I50")
                time.sleep(0.02)
                rx.feed_text("L09000I50")
                app.texture_mode.set("Funscript Orchestra")
                app.orchestra_apply_balance.set(False)
                app._update_balance()
                app._update_position(set_scale=False)
                self.assertIn("Carrier", app.left_state.cget("text"))
                self.assertIn("Carrier", app.right_state.cget("text"))
                app.orchestra_apply_balance.set(True)
                app._update_balance()
                self.assertIn("MFP L0", app.balance_label.cget("text"))
            finally:
                app.mfp_receiver = None
                rx.close()
        finally:
            app.destroy()

    def test_continuous_state_interpolation_is_clickless(self):
        import io
        import struct
        import wave
        from player.synth import render_states_continuous

        s0 = {
            "active": True,
            "volume": 20.0,
            "freq": 500.0,
            "amType": "sine",
            "amFreq": 2.0,
            "amDepth": 10.0,
            "secondaryAmType": "none",
            "secondaryAmFreq": 0.0,
            "secondaryAmDepth": 0.0,
            "fmType": "none",
            "fmFreq": 0.0,
            "fmDepth": 0.0,
        }
        s1 = {
            "active": True,
            "volume": 85.0,
            "freq": 1200.0,
            "amType": "sine",
            "amFreq": 6.0,
            "amDepth": 60.0,
            "secondaryAmType": "sine",
            "secondaryAmFreq": 0.5,
            "secondaryAmDepth": 20.0,
            "fmType": "sine",
            "fmFreq": 1.5,
            "fmDepth": 30.0,
        }
        phase_state: dict[str, dict[str, float]] = {}
        b0 = render_states_continuous(
            s0, s0, phase_state=phase_state, duration_s=0.05, sample_rate=44100, preview_gain=0.1
        )
        b1 = render_states_continuous(
            s1, s1, phase_state=phase_state, duration_s=0.05, sample_rate=44100, preview_gain=0.1,
            start_left_state=s0, start_right_state=s0,
        )
        with wave.open(io.BytesIO(b0), "rb") as w0, wave.open(io.BytesIO(b1), "rb") as w1:
            f0 = struct.unpack(f"<{w0.getnframes() * 2}h", w0.readframes(w0.getnframes()))
            f1 = struct.unpack(f"<{w1.getnframes() * 2}h", w1.readframes(w1.getnframes()))
        # Last left sample of block 0 vs first left sample of block 1 must be smooth (no step jump)
        boundary_delta = abs(f1[0] - f0[-2])
        self.assertLess(boundary_delta, 400, f"Boundary discontinuity too large: {boundary_delta}")

    def test_mfp_lookahead_delays_position_and_reports_future_energy(self):
        from player.mfp_input import MfpReceiver

        rx = MfpReceiver(port=0)
        try:
            rx._connected = True
            # Stationary for first 2.5s at L0=20%, then fast strokes in the 2.5s..4.0s lookahead window
            t = 10.0
            for i in range(10):
                rx.feed_text("L02000I100", now=t + i * 0.2)
            t_fast = 12.2
            for i in range(8):
                val = "9000" if i % 2 == 0 else "1000"
                rx.feed_text(f"L0{val}I100", now=t_fast + i * 0.15)
            snap = rx.snapshot(lookahead_s=2.0, now=13.25)
            self.assertTrue(snap.active)
            # Delayed position (~11.25s) is still in the 20% section, while lookahead_energy sees the upcoming strokes
            self.assertAlmostEqual(snap.position, 20.0, delta=2.0)
            self.assertGreater(snap.lookahead_energy, snap.energy)
        finally:
            rx.close()


if __name__ == "__main__":
    unittest.main()
