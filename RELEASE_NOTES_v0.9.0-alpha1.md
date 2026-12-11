# Gwendolyn Signal Lab v0.9.0-alpha1

## Highlights
- **Streamlined 5-Tab UI & Music-Player Transport**: Play/Pause, Stop, `-10s`/`+10s` seek, live scrubber, context-sensitive Signal source subpanels, and fixed-width Left (Channel A) / Right (Channel B) level & carrier-frequency meter bars.
- **Funscript Orchestra + Symphony Mixer**:
  - Real-time L0 `.funscript` and live telemetry synthesis with **10 Channel B Harmony styles** (`Velvet Unison`, `Octave Counterpoint`, `Hemiola Weave`, `Shimmer Swell`, `Call & Response`, `Tidal Surge`, `Syncopated Spark`, `Deep Undertow`, `Flutter Cascade`, `Crescendo Lock`).
  - **Pulse Channels — Symphony Mixer** routing `Position (L0)`, `Speed`, `Cadence`, and `Ramp level` with `Invert`, `Mix %`, `Lag (ms)`, and `0–10s` channel damping.
  - **Volume & Response** envelope with rest reduction, reversal window hold, fall/return ramps, curve shapes (`Linear`, `Smooth`, `Exponential`), and `0–3s` lookahead.
- **MultiFunPlayer (MFP) WebSocket Input**: Built-in RFC 6455 WebSocket server (`ws://127.0.0.1:12355/ws`) receiving live `L0` T-code with optional **MFP 3s delay** lookahead buffering, alongside **MPC-HC**, **VLC**, and **HereSphere** clock sync.
- **Semantic Presets & Visual Range Sliders**: Seeded `Smoothest`, `Smooth`, `Normal` (`500–1000 Hz`), `Rough`, and `Roughest` presets with dual-handle min/max sliders, live Channel A position markers, and inline frequency safety guidance.
- **Zero-Pop Vectorized Audio & Safety**: NumPy-vectorized continuous PCM-16 rendering (~36× faster), smooth block-boundary parameter interpolation, `0–100%` Monitor level, and automatic 10-second safety ramp with flashing `Ramping Up` badge on every arm/re-arm.
- **MP3 Playback Mode**: Synchronized stereo MP3 playback with variable-rate drift tracking, seek crossfades, and matching `.funscript` pan support.

## Verification
- `python -m unittest discover -s tests -p "test_*.py" -v`: **80 tests passed (`OK`)**.
