from __future__ import annotations

import csv
import json
import math
import os
from pathlib import Path
from queue import Empty
import random
import sys
import time
import tkinter as tk
from dataclasses import replace
from tkinter import filedialog, messagebox, ttk

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from player.audio_devices import AudioDeviceLatch
from player.audio_monitor import HeadphoneMonitor, MEDIA_SAFETY_RAMP_SECONDS
from player.crossover_editor import CrossoverEditor, preset as crossover_preset, validate_pair
from player.director_bridge import BRIDGE_HOST, BRIDGE_PORT, DirectorBridge
from player.funscript_balance import BALANCE_CURVES, BalanceCurve, gains, matching_funscript
from player.funscript_orchestra import (
    DEFAULT_STYLE_KEY,
    FunscriptOrchestra,
    ORCHESTRA_STYLES,
    VOLUME_CURVE_SHAPES,
    VolumeResponseConfig,
    resolve_style,
)
from player.mfp_input import MfpReceiver
from player.mini_analyser import MiniAnalyser
from player.motion_comparison import MotionComparison
from player.mp3_track import AUDIO_EXTENSIONS, AudioTrack, matching_audio_file
from player.perceptual import analyse_pair, semantic_state
from player.presets import NUMERIC_FIELDS, PresetStore, SignalPreset
from player.range_slider import RangeSlider
from player.symphony import MixerChannelConfig, VolumeResponseSettings, default_mixer_channels
from player.symphony_ui import SymphonyPanel
from player.reference_rotation import ReferenceRotation
from player.session_model import SignalSession, discover_sessions, load_session, state_at
from player.spatial_curves_math import evaluate
from player.synth import render_session, render_states
from player.texture_modes import (
    FIELDS,
    LEVEL_BAND_PERCENT,
    MODES,
    Levels,
    banded_level,
    clamp_offset,
    freq_to_color,
    intensity_offset,
    manual_state,
    texture_only,
)
from player.video_clock import (
    SYNC_OFFSET_MAX_MS,
    SYNC_OFFSET_MIN_MS,
    VIDEO_PLAYERS,
    VideoClock,
    clamp_sync_offset_ms,
    default_port,
)


ROOT = Path(__file__).resolve().parents[1]
OUTPUT_SETTINGS = ROOT / "output_settings.json"


def load_output_settings(path=None):
    try:
        data = json.loads((path or OUTPUT_SETTINGS).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def saved_level(settings, key, default, maximum):
    value = settings.get(key)
    if type(value) not in (int, float) or not math.isfinite(value):
        return default
    return min(maximum, max(0.0, value))


REFERENCE_ROOT = Path(os.environ.get("SIGNAL_LAB_REFERENCE_ROOT", ROOT / "reference-sessions"))
PREVIEW_ROOT = ROOT / "previews"
COMMISSIONING_ROOT = ROOT / "commissioning-results"
REFERENCE_PARAMETERS = {
    "Carrier": ("freq", "Hz", None),
    "AM rate": ("amFreq", "Hz", "amType"),
    "AM depth": ("amDepth", "%", "amType"),
    "Secondary AM rate": ("secondaryAmFreq", "Hz", "secondaryAmType"),
    "Secondary AM depth": ("secondaryAmDepth", "%", "secondaryAmType"),
    "FM rate": ("fmFreq", "Hz", "fmType"),
    "FM depth": ("fmDepth", "Hz", "fmType"),
    "Authored volume": ("volume", "%", None),
    "Authored ramp target": ("rampTarget", "%", None),
    "Authored ramp rate": ("rampRate", "%/s", None),
}
REFERENCE_COLORS = (
    "#70d3ff", "#ffc17a", "#f59ab5", "#a3e894", "#c3a6ff",
    "#ffe47c", "#69e5d7", "#ff947d", "#b5c7ff", "#d5e2ed",
)
TEXTURE_SLIDER_FIELDS = {
    "texture": ("freq", "fmType", "fmDepth", "fmFreq"),
    "vibration_rate": ("amFreq",),
    "vibration_depth": ("amType", "amDepth"),
    "secondary_rate": ("secondaryAmFreq", "fmFreq"),
    "secondary_depth": ("secondaryAmType", "secondaryAmDepth"),
    "modulation": ("fmType", "fmDepth", "fmFreq"),
}


def reference_value(state, key):
    value = state.get(key) if state else None
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


# Phase is preserved across heart-tempo changes, so a two-block interpolation
# gives immediate feedback without the former commissioning delay.
HEART_TEMPO_RESPONSE_SECONDS = 0.2


def clock(ms: int) -> str:
    seconds = max(0, int(ms) // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def apply_heart_tempo(
    left: dict,
    right: dict,
    heart: dict,
    *,
    enabled: bool,
    preset: SignalPreset,
    target: str = "both",
) -> tuple[dict, dict]:
    """Return headphone copies with only primary AM tempo overridden."""
    adjusted = (dict(left), dict(right))
    if not enabled or not heart.get("fresh"):
        return adjusted
    if target not in {"left", "right", "both"}:
        raise ValueError("heart tempo target must be left, right or both")
    target_hz = float(heart["target_cpm"]) / 60.0
    target_hz = min(preset.am_rate_max_hz, max(preset.am_rate_min_hz, target_hz))
    indexes = (0, 1) if target == "both" else ((0,) if target == "left" else (1,))
    for index in indexes:
        adjusted[index]["amFreq"] = round(target_hz, 4)
    return adjusted


class ScrollableTab(ttk.Frame):
    """Vertically scrollable container for card-based notebook tabs."""

    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.body = ttk.Frame(self.canvas, padding=(10, 8, 10, 10))
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self._window_id = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", self._on_body_configure)
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _on_body_configure(self, _event=None) -> None:
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        self.canvas.itemconfigure(self._window_id, width=event.width)

    def _on_mousewheel(self, event) -> None:
        bbox = self.canvas.bbox("all")
        if not bbox or (bbox[3] - bbox[1]) <= self.canvas.winfo_height():
            return
        delta = -1 if event.delta > 0 else 1
        self.canvas.yview_scroll(delta * 3, "units")

    def _bind_wheel(self, _event=None) -> None:
        self.canvas.bind_all("<MouseWheel>", self._on_mousewheel)

    def _unbind_wheel(self, _event=None) -> None:
        self.canvas.unbind_all("<MouseWheel>")


class SignalLab(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        # Keep title prefix compatible with Session Desk window_layout.py ("gwendolyn signal lab").
        self.title("Gwendolyn Signal Lab · Reference Director")
        self.geometry("1120x720")
        self.minsize(940, 620)
        self.session: SignalSession | None = None
        self.position_ms = 0
        self.playing = False
        self.director_display_active = False
        self.last_tick = time.monotonic()
        self.paths = discover_sessions(REFERENCE_ROOT)
        self.preset_store = PresetStore()
        self.device_latch = AudioDeviceLatch()
        self.headphone_monitor = HeadphoneMonitor()
        output = load_output_settings()
        self.output_settings_job = None
        self.close_request = os.environ.get("SIGNAL_LAB_CLOSE_FILE")

        # Balance & crossover state
        self.balance_curve = None
        self.balance_name = ""
        shape = output.get("crossover")
        self.balance_interpolation = tk.StringVar(value="Linear")
        self.motion_comparison_window = None
        self.balance_shape = tk.StringVar(
            value=shape if shape in (*BALANCE_CURVES, "Custom") else "Equal power"
        )
        try:
            self.custom_crossover = validate_pair(output.get("custom_crossover"))
        except ValueError:
            self.custom_crossover = crossover_preset("Equal power")
        self.crossover_editor = None
        self.balance_auto_resource = None
        self.balance_notice = "No balance funscript"

        # Video clock state
        self.video_clock: VideoClock | None = None
        self.mfp_receiver: MfpReceiver | None = None
        self.video_resource = None
        self.follow_video_enabled = tk.BooleanVar(value=False)
        saved_player = output.get("video_source")
        self._initial_video_player = saved_player if saved_player in VIDEO_PLAYERS else "MPC-HC"
        self._initial_video_host = str(output.get("video_host") or "127.0.0.1")
        try:
            saved_port = int(output.get("video_port"))
            if not 1 <= saved_port <= 65535:
                raise ValueError
            self._initial_video_port = str(saved_port)
        except (TypeError, ValueError):
            self._initial_video_port = str(default_port(self._initial_video_player))
        self.video_sync_offset_ms = tk.IntVar(
            value=clamp_sync_offset_ms(output.get("video_sync_offset_ms", 0))
        )
        self.video_password = tk.StringVar(value="")

        # Signal source & MP3 file state
        self.texture_mode = tk.StringVar(value="Reference JSON")
        self.mp3_track: AudioTrack | None = None
        self.mp3_auto_resource: str | None = None
        self.mp3_notice = "No MP3 file loaded"
        self.auto_load_mp3 = tk.BooleanVar(value=bool(output.get("auto_load_mp3", True)))
        self.mp3_apply_balance = tk.BooleanVar(value=bool(output.get("mp3_apply_balance", True)))

        # Synth texture & levels state
        self.manual_pair = (manual_state(), manual_state())
        self.levels = Levels(
            left_trim=saved_level(output, "left_trim", 100, 100),
            right_trim=saved_level(output, "right_trim", 100, 100),
        )
        self.calibration = tk.BooleanVar(value=False)
        self.calibration_ended = False
        self.reference_receipt = None
        self.trim_save_status = (
            "Restored" if "left_trim" in output and "right_trim" in output else "Default"
        )
        self.director_texture = None
        self.director_texture_request_id = None
        self.reference_lanes = {}
        self.reference_rotation = ReferenceRotation(
            Path(os.environ.get("SIGNAL_LAB_REFERENCE_ROOT", REFERENCE_ROOT))
        )
        self.rotate_references = tk.BooleanVar(value=False)
        # Gwendolyn level band: off until the operator ticks it for this run.
        self.level_band = tk.BooleanVar(value=False)
        self.level_band_left = tk.BooleanVar(value=bool(output.get("level_band_left", True)))
        self.level_band_right = tk.BooleanVar(value=bool(output.get("level_band_right", True)))
        self.level_offsets = [0.0, 0.0]
        self.level_request_id = None
        self.last_intensity = None
        self.level_anchor = None
        self.level_hold = False
        self._pressure_fault_seen = False
        self.monitor_gain = tk.DoubleVar(value=saved_level(output, "monitor_gain", 10, 100))
        self._safety_note_highlight_until = 0.0
        self._last_live_states: tuple[dict, dict] | None = None
        self.gwendolyn_heart_tempo = tk.BooleanVar(value=bool(output.get("gwendolyn_heart_tempo", True)))
        self.heart_tempo_enabled = tk.BooleanVar(value=False)
        self.heart_tempo_target = tk.StringVar(value="right")
        self.heart_tempo_ratio_override: float | None = None
        self.commissioning_condition: tuple[str, float | None] | None = None
        self.commissioning_order: list[tuple[str, float | None]] = []
        self.commissioning_index = -1
        self.commissioning_rows: list[dict] = []
        self.commissioning_window: tk.Toplevel | None = None
        self.monitor_error_seen = ""
        self.control_vars: dict[str, tk.DoubleVar] = {}
        self.right_control_vars: dict[str, tk.DoubleVar] = {}
        self.texture_scales = []
        self.manual_slider_snapshot = None
        self.bridge: DirectorBridge | None = None
        self.orchestra = FunscriptOrchestra(str(output.get("orchestra_style") or DEFAULT_STYLE_KEY))
        self.orchestra.symphony.mixer_enabled = bool(output.get("symphony_mixer_enabled", False))
        if isinstance(output.get("symphony_volume"), dict):
            self.orchestra.symphony.volume = VolumeResponseSettings.from_dict(output["symphony_volume"])
        if isinstance(output.get("symphony_channels"), dict):
            defaults = default_mixer_channels()
            self.orchestra.symphony.channels = {
                k: MixerChannelConfig.from_dict(output["symphony_channels"].get(k), base)
                for k, base in defaults.items()
            }
        self.symphony_panel: SymphonyPanel | None = None
        self.orchestra_style = tk.StringVar(value=self.orchestra.style.label)
        self.orchestra_apply_balance = tk.BooleanVar(value=bool(output.get("orchestra_apply_balance", False)))
        self.json_apply_balance = tk.BooleanVar(value=bool(output.get("json_apply_balance", True)))
        self.reverse_funscript = tk.BooleanVar(value=bool(output.get("reverse_funscript", False)))
        self.vol_curve_enabled = tk.BooleanVar(value=bool(output.get("vol_curve_enabled", True)))
        self.vol_curve_shape = tk.StringVar(value=str(output.get("vol_curve_shape") or "Smooth"))
        self.vol_curve_floor = tk.DoubleVar(value=float(output.get("vol_curve_floor", 15.0)))
        self.vol_curve_ceiling = tk.DoubleVar(value=float(output.get("vol_curve_ceiling", 100.0)))
        self.vol_curve_lookahead = tk.DoubleVar(value=float(output.get("vol_curve_lookahead", 2.0)))
        self.mfp_lookahead_enabled = tk.BooleanVar(value=bool(output.get("mfp_lookahead_enabled", False)))
        self.preset_range_sliders: dict[str, RangeSlider] = {}
        self.orchestra_last_frame = None

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bridge_status.configure(text="Standalone balance trial", foreground="#176b32")
        self._update_director_badge()
        self.after(50, self._tick)
        self.after(40, self._poll_director)
        if self.paths:
            self.session_box.current(0)
            self._load_selected()
        if os.environ.get("SIGNAL_LAB_CONNECT_DIRECTOR") == "1":
            self.texture_mode.set("Gwendolyn")
            self._change_texture_mode()

    def _build(self) -> None:
        style = ttk.Style(self)
        style.configure("Header.TLabel", font=("Segoe UI", 14, "bold"))
        style.configure("Status.TLabel", font=("Segoe UI", 9, "bold"))
        style.configure("Badge.TLabel", font=("Segoe UI", 9, "bold"), padding=(6, 2))
        style.configure("Muted.TLabel", foreground="#5f6c77")
        style.configure("Card.TLabelframe.Label", font=("Segoe UI", 9, "bold"))
        # Vector-style clear active-tab highlight
        style.configure("TNotebook.Tab", padding=(12, 5), font=("Segoe UI", 9))
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#1f6f8b"), ("!selected", "#e7ecf0")],
            foreground=[("selected", "#10202b"), ("!selected", "#4c5c68")],
            font=[("selected", ("Segoe UI", 9, "bold")), ("!selected", ("Segoe UI", 9))],
        )

        # =====================================================================
        # PERSISTENT TOP HEADER + TRANSPORT / SAFETY STRIP (always visible)
        # =====================================================================
        strip = ttk.Frame(self, padding=(12, 8, 12, 6))
        strip.pack(fill="x")

        header_row = ttk.Frame(strip)
        header_row.pack(fill="x")
        ttk.Label(header_row, text="Signal Lab", style="Header.TLabel").pack(side="left", padx=(0, 12))
        self.monitor_button = ttk.Button(
            header_row, text="Arm monitor", command=self._toggle_monitor
        )
        self.monitor_button.pack(side="right")
        self.ramp_badge = ttk.Label(header_row, text="", font=("Segoe UI", 9, "bold"), foreground="#d96b00")
        self.ramp_badge.pack(side="right", padx=(0, 10))

        badge_row = ttk.Frame(strip, padding=(0, 4, 0, 0))
        badge_row.pack(fill="x")
        self.monitor_banner = ttk.Label(
            badge_row,
            text=f"Monitor {self.monitor_gain.get():.0f}% · DISARMED",
            foreground="#a02b2b",
            style="Badge.TLabel",
            width=26,
            anchor="w",
        )
        self.monitor_banner.pack(side="left", padx=(0, 10))

        self.clock_badge = ttk.Label(
            badge_row, text="Clock: Internal", foreground="#36536b", style="Badge.TLabel", width=22, anchor="w"
        )
        self.clock_badge.pack(side="left", padx=(0, 10))

        self.director_badge = ttk.Label(
            badge_row, text="Director: Standalone", foreground="#176b32", style="Badge.TLabel", width=22, anchor="w"
        )
        self.director_badge.pack(side="left", padx=(0, 8))

        transport = ttk.Frame(strip, padding=(0, 6, 0, 2))
        transport.pack(fill="x")
        self.play_button = ttk.Button(transport, text="Play", command=self._toggle, width=12)
        self.play_button.pack(side="left")
        ttk.Button(transport, text="Stop", command=self._stop, width=6).pack(side="left", padx=(4, 4))
        self.seek_back_button = ttk.Button(transport, text="-10s", command=lambda: self._seek_by(-10), width=5)
        self.seek_back_button.pack(side="left", padx=(0, 3))
        self.seek_fwd_button = ttk.Button(transport, text="+10s", command=lambda: self._seek_by(10), width=5)
        self.seek_fwd_button.pack(side="left", padx=(0, 6))
        self.position_label = ttk.Label(transport, text="00:00 / 00:00", width=15, style="Status.TLabel")
        self.position_label.pack(side="left", padx=(4, 8))
        self.scrub = ttk.Scale(transport, from_=0, to=1, command=self._scrubbed)
        self.scrub.pack(side="left", fill="x", expand=True)

        self.setup_status = ttk.Label(strip, text="", style="Status.TLabel", foreground="#36536b")
        self.setup_status.pack(fill="x", pady=(2, 0))

        ttk.Separator(self, orient="horizontal").pack(fill="x", padx=10, pady=(0, 4))

        # =====================================================================
        # 5 CLEAN TABS (scrollable card frames + direct MiniAnalyser)
        # =====================================================================
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        session_tab = ScrollableTab(self.notebook)
        balance_tab = ScrollableTab(self.notebook)
        self.analyser_tab = MiniAnalyser(self.notebook, self.headphone_monitor)
        manual_tab = ScrollableTab(self.notebook)
        director_tab = ScrollableTab(self.notebook)

        self.notebook.add(session_tab, text="Session & Output")
        self.notebook.add(balance_tab, text="Balance & Motion")
        self.notebook.add(self.analyser_tab, text="Analyser")
        self.notebook.add(manual_tab, text="Manual & Presets")
        self.notebook.add(director_tab, text="Director, Sensors & Logs")

        self._build_session_tab(session_tab.body)
        self._build_balance_tab(balance_tab.body)
        self._build_manual_tab(manual_tab.body)
        self._build_director_tab(director_tab.body)

        self._apply_preset_start_controls()
        self.manual_pair = self._semantic_pair()
        self._refresh_video_fields_state()
        self._refresh_mp3_label()
        self._refresh_source_panel()
        self._update_balance()

    # -------------------------------------------------------------------------
    # TAB 1: Session & Output
    # -------------------------------------------------------------------------
    def _build_session_tab(self, parent: ttk.Frame) -> None:
        # Card 1: Audio Output & Safety
        out_card = ttk.LabelFrame(parent, text="Audio output & safety", style="Card.TLabelframe", padding=10)
        out_card.pack(fill="x", pady=(0, 8))

        device_row = ttk.Frame(out_card)
        device_row.pack(fill="x", pady=(0, 2))
        ttk.Label(device_row, text="Signal output", style="Status.TLabel", width=13).pack(side="left")
        ttk.Button(device_row, text="Confirm device", command=self._latch_device).pack(side="right", padx=(6, 0))
        ttk.Button(device_row, text="Refresh", command=self._refresh_devices).pack(side="right", padx=(6, 0))
        self.device_box = ttk.Combobox(device_row, state="readonly", width=28)
        self.device_box.pack(side="left", padx=(4, 0), fill="x", expand=True)
        self.device_box.bind("<<ComboboxSelected>>", self._output_selection_changed)

        device_status_row = ttk.Frame(out_card)
        device_status_row.pack(fill="x", pady=(0, 6))
        ttk.Label(device_status_row, text="", width=13).pack(side="left")
        self.device_status = ttk.Label(device_status_row, text="", foreground="#8b3a3a")
        self.device_status.pack(side="left", padx=(4, 0))
        self._refresh_devices()

        monitor_row = ttk.Frame(out_card)
        monitor_row.pack(fill="x", pady=(0, 6))
        ttk.Label(monitor_row, text="Monitor level", style="Status.TLabel", width=13).pack(side="left")
        self.monitor_scale = ttk.Scale(
            monitor_row,
            from_=0,
            to=100,
            variable=self.monitor_gain,
            command=self._monitor_gain_changed,
            length=220,
        )
        self.monitor_scale.pack(side="left", padx=(4, 8))
        self.monitor_gain_label = ttk.Label(monitor_row, text=f"{self.monitor_gain.get():.0f}%", width=5)
        self.monitor_gain_label.pack(side="left")
        ttk.Label(
            monitor_row,
            text="0–100% — changes are smoothed, but ensure your output device's volume is lowered when adjusting",
            style="Muted.TLabel",
            wraplength=480,
        ).pack(side="left", padx=6)

        trim_row = ttk.Frame(out_card)
        trim_row.pack(fill="x")
        ttk.Label(trim_row, text="Channel trims", style="Status.TLabel", width=13).pack(side="left")
        self.trim_labels = {}
        for lane in ("left", "right"):
            ttk.Label(trim_row, text={"left": "Left (A)", "right": "Right (B)"}[lane]).pack(
                side="left", padx=(4, 0)
            )
            scale = ttk.Scale(trim_row, from_=0, to=100, length=120)
            scale.set(getattr(self.levels, f"{lane}_trim"))
            scale.pack(side="left", padx=4)
            label = ttk.Label(trim_row, text=f"{scale.get():.0f}%", width=4)
            label.pack(side="left")
            self.trim_labels[lane] = label
            scale.configure(command=lambda value, lane=lane: self._output_trim_changed(lane, value))
        self.calibration_button = ttk.Checkbutton(
            trim_row,
            text="Calibrate before session",
            variable=self.calibration,
            command=self._calibration_changed,
        )
        self.calibration_button.pack(side="left", padx=(8, 6))
        self.trim_status = ttk.Label(trim_row, text=self.trim_save_status, style="Muted.TLabel")
        self.trim_status.pack(side="left")
        ttk.Label(
            out_card,
            text="Choose an audio device and click Confirm device. Monitor level controls Windows output (0–100%); Channel trims balance Left (A) and Right (B). Every Arm / Re-arm ramps smoothly over 10 seconds.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(6, 0))

        # Card 2: Context-Sensitive Signal Source
        src_card = ttk.LabelFrame(parent, text="Signal source", style="Card.TLabelframe", padding=10)
        src_card.pack(fill="x", pady=(0, 8))

        mode_row = ttk.Frame(src_card)
        mode_row.pack(fill="x", pady=(0, 4))
        ttk.Label(mode_row, text="Source mode", style="Status.TLabel", width=13).pack(side="left")
        self.source_selector = ttk.Combobox(
            mode_row, textvariable=self.texture_mode, values=MODES, width=20, state="readonly"
        )
        self.source_selector.pack(side="left", padx=(4, 8))
        self.source_selector.bind("<<ComboboxSelected>>", self._change_texture_mode)
        self.texture_status = ttk.Label(mode_row, text="")
        self.texture_status.pack(side="left", padx=6)

        self.source_subpanel_host = ttk.Frame(src_card)
        self.source_subpanel_host.pack(fill="x", pady=(4, 0))
        self.source_panels: dict[str, ttk.Frame] = {}

        # Subpanel: Manual
        p_manual = ttk.Frame(self.source_subpanel_host)
        ttk.Label(p_manual, text="Manual", width=13).pack(side="left")
        ttk.Button(p_manual, text="Open Manual & Presets", command=lambda: self.notebook.select(3)).pack(side="left", padx=(4, 8))
        ttk.Button(p_manual, text="Numeric editor…", command=self._edit_texture).pack(side="left", padx=(0, 8))
        ttk.Label(p_manual, text="Adjust Channel A & B directly in Manual & Presets.", style="Muted.TLabel").pack(side="left")
        self.source_panels["Manual"] = p_manual

        # Subpanel: Reference JSON / Funscript + JSON (shared JSON selector + optional balance controls)
        p_json = ttk.Frame(self.source_subpanel_host)
        json_row = ttk.Frame(p_json)
        json_row.pack(fill="x", pady=(0, 4))
        ttk.Label(json_row, text="Texture JSON", width=13).pack(side="left")
        ttk.Button(json_row, text="Reload JSON", command=self._load_selected).pack(side="right", padx=(6, 0))
        ttk.Button(json_row, text="Open JSON…", command=self._open_json).pack(side="right", padx=(6, 0))
        self.session_box = ttk.Combobox(
            json_row, state="readonly", width=34, values=[p.stem for p in self.paths]
        )
        self.session_box.pack(side="left", padx=(4, 0), fill="x", expand=True)
        self.session_box.bind("<<ComboboxSelected>>", lambda _e: self._load_selected())

        self.json_funscript_row = ttk.Frame(p_json)
        ttk.Label(self.json_funscript_row, text="Balance script", width=13).pack(side="left")
        ttk.Button(self.json_funscript_row, text="Open .funscript…", command=self._open_balance).pack(side="left", padx=(4, 6))
        ttk.Button(self.json_funscript_row, text="Clear", command=self._clear_balance).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            self.json_funscript_row,
            text="Reverse funscript",
            variable=self.reverse_funscript,
            command=self._reverse_funscript_changed,
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            self.json_funscript_row,
            text="Apply L/R balance pan",
            variable=self.json_apply_balance,
            command=self._orchestra_balance_option_changed,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(self.json_funscript_row, text="Crossover tab", command=lambda: self.notebook.select(1)).pack(side="left")
        self.source_panels["Reference JSON"] = p_json
        self.source_panels["Funscript + JSON"] = p_json

        # Subpanel: Funscript Orchestra
        p_orch = ttk.Frame(self.source_subpanel_host)
        orch_row = ttk.Frame(p_orch)
        orch_row.pack(fill="x")
        ttk.Label(orch_row, text="Funscript", width=13).pack(side="left")
        ttk.Button(orch_row, text="Open .funscript…", command=self._open_balance).pack(side="left", padx=(4, 8))
        ttk.Checkbutton(
            orch_row,
            text="Reverse funscript",
            variable=self.reverse_funscript,
            command=self._reverse_funscript_changed,
        ).pack(side="left", padx=(0, 10))
        ttk.Label(orch_row, text="Lookahead (s)").pack(side="left")
        ttk.Spinbox(
            orch_row,
            from_=0.0,
            to=3.0,
            increment=0.5,
            format="%.1f",
            textvariable=self.vol_curve_lookahead,
            width=5,
            command=self._volume_curve_changed,
        ).pack(side="left", padx=(4, 8))
        ttk.Checkbutton(
            orch_row,
            text="MFP 3s delay",
            variable=self.mfp_lookahead_enabled,
            command=self._volume_curve_changed,
        ).pack(side="left")

        orch_info_row = ttk.Frame(p_orch)
        orch_info_row.pack(fill="x", pady=(4, 0))
        self.orch_summary_label = ttk.Label(orch_info_row, text="", style="Status.TLabel")
        self.orch_summary_label.pack(side="left")
        ttk.Button(
            orch_info_row,
            text="Adjust in Manual & Presets…",
            command=lambda: self.notebook.select(3),
        ).pack(side="right")
        self.source_panels["Funscript Orchestra"] = p_orch
        ttk.Label(
            p_orch,
            text="Active Preset, Symphony Mix, and Ch B Harmony are configured in Manual & Presets. Lookahead (s) anticipates upcoming strokes (enable MFP 3s delay when MultiFunPlayer sends L0 3s early).",
            style="Muted.TLabel",
            wraplength=900,
        ).pack(anchor="w", pady=(3, 0))

        # Subpanel: MP3 File
        p_mp3 = ttk.Frame(self.source_subpanel_host)
        mp3_row = ttk.Frame(p_mp3)
        mp3_row.pack(fill="x", pady=(0, 2))
        ttk.Label(mp3_row, text="MP3 / Audio file", width=13).pack(side="left")
        ttk.Button(mp3_row, text="Open MP3…", command=self._open_mp3).pack(side="left", padx=(4, 6))
        ttk.Button(mp3_row, text="Clear MP3", command=self._clear_mp3).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            mp3_row,
            text="Auto-load matching .mp3",
            variable=self.auto_load_mp3,
            command=self._schedule_output_save,
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            mp3_row,
            text="Apply balance funscript",
            variable=self.mp3_apply_balance,
            command=self._mp3_balance_option_changed,
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            mp3_row,
            text="Reverse funscript",
            variable=self.reverse_funscript,
            command=self._reverse_funscript_changed,
        ).pack(side="left")
        mp3_info_row = ttk.Frame(p_mp3)
        mp3_info_row.pack(fill="x")
        ttk.Label(mp3_info_row, text="", width=13).pack(side="left")
        self.mp3_file_label = ttk.Label(mp3_info_row, text=self.mp3_notice, style="Muted.TLabel")
        self.mp3_file_label.pack(side="left", padx=(4, 0), fill="x", expand=True)
        self.source_panels["MP3 File"] = p_mp3

        # Subpanel: Gwendolyn
        p_gwen = ttk.Frame(self.source_subpanel_host)
        ttk.Label(p_gwen, text="Director", width=13).pack(side="left")
        ttk.Checkbutton(
            p_gwen,
            text=f"Gwendolyn level ±{LEVEL_BAND_PERCENT:g}%",
            variable=self.level_band,
            command=self._level_band_changed,
        ).pack(side="left", padx=(4, 10))
        ttk.Button(p_gwen, text="Director & Sensors tab", command=lambda: self.notebook.select(4)).pack(side="left", padx=(0, 8))
        ttk.Label(p_gwen, text="Autonomous Director controls Channel A & B.", style="Muted.TLabel").pack(side="left")
        self.source_panels["Gwendolyn"] = p_gwen

        # Card 3: Video Clock Sync (MPC-HC / VLC / HereSphere + Sync offset ms)
        sync_card = ttk.LabelFrame(parent, text="Video clock sync", style="Card.TLabelframe", padding=10)
        sync_card.pack(fill="x", pady=(0, 8))

        sync_row1 = ttk.Frame(sync_card)
        sync_row1.pack(fill="x", pady=(0, 6))
        ttk.Label(sync_row1, text="Player", style="Status.TLabel", width=13).pack(side="left")
        self.video_source = ttk.Combobox(
            sync_row1, state="readonly", values=VIDEO_PLAYERS, width=11
        )
        self.video_source.set(self._initial_video_player)
        self.video_source.pack(side="left", padx=(4, 6))
        self.video_source.bind("<<ComboboxSelected>>", self._video_defaults)

        ttk.Label(sync_row1, text="Host").pack(side="left", padx=(2, 2))
        self.video_host = ttk.Entry(sync_row1, width=13)
        self.video_host.insert(0, self._initial_video_host)
        self.video_host.pack(side="left", padx=(0, 6))
        self.video_host.bind("<Return>", self._reconnect_video_if_enabled)

        ttk.Label(sync_row1, text="Port").pack(side="left", padx=(2, 2))
        self.video_port = ttk.Entry(sync_row1, width=6)
        self.video_port.insert(0, self._initial_video_port)
        self.video_port.pack(side="left", padx=(0, 8))
        self.video_port.bind("<Return>", self._reconnect_video_if_enabled)

        self.video_password_label = ttk.Label(sync_row1, text="VLC password")
        self.video_password_label.pack(side="left", padx=(2, 2))
        self.video_password_entry = ttk.Entry(
            sync_row1, textvariable=self.video_password, width=10, show="•"
        )
        self.video_password_entry.pack(side="left", padx=(0, 8))
        self.video_password_entry.bind("<Return>", self._reconnect_video_if_enabled)

        self.follow_video_check = ttk.Checkbutton(
            sync_row1,
            text="Follow video",
            variable=self.follow_video_enabled,
            command=self._follow_video_toggled,
        )
        self.follow_video_check.pack(side="left", padx=(2, 0))

        sync_row2 = ttk.Frame(sync_card)
        sync_row2.pack(fill="x")
        ttk.Label(sync_row2, text="Sync offset (ms)", width=13).pack(side="left")
        self.sync_offset_spin = ttk.Spinbox(
            sync_row2,
            from_=SYNC_OFFSET_MIN_MS,
            to=SYNC_OFFSET_MAX_MS,
            increment=10,
            textvariable=self.video_sync_offset_ms,
            width=8,
            command=self._sync_offset_changed,
        )
        self.sync_offset_spin.pack(side="left", padx=(4, 6))
        self.sync_offset_spin.bind("<Return>", lambda _e: self._sync_offset_changed())
        self.sync_offset_spin.bind("<FocusOut>", lambda _e: self._sync_offset_changed())
        ttk.Button(sync_row2, text="0 ms", width=5, command=self._reset_sync_offset).pack(
            side="left", padx=(0, 10)
        )
        self.video_status = ttk.Label(sync_row2, text="Internal clock", style="Status.TLabel")
        self.video_status.pack(side="left", padx=4)
        ttk.Label(
            sync_card,
            text="Follow video locks Signal Lab to MPC-HC, VLC, HereSphere, or MultiFunPlayer WebSocket (ws://host:12355/ws). Sync offset shifts timing in milliseconds.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(6, 0))

        # Card 4: Live Channel A / Channel B Cards + Level/Frequency Meters
        states_card = ttk.LabelFrame(parent, text="Live signal output", style="Card.TLabelframe", padding=8)
        states_card.pack(fill="x", pady=(0, 4))
        self.states_frame = ttk.Frame(states_card)
        self.states_frame.pack(fill="x")
        self.states_frame.columnconfigure(0, weight=1, uniform="live_lanes")
        self.states_frame.columnconfigure(1, weight=1, uniform="live_lanes")
        self.left_meter = None
        self.right_meter = None
        self.left_state, self.left_meter = self._state_panel(self.states_frame, "Left — Channel A", column=0)
        self.right_state, self.right_meter = self._state_panel(self.states_frame, "Right — Channel B", column=1)
        ttk.Label(
            states_card,
            text="Bar height shows channel volume (%); bar colour tracks carrier frequency (blue = low, green/amber = mid, red = high).",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(4, 0))

    # -------------------------------------------------------------------------
    # TAB 2: Balance & Motion (+ Reference JSON Traces card)
    # -------------------------------------------------------------------------
    def _build_balance_tab(self, parent: ttk.Frame) -> None:
        bal_card = ttk.LabelFrame(
            parent, text="Funscript stereo balance & crossover", style="Card.TLabelframe", padding=10
        )
        bal_card.pack(fill="x", pady=(0, 10))

        balance_row = ttk.Frame(bal_card)
        balance_row.pack(fill="x", pady=(0, 6))
        ttk.Button(balance_row, text="Open balance script…", command=self._open_balance).pack(side="left")
        ttk.Button(balance_row, text="Clear script", command=self._clear_balance).pack(side="left", padx=6)
        crossover = ttk.Combobox(
            balance_row,
            textvariable=self.balance_shape,
            values=(*BALANCE_CURVES, "Custom"),
            state="readonly",
            width=16,
        )
        crossover.pack(side="left")
        crossover.bind("<<ComboboxSelected>>", self._crossover_selected)
        ttk.Button(balance_row, text="Edit crossover…", command=self._edit_crossover).pack(
            side="left", padx=5
        )
        ttk.Label(balance_row, text="Motion").pack(side="left", padx=(8, 0))
        interpolation = ttk.Combobox(
            balance_row,
            textvariable=self.balance_interpolation,
            values=("Linear", "Gradient"),
            state="readonly",
            width=10,
        )
        interpolation.pack(side="left", padx=5)
        interpolation.bind("<<ComboboxSelected>>", self._change_balance_interpolation)
        ttk.Button(balance_row, text="Compare motion", command=self._show_motion_comparison).pack(
            side="left"
        )

        self.balance_label = ttk.Label(bal_card, wraplength=960)
        self.balance_label.pack(fill="x", pady=(0, 4))
        ttk.Label(
            bal_card,
            text="Load a .funscript to pan intensity between Left (A) and Right (B) via the crossover curve, or drive Funscript Orchestra. Gradient motion interpolates smoothly between points.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(0, 4))

        balance_view_row = ttk.Frame(bal_card)
        balance_view_row.pack(fill="x", pady=(0, 4))
        self.balance_view = tk.StringVar(value="Channel gains")
        view_box = ttk.Combobox(
            balance_view_row,
            textvariable=self.balance_view,
            values=("Channel gains", "Funscript position"),
            width=18,
            state="readonly",
        )
        view_box.pack(side="left")
        view_box.bind("<<ComboboxSelected>>", lambda _e: self._draw_balance())
        self.balance_legend = ttk.Label(balance_view_row, text="Green: Left (A)    Orange: Right (B)")
        self.balance_legend.pack(side="left", padx=8)

        # Taller preview canvas for clear visual inspection of crossover curves.
        self.balance_canvas = tk.Canvas(bal_card, height=150, background="#111a21", highlightthickness=0)
        self.balance_canvas.pack(fill="x", pady=(2, 2))
        self.balance_canvas.bind("<Configure>", lambda _e: self._draw_balance())

        # Reference JSON Traces Card
        trace_card = ttk.LabelFrame(
            parent, text="Reference JSON parameter traces", style="Card.TLabelframe", padding=10
        )
        trace_card.pack(fill="x", pady=(0, 6))

        self.meta = ttk.Label(trace_card, text="No Reference JSON loaded")
        self.meta.pack(fill="x", pady=(0, 6))

        reference_row = ttk.Frame(trace_card)
        reference_row.pack(fill="x", pady=(0, 4))
        ttk.Label(
            reference_row, text="Each parameter has its own vertical scale (click timeline to seek):"
        ).grid(row=0, column=0, columnspan=5, sticky="w")
        self.reference_selected = {}
        for index, name in enumerate(REFERENCE_PARAMETERS):
            checked = tk.BooleanVar(value=name == "Carrier")
            self.reference_selected[name] = checked
            ttk.Checkbutton(
                reference_row, text=name, variable=checked, command=self._draw_timeline
            ).grid(row=1 + index // 5, column=index % 5, sticky="w", padx=(0, 12))
        self.reference_readout = ttk.Label(reference_row, justify="left", wraplength=960)
        self.reference_readout.grid(row=3, column=0, columnspan=5, sticky="w", pady=(4, 0))

        self.canvas = tk.Canvas(trace_card, background="#10151b", height=270, highlightthickness=0)
        self.canvas.pack(fill="x", pady=(4, 0))
        self.canvas.bind("<Configure>", lambda _e: self._draw_timeline())
        self.canvas.bind("<Button-1>", self._seek_canvas)

    # -------------------------------------------------------------------------
    # TAB 4: Manual & Presets
    # -------------------------------------------------------------------------
    def _build_manual_tab(self, parent: ttk.Frame) -> None:
        self.symphony_panel = SymphonyPanel(self.orchestra.symphony, on_change=self._symphony_changed)
        self.symphony_panel.mount_volume_card(parent)

        preset_card = ttk.LabelFrame(
            parent, text="Signal preset (operator-owned envelope)", style="Card.TLabelframe", padding=10
        )
        preset_card.pack(fill="x", pady=(0, 8))

        preset_row = ttk.Frame(preset_card)
        preset_row.pack(fill="x")
        ttk.Label(preset_row, text="Signal preset:", style="Status.TLabel").pack(side="left")
        self.preset_box = ttk.Combobox(
            preset_row, state="readonly", width=30, values=self.preset_store.names()
        )
        self.preset_box.set(self.preset_store.active().name)
        self.preset_box.pack(side="left", padx=6)
        self.preset_box.bind("<<ComboboxSelected>>", lambda _e: self._select_preset())
        ttk.Button(preset_row, text="Edit / Save As", command=self._edit_preset).pack(side="left")
        self.preset_summary = ttk.Label(preset_row, text="")
        self.preset_summary.pack(side="left", padx=10)
        self._update_preset_summary()

        ttk.Label(
            preset_card,
            text="Semantic presets (Smoothest, Smooth, Normal, Rough, Roughest) define safe bounds and preferred Orchestra style for Manual, Orchestra, and Gwendolyn. Drag blue handles to adjust limits; the orange marker shows real-time Channel A output.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(4, 2))

        range_box = ttk.Frame(preset_card)
        range_box.pack(fill="x", pady=(8, 0))
        active_preset = self.preset_store.active()
        range_specs = [
            ("freq", "Carrier frequency *", 100.0, max(3000.0, active_preset.frequency_max_hz), active_preset.frequency_min_hz, active_preset.frequency_max_hz, 10.0, "Hz", 0),
            ("vol", "Volume envelope", 0.0, 100.0, active_preset.volume_min, active_preset.volume_max, 1.0, "%", 0),
            ("am_rate", "AM pulse rate", 0.0, max(20.0, active_preset.am_rate_max_hz), active_preset.am_rate_min_hz, active_preset.am_rate_max_hz, 0.1, "Hz", 1),
            ("am_depth", "AM pulse depth", 0.0, 100.0, active_preset.am_depth_min_percent, active_preset.am_depth_max_percent, 1.0, "%", 0),
            ("fm_depth", "FM shimmer depth", 0.0, 100.0, active_preset.fm_depth_min_percent, active_preset.fm_depth_max_percent, 1.0, "%", 0),
        ]
        for key, lbl, lo_lim, hi_lim, lo, hi, step, unit, dec in range_specs:
            slider = RangeSlider(
                range_box,
                label=lbl,
                min_limit=lo_lim,
                max_limit=hi_lim,
                low=lo,
                high=hi,
                step=step,
                unit=unit,
                decimals=dec,
                on_change=(self._trigger_safety_note_highlight if key == "freq" else None),
                on_commit=lambda a, b, k=key: self._preset_slider_commit(k, a, b),
            )
            slider.pack(fill="x", pady=1)
            self.preset_range_sliders[key] = slider

        self.safety_note_label = ttk.Label(
            preset_card,
            text=(
                "* Frequency safety limits: Continuous 500–1000 Hz | Pulse-based 500–2000 Hz+. "
                "Low frequencies (<500 Hz) can cause electrochemical burn marks depending on electrode size/placement; "
                "high frequencies can cause thermal burns (reduced in lower-duty pulse modes). "
                "For 312/2B these limits have no safety implications (~100 Hz works best)."
            ),
            style="Muted.TLabel",
            wraplength=920,
            justify="left",
        )
        self.safety_note_label.pack(anchor="w", pady=(8, 0))

        self.symphony_panel.mount_mixer_and_harmony(
            parent,
            orchestra_style_var=self.orchestra_style,
            orchestra_styles=[s.label for s in ORCHESTRA_STYLES],
            on_style_change=self._orchestra_style_changed,
        )
        self._sync_orch_summary()

        controls = ttk.LabelFrame(
            parent, text="Manual texture sliders", style="Card.TLabelframe", padding=10
        )
        controls.pack(fill="x", pady=(0, 8))

        specifications = [
            ("intensity", "Preview intensity", 0, 100, 45),
            ("texture", "Texture (rough → smooth)", 0, 100, 60),
            ("vibration_rate", "Vibration rate", 0, 100, 35),
            ("vibration_depth", "Vibration depth", 0, 100, 45),
            ("secondary_rate", "Secondary vibration rate", 0, 100, 30),
            ("secondary_depth", "Secondary vibration depth", 0, 100, 35),
            ("modulation", "FM movement", 0, 100, 20),
            ("transition", "Transition seconds", 1, 30, 10),
        ]
        self.link_texture = tk.BooleanVar(value=False)
        ttk.Checkbutton(controls, text="Link channels", variable=self.link_texture).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(controls, text="Left (A)", style="Status.TLabel").grid(row=0, column=1)
        ttk.Label(controls, text="Right (B)", style="Status.TLabel").grid(row=0, column=2)
        for row, (key, label, low, high, initial) in enumerate(specifications, 1):
            ttk.Label(controls, text=label).grid(row=row, column=0, sticky="w", pady=2)
            is_texture = key in TEXTURE_SLIDER_FIELDS
            for lane, variables in enumerate((self.control_vars, self.right_control_vars)):
                if lane and not is_texture:
                    break
                cell = ttk.Frame(controls)
                cell.grid(
                    row=row,
                    column=lane + 1,
                    columnspan=1 if is_texture else 2,
                    sticky="ew",
                    padx=4,
                    pady=1,
                )
                var = tk.DoubleVar(value=initial)
                variables[key] = var
                on_slide = (
                    (lambda _v, k=key, i=lane: self._texture_slider_changed(k, i))
                    if is_texture
                    else None
                )
                scale = ttk.Scale(cell, from_=low, to=high, variable=var, command=on_slide)
                scale.pack(side="left", fill="x", expand=True)
                if is_texture:
                    self.texture_scales.append(scale)
                value = ttk.Label(cell, width=4, text=f"{initial:.0f}")
                value.pack(side="right")
                var.trace_add(
                    "write", lambda *_a, v=var, out=value: out.configure(text=f"{v.get():.0f}")
                )
        controls.columnconfigure(1, weight=1, uniform="lanes")
        controls.columnconfigure(2, weight=1, uniform="lanes")
        ttk.Button(
            controls,
            text="Numeric texture & shared ramp editor…",
            command=self._edit_texture,
        ).grid(row=len(specifications) + 1, column=0, columnspan=3, sticky="w", pady=(8, 0))

        render_card = ttk.LabelFrame(
            parent, text="Offline 10s WAV preview & render utilities", style="Card.TLabelframe", padding=10
        )
        render_card.pack(fill="x", pady=(0, 6))
        btn_row = ttk.Frame(render_card)
        btn_row.pack(fill="x")
        ttk.Button(
            btn_row, text="Preview left and right settings", command=self._preview_command
        ).pack(side="left")
        ttk.Button(
            btn_row, text="Render semantic 10s WAV", command=self._render_semantic
        ).pack(side="left", padx=8)
        ttk.Button(
            btn_row, text="Render original JSON 10s WAV", command=self._render_current
        ).pack(side="left")
        ttk.Label(
            render_card,
            text="Files are rendered at 5% preview gain and never autoplay.",
            foreground="#8b3a3a",
        ).pack(anchor="w", pady=(6, 0))

    # -------------------------------------------------------------------------
    # TAB 5: Director, Sensors & Logs
    # -------------------------------------------------------------------------
    def _build_director_tab(self, parent: ttk.Frame) -> None:
        bridge_card = ttk.LabelFrame(
            parent, text="Director bridge & Gwendolyn controls", style="Card.TLabelframe", padding=10
        )
        bridge_card.pack(fill="x", pady=(0, 8))

        bridge_row = ttk.Frame(bridge_card)
        bridge_row.pack(fill="x", pady=(0, 6))
        ttk.Label(bridge_row, text="Director bridge:", style="Status.TLabel").pack(side="left")
        self.bridge_status = ttk.Label(bridge_row, text="STARTING", foreground="#885500")
        self.bridge_status.pack(side="left", padx=6)
        ttk.Button(bridge_row, text="Reconnect Director", command=self._connect_director).pack(
            side="left", padx=5
        )

        gwen_opts = ttk.Frame(bridge_card)
        gwen_opts.pack(fill="x")
        ttk.Checkbutton(
            gwen_opts,
            text="Rotate references",
            variable=self.rotate_references,
            command=self._update_rotation,
        ).pack(side="left")
        ttk.Checkbutton(
            gwen_opts,
            text=f"Gwendolyn level ±{LEVEL_BAND_PERCENT:g}%",
            variable=self.level_band,
            command=self._level_band_changed,
        ).pack(side="left", padx=(14, 0))
        ttk.Checkbutton(
            gwen_opts,
            text="Ch A ±15%",
            variable=self.level_band_left,
            command=self._level_band_changed,
        ).pack(side="left", padx=(10, 0))
        ttk.Checkbutton(
            gwen_opts,
            text="Ch B ±15%",
            variable=self.level_band_right,
            command=self._level_band_changed,
        ).pack(side="left", padx=(6, 0))
        ttk.Checkbutton(
            gwen_opts,
            text="Allow Gwendolyn heart tempo",
            variable=self.gwendolyn_heart_tempo,
            command=self._schedule_output_save,
        ).pack(side="left", padx=(12, 0))
        ttk.Label(
            bridge_card,
            text="Gwendolyn connects here in Gwendolyn mode. Enable Gwendolyn level ±15% and choose Ch A / Ch B permissions to allow separate per-channel volume adjustments.",
            style="Muted.TLabel",
            wraplength=920,
        ).pack(anchor="w", pady=(6, 0))

        sensor_card = ttk.LabelFrame(
            parent, text="Pressure sensor (Civet safety gating)", style="Card.TLabelframe", padding=10
        )
        sensor_card.pack(fill="x", pady=(0, 8))
        sensor_row = ttk.Frame(sensor_card)
        sensor_row.pack(fill="x")
        ttk.Button(
            sensor_row,
            text="Pressure sensor (Civet)…",
            command=lambda: self.headphone_monitor.pressure_control.show(self, self._pressure_stop),
        ).pack(side="left")
        self.civet_summary = ttk.Label(
            sensor_row, text="Civet pressure gating: OFF (100% pass-through)", style="Muted.TLabel"
        )
        self.civet_summary.pack(side="left", padx=12)

        heart_card = ttk.LabelFrame(
            parent, text="Heart tempo & blinded commissioning", style="Card.TLabelframe", padding=10
        )
        heart_card.pack(fill="x", pady=(0, 8))
        heart_row = ttk.Frame(heart_card)
        heart_row.pack(fill="x")
        ttk.Checkbutton(
            heart_row,
            text="Apply to headphone primary movement",
            variable=self.heart_tempo_enabled,
            command=self._heart_tempo_changed,
        ).pack(side="left")
        target_box = ttk.Combobox(
            heart_row,
            state="readonly",
            width=10,
            textvariable=self.heart_tempo_target,
            values=("right", "left", "both"),
        )
        target_box.pack(side="left", padx=6)
        target_box.bind("<<ComboboxSelected>>", lambda _e: self._heart_tempo_changed())
        self.heart_tempo_status = ttk.Label(
            heart_row, text="DISABLED — awaiting Heart Phase Lab", foreground="#8b3a3a"
        )
        self.heart_tempo_status.pack(side="left", padx=6)
        ttk.Button(
            heart_row,
            text="Blinded A/B/C headphone test",
            command=self._open_commissioning,
        ).pack(side="right")

        log_card = ttk.LabelFrame(parent, text="Command log", style="Card.TLabelframe", padding=8)
        log_card.pack(fill="both", expand=True)
        log_container = ttk.Frame(log_card)
        log_container.pack(fill="both", expand=True)
        log_scroll = ttk.Scrollbar(log_container, orient="vertical")
        log_scroll.pack(side="right", fill="y")
        self.log = tk.Text(
            log_container,
            height=14,
            wrap="word",
            state="disabled",
            font=("Consolas", 9),
            yscrollcommand=log_scroll.set,
        )
        self.log.pack(side="left", fill="both", expand=True)
        log_scroll.configure(command=self.log.yview)

    def _state_panel(self, parent: ttk.Frame, title: str, *, column: int = 0) -> tuple[ttk.Label, tk.Canvas]:
        frame = ttk.LabelFrame(parent, text=title, padding=8)
        frame.grid(row=0, column=column, sticky="nsew", padx=(0, 6) if column == 0 else (0, 0))
        body = ttk.Frame(frame)
        body.pack(fill="both", expand=True)
        meter = tk.Canvas(
            body,
            width=26,
            height=96,
            background="#16212b",
            highlightthickness=1,
            highlightbackground="#364857",
        )
        meter.pack(side="left", padx=(0, 10), pady=2)
        label = ttk.Label(
            body,
            text="No active event",
            justify="left",
            anchor="nw",
            width=44,
            font=("Consolas", 9),
        )
        label.pack(side="left", anchor="nw", fill="both", expand=True)
        return label, meter

    def _refresh_source_panel(self) -> None:
        mode = self.texture_mode.get()
        seen = set()
        for panel in self.source_panels.values():
            if id(panel) not in seen:
                panel.pack_forget()
                seen.add(id(panel))
        active = self.source_panels.get(mode)
        if active is not None:
            active.pack(fill="x")
        if hasattr(self, "json_funscript_row"):
            if mode == "Funscript + JSON":
                self.json_funscript_row.pack(fill="x", pady=(0, 2))
            else:
                self.json_funscript_row.pack_forget()

    def _reverse_funscript_changed(self) -> None:
        self._schedule_output_save()
        if self._is_orchestra_mode():
            self.orchestra.reset()
        self._write_log(f"FUNSCRIPT REVERSE {'ON (100 - pos)' if self.reverse_funscript.get() else 'OFF'}")
        self._draw_balance()
        self._update_position(set_scale=False)

    def _draw_channel_meter(
        self,
        meter: tk.Canvas | None,
        *,
        level_pct: float,
        freq_hz: float | None,
        active: bool,
    ) -> None:
        if meter is None:
            return
        meter.delete("all")
        w = int(meter.cget("width"))
        h = int(meter.cget("height"))
        frac = max(0.0, min(1.0, float(level_pct) / 100.0)) if active else 0.0
        preset = self.preset_store.active()
        colour = (
            freq_to_color(freq_hz, preset.frequency_min_hz, preset.frequency_max_hz)
            if (active and freq_hz is not None)
            else "#4c5c68"
        )
        fill_top = max(2, int(round(h - 2 - (h - 4) * frac)))
        if frac > 0.005:
            meter.create_rectangle(3, fill_top, w - 2, h - 2, fill=colour, outline="")
        meter.create_text(
            w // 2,
            10,
            text=f"{level_pct:.0f}%" if active else "0%",
            fill="#d9e4ec",
            font=("Segoe UI", 7, "bold"),
        )

    # -------------------------------------------------------------------------
    # Devices & Monitor Arming
    # -------------------------------------------------------------------------
    def _refresh_devices(self) -> None:
        devices = self.device_latch.refresh()
        labels = [item.label for item in devices]
        self.device_box.configure(values=labels)
        selected = self.device_latch.selected
        if not selected and self.headphone_monitor.armed:
            self.headphone_monitor.disarm()
            self.playing = False
        if selected:
            self.device_box.set(selected.label)
            self.device_status.configure(text="LATCHED — AUDIO DISARMED", foreground="#176b32")
        else:
            self.device_box.set(labels[0] if labels else "")
            self.device_status.configure(
                text=(
                    "Select and latch an output; audio remains disabled"
                    if labels
                    else "No Windows output devices found"
                ),
                foreground="#8b3a3a",
            )

    def _output_selection_changed(self, _event=None):
        selected = self.device_latch.selected
        if selected and self.device_box.get() != selected.label:
            self.headphone_monitor.disarm()
            self.playing = False
            self._publish_live_state()

    def _latch_device(self) -> None:
        label = self.device_box.get()
        match = next((item for item in self.device_latch.devices if item.label == label), None)
        if match is None:
            messagebox.showerror("Cannot latch device", "Refresh and select an available output device")
            return
        try:
            if self.headphone_monitor.armed:
                self.headphone_monitor.disarm()
                self.monitor_button.configure(text="Arm monitor")
            selected = self.device_latch.latch(match.index, match.name)
            self.device_status.configure(text="LATCHED — AUDIO DISARMED", foreground="#176b32")
            self._write_log(f"DEVICE latched {selected.label} | exact index/name match | AUDIO=DISABLED")
        except Exception as exc:
            messagebox.showerror("Cannot latch device", str(exc))

    def _is_mp3_mode(self) -> bool:
        return self.texture_mode.get() == "MP3 File"

    def _is_orchestra_mode(self) -> bool:
        return self.texture_mode.get() == "Funscript Orchestra"

    def _orchestra_style_changed(self, _event=None) -> None:
        style = self.orchestra.set_style(self.orchestra_style.get())
        self.orchestra_style.set(style.label)
        self._sync_orch_summary()
        self._schedule_output_save()
        self._write_log(f"FUNSCRIPT ORCHESTRA style -> {style.label} (carrier {style.carrier_ratio:.2f}x, tempo {style.tempo_ratio:.2f}x)")
        if self._is_orchestra_mode():
            self._update_position(set_scale=False)

    def _orchestra_balance_option_changed(self) -> None:
        self._schedule_output_save()
        if self._is_orchestra_mode():
            self._update_balance()

    def _toggle_monitor(self) -> None:
        if self.headphone_monitor.armed:
            self.headphone_monitor.disarm()
            self.playing = False
            self.monitor_button.configure(text="Arm monitor")
            self.monitor_banner.configure(
                text=f"Monitor {self.monitor_gain.get():.0f}% · DISARMED", foreground="#a02b2b"
            )
            self.device_status.configure(text="LATCHED — MONITOR DISARMED", foreground="#8b3a3a")
            self._write_log("HEADPHONE MONITOR disarmed and playback stopped")
            self._publish_live_state()
            return

        selected = self.device_latch.selected
        if not selected or self.device_box.get() != selected.label:
            messagebox.showerror("Cannot arm monitor", "Confirm the selected signal output first")
            return

        waiting_for_first_texture = False
        if self._is_mp3_mode():
            if self.mp3_track is None and not (self.follow_video_enabled.get() and self.auto_load_mp3.get()):
                messagebox.showerror(
                    "Cannot arm monitor",
                    "Open an MP3 / audio file first (or check Follow video with Auto-load matching .mp3).",
                )
                return
            self.headphone_monitor.set_mp3_mode(True)
            self.headphone_monitor.set_audio_track(self.mp3_track)
            if self.mp3_track is not None:
                self.headphone_monitor.seek_audio(self.position_ms, crossfade=False)
            if self.video_clock is None:
                self.headphone_monitor.clear_external_clock()
            left, right = {}, {}
            audio_track = self.mp3_track
            mp3_mode = True
        else:
            self.headphone_monitor.set_mp3_mode(False)
            self.headphone_monitor.set_audio_track(None)
            audio_track = None
            mp3_mode = False
            left, right = self._monitor_states()
            if not left or not right:
                if self.texture_mode.get() == "Gwendolyn" and self.bridge:
                    waiting_for_first_texture = True
                    silent = dict(manual_state(), active=False, volume=0, rampTarget=0, rampRate=0)
                    left, right = dict(silent), dict(silent)
                elif self._is_orchestra_mode():
                    if self.balance_curve is None and self.mfp_receiver is None and not self.follow_video_enabled.get():
                        messagebox.showerror(
                            "Cannot arm monitor",
                            "Open a .funscript file first (or enable Follow video / MFP input).",
                        )
                        return
                    silent = dict(manual_state(), active=False, volume=0, rampTarget=0, rampRate=0)
                    left, right = dict(silent), dict(silent)
                else:
                    messagebox.showerror(
                        "Cannot arm monitor", "Load a reference JSON or connect the Director first."
                    )
                    return

        try:
            self.headphone_monitor.arm(
                self.device_latch.selected.index,
                self.device_latch.selected.name,
                left,
                right,
                gain=self.monitor_gain.get() / 100.0,
                start_paused=not self.playing,
                audio_track=audio_track,
                mp3_mode=mp3_mode,
            )
        except Exception as exc:
            messagebox.showerror("Cannot arm monitor", str(exc))
            return

        self._update_balance()
        self.monitor_button.configure(text="Disarm / stop monitor")
        self.monitor_error_seen = ""
        state = "PLAYING" if self.playing else "PAUSED"
        mode_note = (
            f"MP3 ({self.mp3_track.path.name})"
            if audio_track
            else ("MP3 (awaiting auto-load)" if mp3_mode else "synth")
        )
        self.monitor_banner.configure(
            text=f"Monitor {self.monitor_gain.get():.0f}% · {state}", foreground="#176b32"
        )
        self.device_status.configure(text=f"LATCHED — MONITOR {state}", foreground="#176b32")
        self._write_log(
            f"HEADPHONE MONITOR armed ({mode_note}) at {self.monitor_gain.get():.0f}% "
            f"on {self.device_latch.selected.label} | "
            + (
                "ready for Gwendolyn confirmation (10s safety ramp on start)"
                if waiting_for_first_texture
                else "press Play to hear signal"
            )
        )
        if waiting_for_first_texture:
            self._publish_live_state()
        else:
            self._publish_live_state(left, right)

    def monitor_state(self) -> str:
        if self.headphone_monitor.last_error and not self.headphone_monitor.armed:
            return "Output error"
        if self._is_mp3_mode():
            if self.mp3_track is None:
                return "External MP3 file · no file loaded"
            name = self.mp3_track.path.name
            if not self.headphone_monitor.armed:
                return f"External MP3 file · disarmed ({name})"
            return f"External MP3 file · {'playing' if self.playing else 'paused'} ({name})"
        if self._is_orchestra_mode():
            st_lbl = self.orchestra.style.label
            if self.balance_curve is None:
                return f"Funscript Orchestra · waiting for .funscript ({st_lbl})"
            if not self.headphone_monitor.armed:
                return f"Funscript Orchestra · disarmed ({st_lbl})"
            return f"Funscript Orchestra · {'playing' if self.playing else 'paused'} ({st_lbl})"
        if not self.headphone_monitor.armed:
            return "Disarmed"
        if self._can_calibrate() and self.calibration.get():
            return "Calibration playing" if self.playing else "Calibration ready"
        if self._can_calibrate():
            return "Waiting for Director texture" if self.playing else "Armed · paused"
        return "Playing" if self.playing else "Armed · paused"

    def _update_director_badge(self) -> None:
        if self._is_mp3_mode():
            if self.bridge:
                self.director_badge.configure(
                    text="Director: External MP3 (synth locked)", foreground="#946520"
                )
            else:
                self.director_badge.configure(text="Source: MP3 File", foreground="#36536b")
            return
        if self.bridge is None:
            self.director_badge.configure(text="Director: Standalone", foreground="#5f6c77")
        elif self.director_texture or self.reference_lanes:
            self.director_badge.configure(text="Director: Active", foreground="#176b32")
        else:
            self.director_badge.configure(text="Director: Connected", foreground="#1f6f8b")

    def _update_clock_badge(self, text: str, colour: str = "#36536b") -> None:
        self.clock_badge.configure(text=text, foreground=colour)

    def _refresh_monitor_status(self) -> None:
        self._refresh_setup_status()
        gain_pct = self.monitor_gain.get()
        mon_status = self.headphone_monitor.status()
        ramp_factor = float(mon_status.get("safety_ramp_factor", 1.0))
        ramp_rem = float(mon_status.get("safety_ramp_remaining_s", 0.0))
        ramping = bool(self.headphone_monitor.armed and self.playing and ramp_factor < 0.999)

        if hasattr(self, "ramp_badge"):
            if ramping:
                blink_on = int(time.monotonic() * 2.5) % 2 == 0
                self.ramp_badge.configure(
                    text=f"Ramping Up {ramp_factor * 100:.0f}%",
                    foreground="#ff8c00" if blink_on else "#b84d00",
                )
            else:
                self.ramp_badge.configure(text="")

        if hasattr(self, "safety_note_label"):
            now_mono = time.monotonic()
            if now_mono < self._safety_note_highlight_until:
                pulse_on = int(now_mono * 2.0) % 2 == 0
                self.safety_note_label.configure(foreground="#c95b00" if pulse_on else "#6b7280")
            else:
                self.safety_note_label.configure(foreground="#5c6470")

        if self.headphone_monitor.last_error and not self.headphone_monitor.armed:
            state, detail, colour = "OUTPUT ERROR", self.headphone_monitor.last_error, "#a02b2b"
        elif not self.headphone_monitor.armed:
            state, detail, colour = "DISARMED", "Click Arm monitor to enable output", "#a02b2b"
        elif self._is_mp3_mode():
            if self.mp3_track is None:
                state, detail, colour = "MP3 WAITING", "Armed · waiting for matching .mp3 file", "#946520"
            elif self.playing and ramping:
                state = f"RAMP {ramp_factor * 100:.0f}% ({ramp_rem:.1f}s)"
                detail = f"10s safety ramp to trim level · {self.mp3_track.path.name}"
                colour = "#946520"
            elif self.playing:
                state, detail, colour = "MP3 PLAYING", f"MP3 output active · {self.mp3_track.path.name}", "#176b32"
            else:
                state, detail, colour = "MP3 PAUSED", f"MP3 armed · press Play or resume video ({self.mp3_track.path.name})", "#946520"
        elif self._can_calibrate() and self.calibration.get():
            state, colour = (
                ("CALIBRATION PLAYING" if self.playing else "CALIBRATION READY"),
                "#946520",
            )
            detail = self.device_latch.selected.label
        elif (
            self.texture_mode.get() == "Gwendolyn"
            and self.director_texture is None
            and not self.reference_lanes
        ):
            detail = (
                "Armed · confirm with Natasha to start (10s safety ramp)"
                if self.video_clock is None
                else "Armed · play video or confirm with Natasha"
            )
            state, colour = "WAITING FOR TEXTURE", "#946520"
        elif not self.playing:
            state, detail, colour = "PAUSED", "Armed · press Play or resume the video", "#946520"
        elif ramping:
            state = f"RAMP {ramp_factor * 100:.0f}% ({ramp_rem:.1f}s)"
            detail = "10s safety ramp to channel trim level"
            colour = "#946520"
        else:
            state, detail, colour = "PLAYING", "Monitor playing", "#176b32"
        self.monitor_banner.configure(text=f"Monitor {gain_pct:.0f}% · {state}", foreground=colour)
        self.device_status.configure(text=detail, foreground=colour)
        self.monitor_button.configure(
            text="Disarm / stop monitor" if self.headphone_monitor.armed else "Arm monitor"
        )
        self._update_director_badge()
        self._refresh_civet_summary()

    def _refresh_civet_summary(self) -> None:
        snap = self.headphone_monitor.pressure_control.snapshot()
        sensor = snap.get("sensor") or {}
        kpa = sensor.get("pressure_kpa")
        kpa_text = "—" if kpa is None else f"{kpa:.2f} kPa"
        if snap.get("fault"):
            text, colour = f"FAULT: {snap['fault']}", "#a02b2b"
        elif not snap.get("enabled"):
            text, colour = f"OFF (100% pass-through) · sensor {sensor.get('status', 'disconnected')} ({kpa_text})", "#5f6c77"
        else:
            mode = "REDUCED" if snap.get("reduced") else "NORMAL"
            text = f"{mode} · {snap.get('volume_factor', 1.0) * 100:.0f}% output · {kpa_text}"
            colour = "#946520" if snap.get("reduced") else "#176b32"
        self.civet_summary.configure(text=text, foreground=colour)

    def _monitor_gain_changed(self, value: str) -> None:
        percent = min(100.0, max(0.0, float(value)))
        if hasattr(self, "monitor_gain_label"):
            self.monitor_gain_label.configure(text=f"{percent:.0f}%")
        self.headphone_monitor.set_gain(percent / 100.0)
        if self.headphone_monitor.armed:
            state = "PLAYING" if self.playing else "PAUSED"
            self.monitor_banner.configure(text=f"Monitor {percent:.0f}% · {state}")
        self._publish_live_state()
        self._schedule_output_save()

    def _output_trim_changed(self, lane: str, value: str) -> None:
        percent = min(100.0, max(0.0, float(value)))
        self.levels = replace(self.levels, **{f"{lane}_trim": percent})
        self.trim_labels[lane].configure(text=f"{percent:.0f}%")
        self._update_balance()
        self.trim_status.configure(text="Saving…")
        self._schedule_output_save()

    def _schedule_output_save(self):
        if self.output_settings_job is not None:
            self.after_cancel(self.output_settings_job)
        self.output_settings_job = self.after(300, self._save_output_settings)

    def _save_output_settings(self):
        self.output_settings_job = None
        try:
            port_value = int(self.video_port.get())
        except (TypeError, ValueError):
            port_value = default_port(self.video_source.get())
        data = dict(
            monitor_gain=self.monitor_gain.get(),
            left_trim=self.levels.left_trim,
            right_trim=self.levels.right_trim,
            crossover=self.balance_shape.get(),
            custom_crossover=self.custom_crossover,
            video_source=self.video_source.get(),
            video_host=self.video_host.get().strip() or "127.0.0.1",
            video_port=port_value,
            video_sync_offset_ms=clamp_sync_offset_ms(self.video_sync_offset_ms.get()),
            auto_load_mp3=bool(self.auto_load_mp3.get()),
            mp3_apply_balance=bool(self.mp3_apply_balance.get()),
            orchestra_style=self.orchestra.style.key,
            orchestra_apply_balance=bool(self.orchestra_apply_balance.get()),
            json_apply_balance=bool(self.json_apply_balance.get()),
            reverse_funscript=bool(self.reverse_funscript.get()),
            vol_curve_enabled=bool(self.vol_curve_enabled.get()),
            vol_curve_shape=str(self.vol_curve_shape.get() or "Smooth"),
            vol_curve_floor=float(self.vol_curve_floor.get()),
            vol_curve_ceiling=float(self.vol_curve_ceiling.get()),
            vol_curve_lookahead=float(self.vol_curve_lookahead.get()),
            mfp_lookahead_enabled=bool(self.mfp_lookahead_enabled.get()),
            level_band_left=bool(self.level_band_left.get()),
            level_band_right=bool(self.level_band_right.get()),
            gwendolyn_heart_tempo=bool(self.gwendolyn_heart_tempo.get()),
            symphony_mixer_enabled=bool(self.orchestra.symphony.mixer_enabled),
            symphony_volume=self.orchestra.symphony.volume.to_dict(),
            symphony_channels={k: ch.to_dict() for k, ch in self.orchestra.symphony.channels.items()},
        )
        temporary = OUTPUT_SETTINGS.with_suffix(f".{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
            temporary.replace(OUTPUT_SETTINGS)
            self.trim_status.configure(text="Saved")
        except OSError as error:
            self.trim_status.configure(text="Save failed")
            self._write_log(f"Could not save output settings: {error}")

    def _calibration_changed(self):
        if self.calibration.get() and not self._can_calibrate():
            self.calibration.set(False)
            return
        self.calibration_ended = not self.calibration.get()
        if self._can_calibrate():
            if self.calibration.get():
                self.texture_status.configure(text="Calibration selected · arm monitor and press Play")
            else:
                self.playing = False
                self.headphone_monitor.pause()
                self._connect_director()
        self._update_position()

    def _can_calibrate(self):
        return (
            self.texture_mode.get() == "Gwendolyn"
            and self.director_texture is None
            and not self.reference_lanes
        )

    def _refresh_setup_status(self):
        allowed = self._can_calibrate()
        calibrating = allowed and self.calibration.get()
        self.calibration_button.configure(state="normal" if allowed else "disabled")
        external_ctrl = bool(self.video_clock or self.mfp_receiver)
        self.play_button.configure(
            text=("MFP active" if self.mfp_receiver else "Video controls" if self.video_clock else "Pause" if self.playing else "Play"),
            state="disabled" if external_ctrl else "normal",
        )
        selected = self.device_latch.selected
        confirmed = selected and self.device_box.get() == selected.label
        mon_status = self.headphone_monitor.status()
        ramp_factor = float(mon_status.get("safety_ramp_factor", 1.0))
        ramp_rem = float(mon_status.get("safety_ramp_remaining_s", 0.0))
        if not confirmed:
            step = "Select the signal output and click Confirm device"
        elif (
            self._is_mp3_mode()
            and self.mp3_track is None
            and not (self.follow_video_enabled.get() and self.auto_load_mp3.get())
        ):
            step = "Open an MP3 / audio file (or check Follow video with Auto-load matching .mp3)"
        elif not self.headphone_monitor.armed:
            step = "Click Arm monitor"
        elif self._is_mp3_mode() and self.mp3_track is None:
            step = "Armed · waiting for video with matching .mp3"
        elif self.playing and ramp_factor < 0.999:
            step = (
                f"Safety ramp active: {ramp_factor * 100:.0f}% of channel trim "
                f"({ramp_rem:.1f}s remaining to full trim)"
            )
        elif calibrating:
            step = (
                "Calibration playing"
                if self.playing
                else (
                    "Play in the video player to calibrate"
                    if self.video_clock
                    else "Click Play to start calibration"
                )
            )
        elif allowed and not self.playing:
            step = (
                "Armed in Gwendolyn mode · confirm with Natasha to start (10s safety ramp)"
                if self.video_clock is None
                else "Play in the video player or confirm with Natasha"
            )
        elif allowed:
            step = "Armed in Gwendolyn mode · confirm with Natasha to start (10s safety ramp)"
        elif self._is_mp3_mode() and not self.playing:
            step = (
                "Play in the video player to drive synchronized MP3 output"
                if self.video_clock
                else "Click Play to start MP3 output"
            )
        else:
            step = ""
        if self.calibration_ended and not calibrating:
            if self.director_texture or self.reference_lanes:
                step = "Calibration ended · Director texture active"
            else:
                step = f"Calibration ended · waiting for Director. {step}"
        self.setup_status.configure(text=step)

    # -------------------------------------------------------------------------
    # Director Bridge Live Telemetry Publishing
    # -------------------------------------------------------------------------
    def _publish_live_state(self, left: dict | None = None, right: dict | None = None) -> None:
        if not self.bridge:
            return
        selected = self.device_latch.selected
        monitor = self.headphone_monitor.status()
        monitor["device"] = selected.label if selected else None

        if self._is_mp3_mode():
            ext_info = {
                "active": True,
                "file": self.mp3_track.path.name if self.mp3_track else None,
                "duration_ms": int(self.mp3_track.duration_ms) if self.mp3_track else 0,
                "position_ms": int(self.position_ms),
                "synth_controlled": False,
            }
            self.bridge.state.update_live({
                "source": "mp3_file",
                "texture_mode": self.texture_mode.get(),
                "safety_ramp_seconds": MEDIA_SAFETY_RAMP_SECONDS,
                "session": self.mp3_track.path.stem if self.mp3_track else None,
                "position_ms": int(self.position_ms),
                "duration_ms": int(self.mp3_track.duration_ms) if self.mp3_track else 0,
                "reference_playing": False,
                "ready_for_first_texture": False,
                "ready_for_gwendolyn_start": False,
                "director_texture_request_id": None,
                "reference_receipt": None,
                "monitor_state": self.monitor_state(),
                "texture_only_level": None,
                "level_band": None,
                "external_audio": ext_info,
                "playing": bool(self.playing and self.mp3_track is not None),
                "left_signal": None,
                "right_signal": None,
                "headphone_monitor": monitor,
            })
            return

        if left is None or right is None:
            left, right = self._monitor_states()
        waiting = self.director_display_active and not (left and right)
        ready_for_texture = bool(
            waiting
            and self.playing
            and monitor.get("armed")
            and not monitor.get("paused")
            and monitor.get("audible")
        )
        ready_for_gwendolyn_start = bool(
            self.texture_mode.get() == "Gwendolyn"
            and waiting
            and monitor.get("armed")
            and not self.headphone_monitor.last_error
            and self.video_clock is None
        )
        if waiting:
            monitor["audible"] = False
        source = (
            "calibration"
            if self.calibration.get() and self._can_calibrate()
            else "director_command"
            if self.director_display_active
            else "reference_session"
        )
        self.bridge.state.update_live({
            "source": source if left and right else "none",
            "texture_mode": self.texture_mode.get(),
            "safety_ramp_seconds": MEDIA_SAFETY_RAMP_SECONDS,
            "session": self.session.path.stem if self.session else None,
            "position_ms": int(self.position_ms),
            "duration_ms": int(self.session.duration_ms) if self.session else 0,
            "reference_playing": bool(self.playing),
            "ready_for_first_texture": ready_for_texture,
            "ready_for_gwendolyn_start": ready_for_gwendolyn_start,
            "director_texture_request_id": self.director_texture_request_id,
            "reference_receipt": self.reference_receipt,
            "monitor_state": self.monitor_state(),
            "texture_only_level": (
                self.preset_store.active().volume_start if self.director_display_active else None
            ),
            "level_band": self._level_band_readback() if self.director_display_active else None,
            "external_audio": {
                "active": False,
                "file": None,
                "duration_ms": 0,
                "synth_controlled": True,
            },
            "playing": (
                bool(
                    left
                    and right
                    and monitor.get("armed")
                    and not monitor.get("paused")
                    and monitor.get("audible")
                )
                if self.director_display_active
                else bool(self.playing)
            ),
            "left_signal": dict(left) if left else None,
            "right_signal": dict(right) if right else None,
            "headphone_monitor": monitor,
        })

    def _monitor_states(self) -> tuple[dict, dict]:
        mode = self.texture_mode.get()
        if mode == "MP3 File":
            return {}, {}
        if mode == "Manual" or (self.calibration.get() and self._can_calibrate()):
            preset = self.preset_store.active()
            left, right = (dict(lane) for lane in self.manual_pair)
            for lane in (left, right):
                lane["freq"] = min(preset.frequency_max_hz, max(preset.frequency_min_hz, lane["freq"]))
                lane["fmDepth"] = min(
                    lane["fmDepth"],
                    lane["freq"] - preset.frequency_min_hz,
                    preset.frequency_max_hz - lane["freq"],
                )
        elif mode == "Gwendolyn":
            left, right = self.director_texture or ({}, {})
            if self.reference_lanes:
                pair = [left or self.manual_pair[0], right or self.manual_pair[1]]
                for lane, session in self.reference_lanes.items():
                    events = session.left if lane == 0 else session.right
                    pair[lane] = state_at(events, self.position_ms) or pair[lane]
                left, right = pair
        elif mode == "Funscript Orchestra":
            preset = self.preset_store.active()
            levels = self._lane_levels()
            vol_cfg = self._volume_response_config()
            vol_l = None if vol_cfg.enabled else levels[0]
            vol_r = None if vol_cfg.enabled else levels[1]
            if self.mfp_receiver is not None:
                mfp_delay = vol_cfg.lookahead_s if self.mfp_lookahead_enabled.get() else 0.0
                mfp_snap = self.mfp_receiver.snapshot(
                    reverse=bool(self.reverse_funscript.get()),
                    lookahead_s=mfp_delay,
                )
                if not mfp_snap.active and self.balance_curve is None:
                    self.orchestra_last_frame = None
                    return {}, {}
                if mfp_snap.active or self.balance_curve is None:
                    frame = self.orchestra.evaluate_live(
                        pos=mfp_snap.position,
                        vel=mfp_snap.velocity_pts_s,
                        stroke_hz=mfp_snap.stroke_hz,
                        energy=mfp_snap.energy,
                        preset=preset,
                        lookahead_energy=mfp_snap.lookahead_energy,
                        volume_config=vol_cfg,
                        volume_left=vol_l,
                        volume_right=vol_r,
                    )
                    self.orchestra_last_frame = frame
                    return frame.left, frame.right
            if self.balance_curve is None:
                self.orchestra_last_frame = None
                return {}, {}
            frame = self.orchestra.evaluate(
                self.balance_curve,
                self.position_ms,
                preset,
                interpolation=self.balance_interpolation.get(),
                volume_config=vol_cfg,
                volume_left=vol_l,
                volume_right=vol_r,
                reverse=bool(self.reverse_funscript.get()),
            )
            self.orchestra_last_frame = frame
            return frame.left, frame.right
        elif self.session:
            left = state_at(self.session.left, self.position_ms)
            right = state_at(self.session.right, self.position_ms)
        else:
            return {}, {}
        levels = self._lane_levels()
        return tuple(texture_only(state, level) for state, level in zip((left, right), levels))

    def _band_active(self) -> bool:
        return bool(self.texture_mode.get() == "Gwendolyn" and self.level_band.get())

    def _lane_levels(self) -> tuple[float, float]:
        preset = self.preset_store.active()
        if not self._band_active():
            return preset.volume_start, preset.volume_start
        return tuple(
            banded_level(preset.volume_start, offset, preset.volume_min, preset.volume_max)
            for offset in self.level_offsets
        )

    def _level_band_readback(self) -> dict:
        preset = self.preset_store.active()
        low, high = (
            banded_level(preset.volume_start, sign * LEVEL_BAND_PERCENT, preset.volume_min, preset.volume_max)
            for sign in (-1, 1)
        )
        left, right = self._lane_levels()
        return {
            "enabled": self._band_active(),
            "percent": LEVEL_BAND_PERCENT,
            "baseline": preset.volume_start,
            "min": low,
            "max": high,
            "left_offset_percent": self.level_offsets[0],
            "right_offset_percent": self.level_offsets[1],
            "left_level": left,
            "right_level": right,
            "request_id": self.level_request_id,
            "left_anchor_intensity": (self.level_anchor or (None, None))[0],
            "right_anchor_intensity": (self.level_anchor or (None, None))[1],
            "hold": self.level_hold,
            "left_enabled": bool(self.level_band_left.get()),
            "right_enabled": bool(self.level_band_right.get()),
        }

    def _reset_level_band(self) -> None:
        self.level_offsets = [0.0, 0.0]
        self.level_request_id = None
        self.level_anchor = self.last_intensity
        self.level_hold = False

    def _restage_levels(self, transition_seconds: float) -> None:
        left, right = self._monitor_states()
        if self.headphone_monitor.armed and live_active:
            self.headphone_monitor.update_states(left, right, transition_seconds=transition_seconds)
        self._show_state(self.left_state, left)
        self._show_state(self.right_state, right)
        self._publish_live_state(left, right)

    def _level_band_changed(self) -> None:
        self._reset_level_band()
        self._write_log(f"LEVEL BAND {'ON' if self.level_band.get() else 'OFF'} | baseline level")
        self._restage_levels(1.0)

    # -------------------------------------------------------------------------
    # MP3 File Loading & Controls
    # -------------------------------------------------------------------------
    def _refresh_mp3_label(self) -> None:
        if self.mp3_track is not None:
            info = self.mp3_track.info()
            text = (
                f"{info['name']}  •  {clock(int(info['duration_ms']))}  •  "
                f"{info['codec']} {info['source_sample_rate']} Hz → 44100 Hz stereo"
            )
            self.mp3_file_label.configure(text=text, foreground="#176b32")
        else:
            self.mp3_file_label.configure(text=self.mp3_notice, foreground="#5f6c77")

    def _open_mp3(self) -> None:
        patterns = " ".join(f"*{ext}" for ext in AUDIO_EXTENSIONS)
        initial = str(self.mp3_track.path.parent) if self.mp3_track else str(ROOT)
        filename = filedialog.askopenfilename(
            parent=self,
            title="Open MP3 / audio signal file",
            initialdir=initial,
            filetypes=[
                ("Audio files", patterns),
                ("MP3 audio", "*.mp3"),
                ("WAV / FLAC / OGG", "*.wav *.flac *.ogg"),
                ("All files", "*.*"),
            ],
        )
        if not filename:
            return
        self._load_mp3_path(Path(filename), auto_resource=None, switch_mode=True)

    def _load_mp3_path(
        self,
        path: Path,
        *,
        auto_resource: str | None = None,
        switch_mode: bool = False,
        keep_armed: bool = True,
    ) -> bool:
        try:
            track = AudioTrack(path)
        except Exception as exc:
            if auto_resource is None:
                messagebox.showerror("Cannot load audio file", f"{path}\n\n{exc}", parent=self)
            else:
                self.mp3_notice = f"Could not load matching audio · {exc}"
                self._refresh_mp3_label()
            return False

        was_mp3_mode = self._is_mp3_mode()
        stay_armed = bool(keep_armed and was_mp3_mode and self.headphone_monitor.armed)

        # Always start a 10s safety ramp from 0% whenever a new MP3 is selected.
        self.headphone_monitor.trigger_safety_ramp(MEDIA_SAFETY_RAMP_SECONDS)

        if stay_armed:
            # Hot-swap track in-place without disarming the monitor.
            self.headphone_monitor.set_audio_track(track, close_previous=True)
            self.mp3_track = track
        else:
            if self.headphone_monitor.armed:
                self.headphone_monitor.disarm()
                self.playing = False
            if self.mp3_track is not None:
                self.mp3_track.close()
            self.mp3_track = track

        self.mp3_auto_resource = auto_resource
        self.mp3_notice = track.path.name
        if switch_mode and not was_mp3_mode:
            self.texture_mode.set("MP3 File")
            self._change_texture_mode()
        elif self._is_mp3_mode() and not stay_armed:
            self.headphone_monitor.set_audio_track(self.mp3_track)
        if self.video_clock is None:
            self.position_ms = 0
        self.headphone_monitor.seek_audio(self.position_ms, crossfade=False)
        self._refresh_mp3_label()
        self._draw_balance()
        self._update_position()
        self._write_log(
            f"LOADED MP3 {track.path.name} | duration={clock(track.duration_ms)} | "
            f"{track.codec_name} {track.source_sample_rate} Hz → 44100 Hz stereo | "
            f"{MEDIA_SAFETY_RAMP_SECONDS:g}s safety ramp from 0%"
        )
        self._publish_live_state()
        return True

    def _clear_mp3(self, *, keep_armed: bool = False) -> None:
        old = self.mp3_track
        if self._is_mp3_mode() and self.headphone_monitor.armed and not keep_armed:
            self.headphone_monitor.disarm()
            self.playing = False
        self.headphone_monitor.set_audio_track(None, close_previous=True)
        if old is not None and (not self.headphone_monitor.armed or not self._is_mp3_mode()):
            old.close()
        self.mp3_track = None
        self.mp3_auto_resource = None
        self.mp3_notice = "No MP3 file loaded"
        self._refresh_mp3_label()
        self._update_position()
        self._publish_live_state()

    def _load_video_mp3(self, resource: str, *, keep_armed: bool = True) -> None:
        if not self.auto_load_mp3.get():
            return
        candidate = matching_audio_file(resource)
        if candidate is None:
            if self.mp3_auto_resource is not None or self.mp3_track is not None:
                # Stay armed (outputting silence) when following video so next matching video resumes seamlessly.
                self._clear_mp3(keep_armed=keep_armed and self.follow_video_enabled.get())
                self.mp3_notice = "No matching .mp3 · open one manually"
                self._refresh_mp3_label()
            return
        if self.mp3_track is not None and self.mp3_track.path.resolve() == candidate.resolve():
            self.mp3_auto_resource = resource
            return
        self._load_mp3_path(candidate, auto_resource=resource, switch_mode=False, keep_armed=keep_armed)

    def _mp3_balance_option_changed(self) -> None:
        self._update_balance()
        self._schedule_output_save()

    # -------------------------------------------------------------------------
    # Mode Switching & Director Controls
    # -------------------------------------------------------------------------
    def _change_texture_mode(self, _event=None) -> None:
        self.calibration.set(False)
        self.calibration_ended = False
        self.reference_receipt = None
        self.playing = False
        self.headphone_monitor.pause()
        self.headphone_monitor.disarm()
        self.monitor_button.configure(text="Arm monitor")
        self.monitor_banner.configure(
            text=f"Monitor {self.monitor_gain.get():.0f}% · DISARMED", foreground="#a02b2b"
        )
        self.director_texture = None
        self.director_texture_request_id = None
        self.reference_lanes.clear()
        self.last_intensity = None
        self._last_live_states = None
        self._reset_level_band()

        mode = self.texture_mode.get()
        self.director_display_active = mode == "Gwendolyn"
        if mode == "MP3 File":
            self.headphone_monitor.set_mp3_mode(True)
            self.headphone_monitor.set_audio_track(self.mp3_track)
        else:
            self.headphone_monitor.set_mp3_mode(False)
            self.headphone_monitor.set_audio_track(None)

        variables = (self.control_vars, self.right_control_vars)
        lock_sliders = mode in ("Gwendolyn", "MP3 File", "Funscript Orchestra")
        if lock_sliders and self.manual_slider_snapshot is None:
            self.manual_slider_snapshot = [
                {key: lane[key].get() for key in TEXTURE_SLIDER_FIELDS} for lane in variables
            ]
        elif not lock_sliders and self.manual_slider_snapshot is not None:
            for index, lane in enumerate(self.manual_slider_snapshot):
                self._reflect_texture_sliders(index, lane)
            self.manual_slider_snapshot = None
        for scale in self.texture_scales:
            scale.state(["disabled" if lock_sliders else "!disabled"])

        if mode == "Gwendolyn":
            self._connect_director()
        elif mode == "MP3 File":
            # Keep an already-running DirectorBridge alive so Gwendolyn sees MP3 mode in monitor_state
            # and refuses synth texture changes cleanly instead of timing out.
            if self.bridge:
                self.bridge.state.modulation.stop()
                self.bridge_status.configure(
                    text="CONNECTED · EXTERNAL MP3 ACTIVE (synth commands locked)",
                    foreground="#946520",
                )
            self.texture_status.configure(
                text=(
                    f"External MP3 driving output · {self.mp3_track.path.name}"
                    if self.mp3_track
                    else "Select an MP3 / audio file to play"
                )
            )
            if self.video_resource and self.mp3_track is None and self.auto_load_mp3.get():
                self._load_video_mp3(self.video_resource)
        elif mode == "Funscript Orchestra":
            self.orchestra.reset()
            if self.bridge:
                self.bridge.state.modulation.stop()
                self.bridge_status.configure(
                    text="CONNECTED · FUNSCRIPT ORCHESTRA ACTIVE",
                    foreground="#176b32",
                )
            else:
                self.bridge_status.configure(text="Funscript Orchestra · L0 dual-channel synth", foreground="#176b32")
            self.texture_status.configure(
                text=(
                    f"Orchestra ({self.orchestra.style.label}) · {self.balance_name}"
                    if self.balance_curve
                    else f"Orchestra ({self.orchestra.style.label}) · open a .funscript or enable Follow video"
                )
            )
        else:
            if self.bridge:
                self.bridge.close()
                self.bridge = None
            self.bridge_status.configure(text="Standalone balance trial", foreground="#176b32")
            self.texture_status.configure(text="")

        self._refresh_source_panel()
        self._draw_timeline()
        self._update_position()
        self._update_rotation()
        self._update_director_badge()
        self._publish_live_state()

    def _update_rotation(self):
        self.reference_rotation.enable(
            self.texture_mode.get() == "Gwendolyn" and self.rotate_references.get()
        )

    def _connect_director(self) -> None:
        if self.texture_mode.get() not in ("Gwendolyn", "MP3 File"):
            self.texture_status.configure(text="Select Gwendolyn (or MP3 File) to connect the Director")
            return
        if self.bridge is None:
            self._start_bridge()
        if self.bridge is None:
            status = "Port in use · close regular Signal Lab and retry"
        elif self._is_mp3_mode():
            status = "Director connected · reporting external MP3 output"
        elif self.director_texture:
            status = "Director texture active"
        else:
            status = "Connected · waiting for first texture"
        self.texture_status.configure(text=status)
        self._update_director_badge()

    def _texture_slider_changed(self, key, lane) -> None:
        variables = (self.control_vars, self.right_control_vars)
        linked = self.link_texture.get()
        if linked:
            variables[1 - lane][key].set(variables[lane][key].get())
        if self.texture_mode.get() != "Manual":
            return
        pair = [dict(state) for state in self.manual_pair]
        for index in ((0, 1) if linked else (lane,)):
            state = self._semantic_state(index)
            pair[index].update({field: state[field] for field in TEXTURE_SLIDER_FIELDS[key]})
        self.manual_pair = tuple(pair)
        self._update_position()

    def _reflect_texture_sliders(self, lane, semantic) -> None:
        variables = self.control_vars if lane == 0 else self.right_control_vars
        for key in TEXTURE_SLIDER_FIELDS:
            value = reference_value(semantic, key)
            if value is not None and value != variables[key].get():
                variables[key].set(value)

    def _reflect_reference_lane(self, lane, state) -> None:
        if not state:
            return
        preset = self.preset_store.active()

        def invert(value, low, high):
            return min(100, max(0, 100 * (value - low) / (high - low))) if value is not None and high > low else 0

        fields = {
            "texture": ("freq", preset.frequency_min_hz, preset.frequency_max_hz),
            "vibration_rate": ("amFreq", preset.am_rate_min_hz, preset.am_rate_max_hz),
            "vibration_depth": ("amDepth", preset.am_depth_min_percent, preset.am_depth_max_percent),
            "secondary_rate": ("secondaryAmFreq", preset.secondary_am_rate_min_hz, preset.secondary_am_rate_max_hz),
            "secondary_depth": ("secondaryAmDepth", preset.secondary_am_depth_min_percent, preset.secondary_am_depth_max_percent),
        }
        semantic = {
            key: invert(reference_value(state, field), low, high)
            for key, (field, low, high) in fields.items()
        }
        depth, carrier = reference_value(state, "fmDepth"), reference_value(state, "freq")
        semantic["modulation"] = (
            invert(100 * depth / carrier, preset.fm_depth_min_percent, preset.fm_depth_max_percent)
            if depth and carrier
            else 0
        )
        self._reflect_texture_sliders(lane, semantic)

    def _edit_texture(self) -> None:
        dialog = tk.Toplevel(self)
        dialog.title("Manual texture and shared levels")
        ttk.Label(dialog, text="Manual texture").grid(row=0, column=0, padx=8, pady=5, sticky="w")
        for column, name in enumerate(("Left", "Right"), 1):
            ttk.Label(dialog, text=name).grid(row=0, column=column, padx=8)
        entries = [{}, {}]
        for row, (label, key, _) in enumerate(FIELDS, 1):
            ttk.Label(dialog, text=label).grid(row=row, column=0, padx=8, sticky="w")
            for column, state in enumerate(self.manual_pair, 1):
                entry = ttk.Entry(dialog, width=9)
                entry.insert(0, str(state[key]))
                entry.grid(row=row, column=column, padx=6, pady=2)
                entries[column - 1][key] = entry
        level_entries = {}
        level_fields = (
            ("Shared ramp start (%)", "start"),
            ("Shared ramp end (%)", "end"),
            ("Shared ramp duration (s)", "seconds"),
        )
        for row, (label, key) in enumerate(level_fields, len(FIELDS) + 1):
            ttk.Label(dialog, text=label).grid(row=row, column=0, padx=8, sticky="w")
            entry = ttk.Entry(dialog, width=9)
            entry.insert(0, str(getattr(self.levels, key)))
            entry.grid(row=row, column=1, padx=6, pady=2)
            level_entries[key] = entry

        def apply():
            try:
                pair = tuple(
                    dict(manual_state(), **{key: float(entry.get()) for key, entry in lane.items()})
                    for lane in entries
                )
                levels = {key: float(entry.get()) for key, entry in level_entries.items()}
                preset = self.preset_store.active()
                for lane in pair:
                    if any(not math.isfinite(lane[key]) or lane[key] < 0 for _, key, _ in FIELDS):
                        raise ValueError("Texture values must be finite and nonnegative.")
                    if not preset.frequency_min_hz <= lane["freq"] <= preset.frequency_max_hz:
                        raise ValueError("Carrier must be inside the selected preset frequency range.")
                    if lane["fmDepth"] > min(
                        lane["freq"] - preset.frequency_min_hz,
                        preset.frequency_max_hz - lane["freq"],
                    ):
                        raise ValueError("FM must keep the carrier inside the preset frequency range.")
                    if max(lane["amDepth"], lane["secondaryAmDepth"]) > 100:
                        raise ValueError("AM depths must be 0–100%.")
                if any(
                    not math.isfinite(value) or value < 0 or (key != "seconds" and value > 100)
                    for key, value in levels.items()
                ):
                    raise ValueError("Ramp levels must be 0–100%, with a nonnegative duration.")
            except ValueError as error:
                messagebox.showerror("Check texture and levels", str(error), parent=dialog)
                return
            self.manual_pair = pair
            self.levels = replace(self.levels, **levels)
            self._update_position()
            dialog.destroy()

        ttk.Button(dialog, text="Apply", command=apply).grid(
            row=len(FIELDS) + len(level_fields) + 1, column=0, columnspan=3, pady=8
        )

    def _clamp_base_volume(self, state):
        state = dict(state)
        if not state or state.get("active") is False:
            return state
        preset = self.preset_store.active()
        for key in ("volume", "rampTarget"):
            if key in state:
                state[key] = min(preset.volume_max, max(preset.volume_min, float(state[key])))
        return state

    # -------------------------------------------------------------------------
    # Heart Tempo & Blinded Commissioning
    # -------------------------------------------------------------------------
    def _heart_tempo_states(
        self, left: dict, right: dict, observed: dict | None = None
    ) -> tuple[dict, dict]:
        """Override only headphone primary AM rate when explicitly enabled."""
        if not self.bridge:
            return dict(left), dict(right)
        heart = dict(observed or self.bridge.state.heart_tempo())
        if self.commissioning_condition is not None:
            _name, ratio = self.commissioning_condition
            if ratio is None:
                return dict(left), dict(right)
            if heart.get("fresh"):
                heart["ratio"] = ratio
                heart["target_cpm"] = float(heart["bpm"]) * ratio
            return apply_heart_tempo(
                left, right, heart, enabled=True, preset=self.preset_store.active(), target="right"
            )
        if self.heart_tempo_ratio_override is not None and heart.get("fresh"):
            heart["ratio"] = self.heart_tempo_ratio_override
            heart["target_cpm"] = float(heart["bpm"]) * self.heart_tempo_ratio_override
        return apply_heart_tempo(
            left,
            right,
            heart,
            enabled=bool(self.heart_tempo_enabled.get()),
            preset=self.preset_store.active(),
            target=self.heart_tempo_target.get(),
        )

    def _open_commissioning(self) -> None:
        if self.commissioning_window and self.commissioning_window.winfo_exists():
            self.commissioning_window.lift()
            return
        window = tk.Toplevel(self)
        self.commissioning_window = window
        window.title("Heart-tempo blinded headphone test")
        window.geometry("560x430")
        window.transient(self)
        window.protocol("WM_DELETE_WINDOW", self._close_commissioning)

        ttk.Label(window, text="Signal Lab blinded A/B/C test", style="Header.TLabel").pack(
            anchor="w", padx=16, pady=(16, 4)
        )
        ttk.Label(
            window,
            text="Three randomized conditions: authored tempo, right-only heart 1:1 and right-only 90% relief.\n"
            "The left lane remains authored throughout.",
            justify="left",
        ).pack(anchor="w", padx=16)
        self.trial_status = ttk.Label(
            window,
            text="Ready — connect fresh heart telemetry and arm the headphone monitor.",
            wraplength=520,
        )
        self.trial_status.pack(fill="x", padx=16, pady=12)

        ratings = ttk.LabelFrame(window, text="Rate the current hidden condition (0–10)", padding=10)
        ratings.pack(fill="x", padx=16, pady=6)
        self.trial_ratings: dict[str, tk.IntVar] = {}
        for row, key in enumerate(("movement", "smoothness", "synchrony", "comfort")):
            ttk.Label(ratings, text=key.title(), width=14).grid(row=row, column=0, sticky="w")
            var = tk.IntVar(value=5)
            self.trial_ratings[key] = var
            ttk.Scale(ratings, from_=0, to=10, variable=var, length=300).grid(
                row=row, column=1, sticky="ew", padx=8
            )
            value = ttk.Label(ratings, text="5", width=3)
            value.grid(row=row, column=2)
            var.trace_add("write", lambda *_a, v=var, out=value: out.configure(text=str(round(v.get()))))
        ratings.columnconfigure(1, weight=1)

        buttons = ttk.Frame(window, padding=16)
        buttons.pack(fill="x")
        self.trial_start_button = ttk.Button(
            buttons, text="Start blinded set", command=self._start_commissioning
        )
        self.trial_start_button.pack(side="left")
        self.trial_record_button = ttk.Button(
            buttons,
            text="Record rating and continue",
            command=self._record_commissioning,
            state="disabled",
        )
        self.trial_record_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Cancel", command=self._close_commissioning).pack(side="right")

    def _start_commissioning(self) -> None:
        if not self.bridge or not self.bridge.state.heart_tempo().get("fresh"):
            messagebox.showerror("Cannot start test", "Fresh Heart Phase Lab telemetry is required.")
            return
        if not self.headphone_monitor.armed or not self.playing or self._is_mp3_mode():
            messagebox.showerror("Cannot start test", "Arm the synth headphone monitor and press Play first.")
            return
        self.heart_tempo_enabled.set(False)
        self.commissioning_order = [
            ("Authored tempo", None),
            ("Right-only heart tempo 1:1", 1.0),
            ("Right-only relief tempo 90%", 0.9),
        ]
        random.SystemRandom().shuffle(self.commissioning_order)
        self.commissioning_rows = []
        self.commissioning_index = 0
        self.trial_start_button.configure(state="disabled")
        self.trial_record_button.configure(state="normal")
        self._apply_commissioning_condition()
        self._write_log("BLINDED HEART-TEMPO set started | 3 randomized headphone-only conditions")

    def _apply_commissioning_condition(self) -> None:
        self.commissioning_condition = self.commissioning_order[self.commissioning_index]
        for var in self.trial_ratings.values():
            var.set(5)
        self.trial_status.configure(
            text=f"Hidden condition {self.commissioning_index + 1} of 3 is active. Listen as long as needed, then rate it."
        )
        left, right = self._monitor_states()
        if left and right:
            self.headphone_monitor.update_states(left, right, HEART_TEMPO_RESPONSE_SECONDS)

    def _record_commissioning(self) -> None:
        if self.commissioning_condition is None:
            return
        heart = self.bridge.state.heart_tempo() if self.bridge else {}
        name, ratio = self.commissioning_condition
        self.commissioning_rows.append({
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trial": self.commissioning_index + 1,
            "condition": name,
            "ratio": "authored" if ratio is None else ratio,
            "bpm": heart.get("bpm", ""),
            **{key: round(var.get()) for key, var in self.trial_ratings.items()},
        })
        self.commissioning_index += 1
        if self.commissioning_index < len(self.commissioning_order):
            self._apply_commissioning_condition()
            return
        self._finish_commissioning()

    def _finish_commissioning(self) -> None:
        self.commissioning_condition = None
        left, right = self._monitor_states()
        if left and right:
            self.headphone_monitor.update_states(left, right, HEART_TEMPO_RESPONSE_SECONDS)
        COMMISSIONING_ROOT.mkdir(exist_ok=True)
        destination = COMMISSIONING_ROOT / f"heart-tempo-{time.strftime('%Y%m%d-%H%M%S')}.csv"
        with destination.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(self.commissioning_rows[0]))
            writer.writeheader()
            writer.writerows(self.commissioning_rows)
        reveal = "\n".join(
            f"{row['trial']}. {row['condition']} — movement {row['movement']}, smoothness {row['smoothness']}, "
            f"synchrony {row['synchrony']}, comfort {row['comfort']}"
            for row in self.commissioning_rows
        )
        self.trial_status.configure(text=f"Set complete and saved.\n\n{reveal}")
        self.trial_record_button.configure(state="disabled")
        self.trial_start_button.configure(text="Start another set", state="normal")
        self._write_log(f"BLINDED HEART-TEMPO set complete | results={destination}")

    def _close_commissioning(self) -> None:
        self.commissioning_condition = None
        self.commissioning_order = []
        self.commissioning_index = -1
        left, right = self._monitor_states()
        if self.headphone_monitor.armed and live_active:
            self.headphone_monitor.update_states(left, right, HEART_TEMPO_RESPONSE_SECONDS)
        if self.commissioning_window and self.commissioning_window.winfo_exists():
            self.commissioning_window.destroy()
        self.commissioning_window = None

    def _heart_tempo_changed(self) -> None:
        self.heart_tempo_ratio_override = None
        enabled = bool(self.heart_tempo_enabled.get())
        self._write_log(
            "HEART TEMPO headphone primary movement enabled"
            if enabled
            else "HEART TEMPO disabled; returning smoothly to authored primary movement"
        )
        left, right = self._monitor_states()
        if self.headphone_monitor.armed and live_active:
            self.headphone_monitor.update_states(
                left, right, transition_seconds=HEART_TEMPO_RESPONSE_SECONDS
            )
        self._update_heart_tempo_status()

    def _update_heart_tempo_status(self) -> None:
        if not self.bridge:
            return
        heart = self.bridge.state.heart_tempo()
        if not self.heart_tempo_enabled.get():
            if heart.get("fresh"):
                self.heart_tempo_status.configure(
                    text=f"READY {heart['bpm']:.1f} bpm · target {heart['target_cpm']:.1f} cpm — DISABLED",
                    foreground="#885500",
                )
            else:
                self.heart_tempo_status.configure(
                    text="DISABLED — awaiting fresh Heart Phase Lab telemetry", foreground="#8b3a3a"
                )
            return
        if heart.get("fresh"):
            target_hz = float(heart["target_cpm"]) / 60.0
            self.heart_tempo_status.configure(
                text=f"ACTIVE {heart['bpm']:.1f} bpm × {heart['ratio']:.2f} = {heart['target_cpm']:.1f} cpm ({target_hz:.3f} Hz)",
                foreground="#176b32",
            )
        else:
            self.heart_tempo_status.configure(
                text="ENABLED BUT STALE — authored primary movement retained", foreground="#a02b2b"
            )

    # -------------------------------------------------------------------------
    # Reference JSON, Balance Script & Video Clock Sync
    # -------------------------------------------------------------------------
    def _open_json(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self,
            title="Open Signal Lab JSON session",
            initialdir=str(self.session.path.parent if self.session else REFERENCE_ROOT),
            filetypes=[("JSON sessions", "*.json"), ("All files", "*.*")],
        )
        if filename:
            self._load_path(Path(filename))

    def _load_selected(self) -> None:
        index = self.session_box.current()
        if 0 <= index < len(self.paths):
            self._load_path(self.paths[index])

    def _open_balance(self) -> None:
        filename = filedialog.askopenfilename(
            parent=self,
            title="Open stereo balance funscript",
            filetypes=[("Funscript", "*.funscript *.json"), ("All files", "*.*")],
        )
        if not filename:
            return
        path = Path(filename)
        try:
            self.balance_curve = BalanceCurve.load(path)
        except (OSError, ValueError) as error:
            messagebox.showerror("Cannot load balance funscript", str(error), parent=self)
            return
        self.balance_name = path.name
        self.balance_auto_resource = None
        self._draw_balance()
        self._update_balance()
        self._update_position()

    def _clear_balance(self) -> None:
        self.balance_curve = None
        self.balance_auto_resource = None
        self.balance_notice = "No balance funscript"
        self._draw_balance()
        self._update_position()

    def _load_video_balance(self, resource) -> None:
        self.balance_curve = None
        self.balance_auto_resource = resource
        try:
            path = matching_funscript(resource)
            if path is not None:
                self.balance_curve = BalanceCurve.load(path)
                self.balance_name = path.name
            else:
                self.balance_notice = "No matching funscript · open one manually"
        except (OSError, ValueError, OverflowError) as error:
            self.balance_notice = f"Could not load matching funscript · {error}"
        self._draw_balance()
        self._update_balance()

    def _refresh_video_fields_state(self) -> None:
        is_vlc = self.video_source.get() == "VLC"
        state = "normal" if is_vlc else "disabled"
        self.video_password_entry.configure(state=state)
        self.video_password_label.configure(foreground="#1a1a1a" if is_vlc else "#8a96a0")

    def _video_defaults(self, _event=None) -> None:
        player = self.video_source.get()
        self.video_port.delete(0, "end")
        self.video_port.insert(0, str(default_port(player)))
        self._refresh_video_fields_state()
        self._schedule_output_save()
        self._reconnect_video_if_enabled()

    def _reconnect_video_if_enabled(self, _event=None) -> None:
        if self.follow_video_enabled.get():
            self._follow_video()

    def _follow_video_toggled(self) -> None:
        if self.follow_video_enabled.get():
            self._follow_video()
        else:
            self._disconnect_video()

    def _sync_offset_changed(self) -> None:
        try:
            clamped = clamp_sync_offset_ms(self.video_sync_offset_ms.get())
        except tk.TclError:
            clamped = 0
        self.video_sync_offset_ms.set(clamped)
        if self.video_clock is not None:
            self.video_clock.set_sync_offset_ms(clamped)
        self._schedule_output_save()

    def _reset_sync_offset(self) -> None:
        self.video_sync_offset_ms.set(0)
        self._sync_offset_changed()

    def _follow_video(self) -> None:
        try:
            port = int(self.video_port.get())
            host = self.video_host.get().strip()
            if not host or not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self.follow_video_enabled.set(False)
            self.video_status.configure(text="Enter a host and a valid port")
            return
        self._stop_video_clock_only()
        self.playing = False
        self.headphone_monitor.pause()
        offset_ms = clamp_sync_offset_ms(self.video_sync_offset_ms.get())
        self.video_sync_offset_ms.set(offset_ms)
        player = self.video_source.get()
        password = self.video_password.get() if player == "VLC" else ""
        self.follow_video_enabled.set(True)
        if player == "MFP":
            self.mfp_receiver = MfpReceiver(
                host,
                port,
                on_log=lambda msg: self.after(0, lambda m=msg: self._write_log(m)),
            )
            if self.mfp_receiver.error:
                err = self.mfp_receiver.error
                self.mfp_receiver.close()
                self.mfp_receiver = None
                self.follow_video_enabled.set(False)
                self.video_status.configure(text=err)
                self._update_clock_badge("Clock: MFP error", "#a02b2b")
                return
            self.video_status.configure(text=f"Listening for MFP on ws://{host}:{port}/ws")
            self._update_clock_badge("Clock: MFP (listening)", "#1f6f8b")
            self._write_log(f"MFP WEBSOCKET listening on ws://{host}:{port}/ws")
        else:
            self.video_clock = VideoClock(player, host, port, password=password, sync_offset_ms=offset_ms)
            self.video_status.configure(text=f"Waiting for {player}…")
            self._update_clock_badge(f"Clock: {player} (waiting)", "#946520")
        self._schedule_output_save()

    def _stop_video_clock_only(self) -> None:
        if self.mfp_receiver is not None:
            self.mfp_receiver.close()
            self.mfp_receiver = None
            self.playing = False
            self.headphone_monitor.pause()
        if self.video_clock is not None:
            self.video_clock.stop.set()
            self.video_clock = None
            self.video_resource = None
            self.playing = False
            self.headphone_monitor.pause()
            self.headphone_monitor.clear_external_clock()

    def _disconnect_video(self) -> None:
        self._stop_video_clock_only()
        self.follow_video_enabled.set(False)
        self.video_status.configure(text="Internal clock")
        self._update_clock_badge("Clock: Internal", "#36536b")

    def _follow_tick(self, now) -> None:
        tick = self.video_clock.latest
        player = self.video_clock.player
        if tick is None or now - tick.received > 1.8:
            self.playing = False
            self.headphone_monitor.pause()
            self.video_status.configure(text=f"Waiting for {player} clock · paused")
            self._update_clock_badge(f"Clock: {player} · waiting", "#946520")
            return

        position = self.video_clock.effective_position_ms(tick, now)
        self.position_ms = position
        self.playing = tick.playing

        video_changed = self.video_resource is not None and self.video_resource != tick.resource
        if video_changed:
            # Stay following & keep monitor armed, auto-load new sidecars, and engage 10s safety ramp from 0%.
            self.video_resource = tick.resource
            self.headphone_monitor.trigger_safety_ramp(MEDIA_SAFETY_RAMP_SECONDS)
            self.orchestra.reset()
            self._load_video_balance(tick.resource)
            if self._is_mp3_mode():
                self._load_video_mp3(tick.resource, keep_armed=True)
            self._write_log(
                f"VIDEO CHANGED → {Path(tick.resource).name or tick.resource} | "
                f"monitor kept armed | {MEDIA_SAFETY_RAMP_SECONDS:g}s safety ramp from 0%"
            )
        elif self.video_resource is None:
            self.video_resource = tick.resource
            if self.balance_curve is None or self.balance_auto_resource is not None:
                self._load_video_balance(tick.resource)
            if self._is_mp3_mode() and (self.mp3_track is None or self.mp3_auto_resource is not None):
                self._load_video_mp3(tick.resource, keep_armed=True)

        if self._is_mp3_mode():
            self.headphone_monitor.sync_audio_clock(position, tick.rate, external_clock=True, now=now)

        if not self.playing:
            self.headphone_monitor.pause()
        offset_ms = self.video_clock.sync_offset_ms
        offset_note = f" ({offset_ms:+d} ms)" if offset_ms else ""
        rate_note = f" · {tick.rate:.2f}×" if abs(tick.rate - 1.0) > 0.01 else ""
        state_word = "playing" if self.playing else "paused"
        self.video_status.configure(text=f"{player} · {state_word}{rate_note}{offset_note}")
        self._update_clock_badge(
            f"Clock: {player} · {state_word}{offset_note}",
            "#176b32" if self.playing else "#946520",
        )
        self._update_position()
        if self.playing:
            self.headphone_monitor.resume()

    def _follow_mfp_tick(self, now: float) -> None:
        assert self.mfp_receiver is not None
        if self.mfp_receiver.error:
            self.playing = False
            self.headphone_monitor.pause()
            self.video_status.configure(text=self.mfp_receiver.error)
            self._update_clock_badge("Clock: MFP error", "#a02b2b")
            return
        vol_cfg = self._volume_response_config()
        mfp_delay = vol_cfg.lookahead_s if (self._is_orchestra_mode() and self.mfp_lookahead_enabled.get()) else 0.0
        snap = self.mfp_receiver.snapshot(reverse=bool(self.reverse_funscript.get()), lookahead_s=mfp_delay, now=now)
        self.playing = snap.active
        if snap.active:
            self.video_status.configure(
                text=f"MFP · live · L0 {snap.position:.0f}% · {snap.stroke_hz:.2f} Hz · {snap.packet_count} pkts"
            )
            self._update_clock_badge(f"Clock: MFP · L0 {snap.position:.0f}%", "#176b32")
            self.headphone_monitor.resume()
        elif snap.connected:
            self.video_status.configure(text=f"MFP · connected (idle) · L0 {snap.position:.0f}%")
            self._update_clock_badge("Clock: MFP · idle", "#946520")
            self.headphone_monitor.pause()
        else:
            self.video_status.configure(text=f"Listening for MFP on {self.mfp_receiver.url}")
            self._update_clock_badge("Clock: MFP (listening)", "#1f6f8b")
            self.headphone_monitor.pause()
        self._update_position(set_scale=False)

    def _balance_position(self, position_ms):
        pos = self.balance_curve.position(position_ms, self.balance_interpolation.get())
        return 100.0 - pos if self.reverse_funscript.get() else pos

    def _change_balance_interpolation(self, _event=None):
        self._draw_balance()
        self._update_position()

    def _show_motion_comparison(self):
        window = self.motion_comparison_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            window.recenter()
        else:
            self.motion_comparison_window = MotionComparison(self)

    def _draw_balance(self) -> None:
        canvas = self.balance_canvas
        canvas.delete("all")
        window = self.motion_comparison_window
        if window is not None and window.winfo_exists():
            window.redraw()
        show_position = self.balance_view.get() == "Funscript position"
        self.balance_legend.configure(
            text=(
                "White: authored position (0 = left, 100 = right)"
                if show_position
                else "Green: Left (A)    Orange: Right (B) · before trim/ramp"
            )
        )
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 80:
            return
        canvas.create_text(4, 10, anchor="w", text="100%", fill="#c2cdd6")
        canvas.create_text(4, height - 10, anchor="w", text="0%", fill="#c2cdd6")
        canvas.create_line(38, height / 2, width - 8, height / 2, fill="#40515e", dash=(3, 4))
        if self.balance_curve:
            duration = max(
                1,
                self.balance_curve.times[-1],
                self._duration(),
                self.session.duration_ms if self.session else 0,
            )
            coords = [[]] if show_position else [[], []]
            for index in range(401):
                part = index / 400
                pos = self._balance_position(round(duration * part))
                values = (pos / 100,) if show_position else self._crossover_gains(pos)
                for lane, gain in enumerate(values):
                    coords[lane].extend((38 + (width - 46) * part, height - 10 - (height - 20) * gain))
            colors = ("#e2edf4",) if show_position else ("#55dfbc", "#ffb572")
            for points, colour in zip(coords, colors):
                canvas.create_line(*points, fill=colour, width=2)
        self._update_balance()

    def _update_balance(self) -> None:
        canvas = self.balance_canvas
        canvas.delete("playhead")
        window = self.motion_comparison_window
        if window is not None and window.winfo_exists():
            window.update_playhead()
        mode = self.texture_mode.get()
        if self._can_calibrate() and self.calibration.get():
            source = "Calibration"
        elif mode == "MP3 File":
            source = f"MP3 · {self.mp3_track.path.name}" if self.mp3_track else "MP3 · no file loaded"
        elif mode == "Gwendolyn":
            source = (
                "Director" if self.director_texture or self.reference_lanes else "Waiting for Director"
            )
        elif mode == "Funscript Orchestra":
            source = (
                f"Funscript Orchestra · {self.orchestra.style.label} · {self.balance_name}"
                if self.balance_curve
                else f"Funscript Orchestra · {self.orchestra.style.label} · load a .funscript"
            )
        elif mode == "Funscript + JSON":
            source = self.session.path.name if self.session else "Choose a texture JSON"
        elif mode == "Reference JSON":
            source = self.session.path.name if self.session else "Choose a texture JSON"
        else:
            source = "Manual"
        if self.session and mode not in ("Reference JSON", "Funscript + JSON", "MP3 File", "Funscript Orchestra"):
            source += f" · {self.session.path.name} loaded (select Reference JSON to play)"

        apply_curve = bool(self.balance_curve) and (
            (not self._is_mp3_mode() or self.mp3_apply_balance.get())
            and (not self._is_orchestra_mode() or self.orchestra_apply_balance.get())
            and (self.texture_mode.get() != "Funscript + JSON" or self.json_apply_balance.get())
        )
        script = f"{self.balance_notice} · {self.balance_shape.get()} inactive"
        balance = (1.0, 1.0)
        mfp_pan_active = False
        if self.mfp_receiver is not None:
            vol_cfg = self._volume_response_config()
            mfp_delay = vol_cfg.lookahead_s if (self._is_orchestra_mode() and self.mfp_lookahead_enabled.get()) else 0.0
            mfp_snap = self.mfp_receiver.snapshot(
                reverse=bool(self.reverse_funscript.get()),
                lookahead_s=mfp_delay,
            )
            if mfp_snap.active:
                use_mfp_pan = (
                    (not self._is_mp3_mode() or self.mp3_apply_balance.get())
                    and (not self._is_orchestra_mode() or self.orchestra_apply_balance.get())
                    and (self.texture_mode.get() != "Funscript + JSON" or self.json_apply_balance.get())
                )
                if use_mfp_pan:
                    balance = self._crossover_gains(mfp_snap.position)
                    script = f"MFP L0 ({mfp_snap.position:.0f}%) · {self.balance_shape.get()}"
                    mfp_pan_active = True
        if not mfp_pan_active:
            if apply_curve:
                position = self._balance_position(self.position_ms)
                balance = self._crossover_gains(position)
                script = f"{self.balance_name} · {self.balance_shape.get()} · {self.balance_interpolation.get()}"
            else:
                balance = (1.0, 1.0)
                if self.balance_curve and self._is_mp3_mode() and not self.mp3_apply_balance.get():
                    script = f"{self.balance_name} · bypassed for MP3 (trims still active)"
                elif self.balance_curve and self._is_orchestra_mode() and not self.orchestra_apply_balance.get():
                    script = f"{self.balance_name} · driving orchestral synth (both lanes full; trims active)"
        effective = self.levels.apply(balance, self.position_ms)
        self.headphone_monitor.set_balance(effective)
        self.balance_label.configure(
            text=f"Source: {source}\nBalance: {script} · After trim/ramp L {effective[0]:.0%} / R {effective[1]:.0%}"
        )
        if not self.balance_curve:
            return
        width = canvas.winfo_width()
        if width >= 80:
            duration = max(
                1,
                self.balance_curve.times[-1],
                self._duration(),
                self.session.duration_ms if self.session else 0,
            )
            x = 38 + (width - 46) * min(1, self.position_ms / duration)
            canvas.create_line(x, 4, x, canvas.winfo_height() - 4, fill="#55dfbc", width=2, tags="playhead")

    def _crossover_gains(self, position):
        shape = self.balance_shape.get()
        if shape == "Custom":
            return tuple(evaluate(curve, position / 100) for curve in self.custom_crossover)
        return gains(position, shape)

    def _edit_crossover(self):
        if self.crossover_editor and self.crossover_editor.window.winfo_exists():
            self.crossover_editor.window.lift()
            return
        self.crossover_editor = CrossoverEditor(
            self,
            self.custom_crossover,
            self._activate_crossover,
            lambda: self._balance_position(self.position_ms) if self.balance_curve else None,
        )

    def _activate_crossover(self, curves):
        self.custom_crossover = curves
        self.balance_shape.set("Custom")
        self._crossover_selected()

    def _crossover_selected(self, _event=None):
        self._draw_balance()
        self._update_balance()
        self._schedule_output_save()

    def _load_path(self, path: Path) -> None:
        try:
            session = load_session(path)
            if not session.left or not session.right or session.duration_ms <= 0:
                raise ValueError("A session must contain left and right timelines with a positive duration.")
        except Exception as exc:
            messagebox.showerror("Cannot load session", f"{path}\n\n{exc}", parent=self)
            return
        # Keep the monitor armed across JSON switches, but always ramp safely from 0% over 10s.
        if not self._is_mp3_mode():
            self.headphone_monitor.trigger_safety_ramp(MEDIA_SAFETY_RAMP_SECONDS)
        self.session = session
        if path not in self.paths:
            self.paths.append(path)
        self.session_box.configure(values=[p.stem for p in self.paths])
        self.session_box.current(self.paths.index(path))
        self.director_display_active = self.texture_mode.get() == "Gwendolyn"
        if getattr(self, "bridge", None):
            self.bridge.state.modulation.stop()
        if self.video_clock is None and not self._is_mp3_mode():
            self.position_ms = 0
        self.meta.configure(
            text=(
                f"Driver: {self.session.driver_name or 'Unknown'}   •   "
                f"{self.session.comments or self.session.path.stem}   •   "
                f"{clock(self.session.duration_ms)}   •   "
                f"Left {len(self.session.left)} events   •   Right {len(self.session.right)} events"
            )
        )
        self._draw_timeline()
        self._draw_balance()
        self._update_position()
        self._write_log(
            f"LOADED {self.session.path.name} | duration={clock(self.session.duration_ms)} | "
            f"{MEDIA_SAFETY_RAMP_SECONDS:g}s safety ramp from 0%"
        )
        self._publish_live_state()

    # -------------------------------------------------------------------------
    # Reference Timeline Canvas
    # -------------------------------------------------------------------------
    def _selected_reference_parameters(self):
        return [
            (name, *REFERENCE_PARAMETERS[name], color)
            for name, color in zip(REFERENCE_PARAMETERS, REFERENCE_COLORS)
            if self.reference_selected[name].get()
        ]

    def _draw_timeline(self) -> None:
        c = self.canvas
        c.delete("all")
        width = max(c.winfo_width(), 100)
        duration = max(1, self._reference_duration())
        selected = self._selected_reference_parameters()
        for lane, y in (("LEFT (A)", 18), ("RIGHT (B)", 145)):
            c.create_text(12, y, anchor="w", fill="#dce6ef", text=lane, font=("Segoe UI", 10, "bold"))
        for y in (38, 165):
            c.create_rectangle(12, y, width - 12, y + 88, outline="#384653", fill="#17212b")
        if not self.session:
            self._draw_playhead()
            return
        chart_left = 52
        for name, key, unit, _, color in selected:
            lanes = self.session.left, self.session.right
            values = [
                value
                for events in lanes
                for event in events
                if (value := reference_value(event.message, key)) is not None
            ]
            if not values:
                continue
            low = min(values) if key == "freq" else min(0, min(values))
            high = max(values)
            if low == high:
                low, high = low - 1 if low else 0, high + 1
            for events, base_y in zip(lanes, (126, 253)):
                if len(selected) == 1:
                    for level, y in ((high, base_y - 78), (low, base_y - 4)):
                        c.create_text(chart_left - 5, y, anchor="e", text=f"{level:g}", fill="#a8bac7")
                        c.create_line(chart_left, y, width - 12, y, fill="#324456")
                for index, event in enumerate(events):
                    value = reference_value(event.message, key)
                    if value is None:
                        continue
                    end = events[index + 1].time_ms if index + 1 < len(events) else duration
                    x = chart_left + (width - chart_left - 12) * event.time_ms / duration
                    end_x = chart_left + (width - chart_left - 12) * end / duration
                    y = base_y - 4 - (value - low) / (high - low) * 74
                    c.create_line(x, y, end_x, y, fill=color, width=2, tags="reference_trace")
                    if index + 1 < len(events):
                        next_value = reference_value(events[index + 1].message, key)
                        if next_value is not None and next_value != value:
                            next_y = base_y - 4 - (next_value - low) / (high - low) * 74
                            c.create_line(end_x, y, end_x, next_y, fill=color, tags="reference_trace")
        self._draw_playhead()

    def _draw_playhead(self) -> None:
        self.canvas.delete("playhead")
        self.canvas.delete("reference_readout")
        duration = self._reference_duration()
        if duration:
            width = max(self.canvas.winfo_width(), 100)
            x = 52 + (width - 64) * min(1, self.position_ms / duration)
            self.canvas.create_line(x, 32, x, 258, fill="#f4e04d", width=2, tags="playhead")
        if not self.session:
            self.reference_readout.configure(text="")
            return
        selected = self._selected_reference_parameters()
        lanes = self.session.left, self.session.right
        states = [state_at(events, self.position_ms) for events in lanes]
        lines = []
        for name, key, unit, shape, color in selected:
            readings = []
            for state in states:
                value = reference_value(state, key)
                text = "—" if value is None else f"{value:g} {unit}"
                if shape and state and state.get(shape):
                    text += f" {state[shape]}"
                readings.append(text)
            lines.append(f"{name}  A {readings[0]} / B {readings[1]}")
        self.reference_readout.configure(text="   |   ".join(lines))
        if selected:
            width = max(self.canvas.winfo_width(), 100)
            for i, (name, *_, color) in enumerate(selected):
                x = 95 + i * (width - 105) / len(selected)
                if (width - 105) / len(selected) > 56:
                    self.canvas.create_text(x, 18, anchor="w", text=name, fill=color, tags="reference_readout")

    def _reference_duration(self) -> int:
        return max(self._duration(), self.session.duration_ms if self.session else 0)

    def _seek_canvas(self, event: tk.Event) -> None:
        if not self._duration() or self.video_clock is not None:
            return
        fraction = min(1.0, max(0.0, (event.x - 52) / max(1, self.canvas.winfo_width() - 64)))
        self.position_ms = min(self._duration(), int(self._reference_duration() * fraction))
        if self._is_mp3_mode():
            self.headphone_monitor.seek_audio(self.position_ms)
        self._update_position()

    def _scrubbed(self, value: str) -> None:
        if self._duration() and self.video_clock is None:
            self.position_ms = int(float(value))
            if self._is_mp3_mode():
                self.headphone_monitor.seek_audio(self.position_ms)
            self._update_position(set_scale=False)

    # -------------------------------------------------------------------------
    # Transport, Emergency Neutral & Main Tick
    # -------------------------------------------------------------------------
    def _seek_by(self, delta_seconds: float) -> None:
        if self.video_clock is not None:
            self.video_status.configure(text="Use seek in the video player")
            return
        duration = self._duration()
        target = max(0, int(round(self.position_ms + delta_seconds * 1000.0)))
        if duration:
            target = min(duration, target)
        self.position_ms = target
        if self._is_mp3_mode():
            self.headphone_monitor.seek_audio(self.position_ms)
        self._update_position()

    def _toggle(self) -> None:
        if self.video_clock is not None:
            self.video_status.configure(text="Use Play / Pause in the video player")
            return
        duration = self._duration()
        mode = self.texture_mode.get()
        if mode in ("Reference JSON", "Funscript + JSON") and not duration:
            return
        if mode == "MP3 File" and self.mp3_track is None:
            return
        if duration and self.position_ms >= duration and mode in ("Reference JSON", "Funscript + JSON", "MP3 File", "Funscript Orchestra"):
            self.position_ms = 0
            if mode == "MP3 File":
                self.headphone_monitor.seek_audio(0, crossfade=False)
        self._update_balance()
        self.playing = not self.playing
        if self.playing:
            if mode == "MP3 File":
                self.headphone_monitor.clear_external_clock()
            self.headphone_monitor.resume()
        else:
            self.headphone_monitor.pause()
        if self.headphone_monitor.armed:
            state = "PLAYING" if self.playing else "PAUSED"
            self.monitor_banner.configure(text=f"Monitor {self.monitor_gain.get():.0f}% · {state}")
            self.device_status.configure(text=f"LATCHED — MONITOR {state}", foreground="#176b32")
        self._publish_live_state()
        self.last_tick = time.monotonic()

    def _stop(self) -> None:
        self._disconnect_video()
        self.reference_rotation.enable(False)
        self._update_rotation()
        if self.bridge:
            self.bridge.state.modulation.stop()
        self.playing = False
        self.headphone_monitor.pause()
        self.position_ms = 0
        if self._is_mp3_mode():
            self.headphone_monitor.seek_audio(0, crossfade=False)
        self._update_position()
        self._write_log("STOP playback reset to 00:00")

    def _emergency_neutral(self) -> None:
        """Persistent top-bar safety mute: immediately stops, disarms, and neutralizes Director."""
        if self.bridge:
            self.bridge.state.neutral("Signal Lab Offline Neutral / Mute button")
        self._stop()
        self.headphone_monitor.disarm()
        self.monitor_button.configure(text="Arm monitor")
        self.monitor_banner.configure(
            text=f"Monitor {self.monitor_gain.get():.0f}% · DISARMED", foreground="#a02b2b"
        )
        self._write_log("EMERGENCY MUTE / OFFLINE NEUTRAL engaged | monitor disarmed")
        self._publish_live_state({}, {})

    def _pressure_stop(self):
        self._stop()
        self.headphone_monitor.disarm()
        self.monitor_button.configure(text="Arm monitor")

    def _tick(self) -> None:
        if self.close_request and Path(self.close_request).exists():
            self._close()
            return
        now = time.monotonic()
        try:
            pressure = self.headphone_monitor.pressure_control
            pressure.target()
            if pressure.fault and not self._pressure_fault_seen:
                self._pressure_fault_seen = True
                self._pressure_stop()
                self._write_log(pressure.fault)
            elif not pressure.fault:
                self._pressure_fault_seen = False

            if self.bridge:
                monitor = self.headphone_monitor.status()
                selected = self.device_latch.selected
                monitor["device"] = selected.label if selected else None
                if self._is_mp3_mode() or (
                    self.director_display_active
                    and self.director_texture is None
                    and not self.reference_lanes
                ):
                    self._publish_live_state()
                else:
                    self.bridge.state.update_live(
                        {"headphone_monitor": monitor, "monitor_state": self.monitor_state()}
                    )

            if self.headphone_monitor.last_error and self.headphone_monitor.last_error != self.monitor_error_seen:
                self.monitor_error_seen = self.headphone_monitor.last_error
                self.monitor_button.configure(text="Arm monitor")
                self.monitor_banner.configure(text="Monitor · OUTPUT ERROR", foreground="#a02b2b")
                self.device_status.configure(text=self.monitor_error_seen, foreground="#a02b2b")
                self._write_log(f"HEADPHONE MONITOR output error: {self.monitor_error_seen}")

            duration = self._duration()
            if self.mfp_receiver is not None:
                self._follow_mfp_tick(now)
            elif self.video_clock is not None:
                self._follow_tick(now)
            elif self.playing:
                if self._is_mp3_mode() and self.headphone_monitor.armed and self.mp3_track is not None:
                    self.position_ms = self.headphone_monitor.audio_position_ms()
                    if self.headphone_monitor.audio_eof():
                        self.position_ms = duration or self.position_ms
                        self.playing = False
                        self.headphone_monitor.pause()
                else:
                    self.position_ms += int((now - self.last_tick) * 1000)
                    if duration and self.position_ms >= duration and self.texture_mode.get() in ("Reference JSON", "Funscript + JSON", "MP3 File", "Funscript Orchestra"):
                        self.position_ms = duration
                        if self.bridge:
                            self.bridge.state.modulation.stop()
                        self.playing = False
                        self.headphone_monitor.pause()
                self._update_position()
            self._update_heart_tempo_status()
            self._refresh_monitor_status()
        except Exception as exc:
            if str(exc) != getattr(self, "_last_tick_error", None):
                self._last_tick_error = str(exc)
                self._write_log(f"TICK ERROR recovered: {exc}")
        finally:
            self.last_tick = now
            self.after(50, self._tick)

    def _duration(self) -> int:
        script = self.balance_curve.times[-1] if self.balance_curve else 0
        if self._is_mp3_mode():
            audio_dur = self.mp3_track.duration_ms if self.mp3_track else 0
            return max(script, audio_dur)
        reference = (
            self.session.duration_ms
            if self.session and self.texture_mode.get() in ("Reference JSON", "Funscript + JSON")
            else 0
        )
        return max(script, reference)

    def _update_position(self, set_scale: bool = True) -> None:
        duration = self._duration()
        self.position_label.configure(text=f"{clock(self.position_ms)} / {clock(duration)}")
        if set_scale:
            self.scrub.configure(to=max(1, duration, self.position_ms))
            self.scrub.set(self.position_ms)
        self._draw_playhead()
        self._update_balance()

        if self._is_mp3_mode():
            self._show_mp3_state()
            mon = self.headphone_monitor.status()
            gain = float(mon.get("gain_percent", 0.0)) * 2.0 if mon.get("audible") else 0.0
            self._draw_channel_meter(self.left_meter, level_pct=gain * (self.levels.left_trim / 100.0), freq_hz=None, active=bool(self.mp3_track and mon.get("audible")))
            self._draw_channel_meter(self.right_meter, level_pct=gain * (self.levels.right_trim / 100.0), freq_hz=None, active=bool(self.mp3_track and mon.get("audible")))
            self._publish_live_state({}, {})
            return

        left, right = self._monitor_states()
        live_active = bool(left and right)
        if live_active:
            self._last_live_states = (dict(left), dict(right))
        else:
            if self._is_orchestra_mode():
                self.orchestra.symphony.settle_to_rest()
            if self._last_live_states is not None:
                left, right = self._last_live_states
        if self.director_display_active:
            for lane in self.reference_lanes:
                self._reflect_reference_lane(lane, (left, right)[lane])
        self._show_state(self.left_state, left)
        self._show_state(self.right_state, right)
        is_paused = not self.playing
        self._draw_channel_meter(
            self.left_meter,
            level_pct=0.0 if is_paused else (float(left.get("volume") or 0.0) if left else 0.0),
            freq_hz=left.get("freq") if left else None,
            active=bool(not is_paused and left and left.get("active", True)),
        )
        self._draw_channel_meter(
            self.right_meter,
            level_pct=0.0 if is_paused else (float(right.get("volume") or 0.0) if right else 0.0),
            freq_hz=right.get("freq") if right else None,
            active=bool(not is_paused and right and right.get("active", True)),
        )
        if self.headphone_monitor.armed and live_active:
            if self._is_orchestra_mode():
                self.headphone_monitor.set_live_states(left, right)
            else:
                transition = 0.1 if self.texture_mode.get() in ("Reference JSON", "Funscript + JSON") else 1.0
                self.headphone_monitor.update_states(left, right, transition_seconds=transition)
        if self._is_orchestra_mode() and self.orchestra_last_frame is not None:
            fr = self.orchestra_last_frame
            self.texture_status.configure(
                text=f"Orchestra ({fr.style_label}) · L0 {fr.position:.0f}% · {fr.stroke_hz:.2f} Hz · energy {fr.energy:.0%}"
            )
        self._update_preset_slider_actuals(left)
        if self.symphony_panel is not None:
            self.symphony_panel.update_live_readouts()
        self._publish_live_state(left, right)

    def _show_mp3_state(self) -> None:
        if self.mp3_track is None:
            self.left_state.configure(text="External MP3 mode\nNo audio file loaded\nClick Open MP3… or enable Auto-load")
            self.right_state.configure(text="External MP3 mode\nSafety chain active:\n0–50% gain · L/R trims · Civet · Analyser")
            return
        info = self.mp3_track.info()
        status = self.headphone_monitor.status()
        drift = status.get("audio_drift_ms")
        rate = status.get("audio_rate")
        ramp_factor = float(status.get("safety_ramp_factor", 1.0))
        ramp_rem = float(status.get("safety_ramp_remaining_s", 0.0))
        drift_str = "—" if drift is None else f"{drift:+.1f} ms"
        rate_str = "1.000×" if rate is None else f"{rate:.3f}×"
        ramp_str = f"Ramping {ramp_factor * 100:.0f}% ({ramp_rem:.1f}s)" if ramp_factor < 0.999 else "100% (settled)"
        self.left_state.configure(
            text=(
                f"Source      External MP3 (Left channel)\n"
                f"File        {info['name']}\n"
                f"Format      {info['codec']}  {info['source_sample_rate']} Hz → 44100 Hz\n"
                f"Position    {clock(self.position_ms)} / {clock(int(info['duration_ms']))}\n"
                f"Trim        {self.levels.left_trim:.0f}%   Monitor {self.monitor_gain.get():.0f}%   Ramp {ramp_str}"
            )
        )
        self.right_state.configure(
            text=(
                f"Source      External MP3 (Right channel)\n"
                f"Clock sync  {'Video (' + self.video_clock.player + ')' if self.video_clock else 'Internal'}\n"
                f"Drift       {drift_str}   Rate {rate_str}\n"
                f"Balance     {'Funscript + trims' if (self.balance_curve and self.mp3_apply_balance.get()) else 'Trims only'}\n"
                f"Trim        {self.levels.right_trim:.0f}%   Hard seeks {status.get('audio_hard_seeks', 0)}"
            )
        )

    @staticmethod
    def _show_state(label: ttk.Label, state: dict | None) -> None:
        if not state:
            label.configure(text="Waiting for first event")
            return
        def _fmt(v, spec):
            try:
                return format(float(v), spec)
            except (TypeError, ValueError):
                return "—"
        label.configure(
            text=(
                f"Volume      {_fmt(state.get('volume'), '5.1f')}\n"
                f"Carrier     {_fmt(state.get('freq'), '6.1f')} Hz\n"
                f"AM          {str(state.get('amType', '—')):<4}  {_fmt(state.get('amFreq'), '5.2f')} Hz  depth {_fmt(state.get('amDepth'), '5.1f')}\n"
                f"Secondary   {str(state.get('secondaryAmType', '—')):<4}  {_fmt(state.get('secondaryAmFreq'), '5.2f')} Hz  depth {_fmt(state.get('secondaryAmDepth'), '5.1f')}\n"
                f"FM          {str(state.get('fmType', '—')):<4}  {_fmt(state.get('fmFreq'), '5.2f')} Hz  depth {_fmt(state.get('fmDepth'), '5.1f')}\n"
                f"Ramp        target {_fmt(state.get('rampTarget'), '5.1f')}  rate {_fmt(state.get('rampRate'), '4.1f')}"
            )
        )

    # -------------------------------------------------------------------------
    # Manual Preview, Offline Render & Logs
    # -------------------------------------------------------------------------
    def _preview_command(self) -> None:
        left, right = self._semantic_pair()
        reading = analyse_pair(left, right)
        lanes = " | ".join(
            f"{label} carrier={state['freq']:g}Hz AM={state['amFreq']:g}Hz/{state['amDepth']:g}% "
            f"2AM={state['secondaryAmFreq']:g}Hz/{state['secondaryAmDepth']:g}% "
            f"FM depth={state['fmDepth']:g}Hz"
            for label, state in (("L", left), ("R", right))
        )
        self._write_log(f"PREVIEW | {lanes} | texture={reading.texture} | AUDIO=DISABLED")

    def _semantic_pair(self) -> tuple[dict, dict]:
        return self._semantic_state(0), self._semantic_state(1)

    def _semantic_state(self, lane) -> dict:
        variables = self.control_vars if lane == 0 else self.right_control_vars
        return semantic_state(
            intensity=self.control_vars["intensity"].get(),
            preset=self.preset_store.active(),
            **{key: variables[key].get() for key in TEXTURE_SLIDER_FIELDS},
        )

    def _save_preview(self, payload: bytes, label: str) -> None:
        PREVIEW_ROOT.mkdir(exist_ok=True)
        filename = f"{time.strftime('%Y%m%d-%H%M%S')}-{label}.wav"
        destination = PREVIEW_ROOT / filename
        destination.write_bytes(payload)
        self._write_log(f"RENDERED {destination} | stereo PCM | preview gain=5% | NOT PLAYED")
        messagebox.showinfo("WAV preview rendered", f"Saved without playing:\n\n{destination}")

    def _render_semantic(self) -> None:
        try:
            left, right = self._semantic_pair()
            self._save_preview(render_states(left, right, duration_s=10.0), "semantic-preview")
        except Exception as exc:
            messagebox.showerror("Cannot render preview", str(exc))

    def _render_current(self) -> None:
        if not self.session:
            return
        try:
            payload = render_session(self.session, offset_s=self.position_ms / 1000.0, duration_s=10.0)
            self._save_preview(payload, "session-preview")
        except Exception as exc:
            messagebox.showerror("Cannot render preview", str(exc))

    def _write_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S ") + text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    # -------------------------------------------------------------------------
    # Director Bridge Server & Polling
    # -------------------------------------------------------------------------
    def _start_bridge(self) -> None:
        try:
            self.bridge = DirectorBridge(BRIDGE_HOST, BRIDGE_PORT, self.preset_store)
            self.bridge.state.reference_rotation = self.reference_rotation
            self.bridge.start()
            self._publish_live_state()
            host, port = self.bridge.address
            self.bridge_status.configure(
                text=f"READY  http://{host}:{port}  •  OFFLINE ONLY", foreground="#176b32"
            )
            self._write_log(f"DIRECTOR BRIDGE ready http://{host}:{port} | AUDIO=DISABLED")
        except OSError as exc:
            self.bridge = None
            self.bridge_status.configure(text="UNAVAILABLE — PORT IN USE", foreground="#a02b2b")
            self._write_log(f"DIRECTOR BRIDGE unavailable: {exc}")

    def _poll_director(self) -> None:
        if self.bridge:
            while True:
                try:
                    event = self.bridge.state.events.get_nowait()
                except Empty:
                    break
                if event.get("type") == "reference_texture":
                    if self._is_mp3_mode() or not self.playing or not self.rotate_references.get():
                        self._write_log("REFERENCE rotation skipped while MP3 active, paused, or disabled")
                        continue
                    lane = event["lane"]
                    self.director_texture_request_id = None
                    self.calibration_ended = self.calibration_ended or self.calibration.get()
                    self.calibration.set(False)
                    self.reference_receipt = {
                        "token": event["token"],
                        "lane": lane,
                        "name": event["session"].path.stem,
                    }
                    self.reference_lanes[0 if lane == "left" else 1] = event["session"]
                    left, right = self._monitor_states()
                    lane_index = 0 if lane == "left" else 1
                    self._reflect_reference_lane(lane_index, (left, right)[lane_index])
                    if self.headphone_monitor.armed:
                        self.headphone_monitor.update_states(left, right, transition_seconds=6.0)
                    self._show_state(self.left_state, left)
                    self._show_state(self.right_state, right)
                    self.texture_status.configure(text=f"Director reference active · {lane}")
                    self._write_log(
                        f"REFERENCE rotation | {lane} | {event['session'].path.name} | {clock(self.position_ms)}"
                    )
                    self._publish_live_state(left, right)
                elif event.get("type") == "command":
                    if self._is_mp3_mode():
                        self._write_log("DIRECTOR synth command ignored while external MP3 mode is active")
                        continue
                    if self.texture_mode.get() != "Gwendolyn":
                        self._write_log(
                            f"DIRECTOR synth command ignored while Source mode is {self.texture_mode.get()}"
                        )
                        continue
                    command = event["command"]
                    self.director_display_active = True
                    first_texture = self.director_texture is None
                    was_calibrating = self.calibration.get()
                    was_playing = bool(self.playing)
                    self.calibration_ended = self.calibration_ended or was_calibrating
                    self.calibration.set(False)
                    self.reference_receipt = None
                    self.reference_lanes.clear()
                    self.director_texture = command["left_signal"], command["right_signal"]
                    self.director_texture_request_id = command["request_id"]
                    intensities = (
                        float(command["left_semantic"]["intensity"]),
                        float(command["right_semantic"]["intensity"]),
                    )
                    if self._band_active():
                        if self.level_anchor is None:
                            self.level_anchor = intensities
                        if not self.level_hold:
                            self.level_offsets = [
                                intensity_offset(i, a) for i, a in zip(intensities, self.level_anchor)
                            ]
                            self.level_request_id = command["request_id"]
                    self.last_intensity = intensities
                    self._reflect_texture_sliders(0, command["left_semantic"])
                    self._reflect_texture_sliders(1, command["right_semantic"])
                    left, right = self._monitor_states()
                    self.texture_status.configure(text="Director texture active")
                    self._update_balance()
                    reading = command["perceptual"]
                    self._show_state(self.left_state, left)
                    self._show_state(self.right_state, right)
                    self._write_log(
                        f"DIRECTOR APPLIED OFFLINE id={command['request_id']} transition={command['transition_seconds']}s "
                        f"L={command['left_semantic']} R={command['right_semantic']} "
                        f"preset={command['preset_name']} character={reading['character']} energy_proxy={reading['energy']:.4f} "
                        f"| MONITOR={'ARMED' if self.headphone_monitor.armed else 'DISARMED'}"
                    )
                    if self.headphone_monitor.armed:
                        start_with_ramp = bool(first_texture and (not was_calibrating or not was_playing))
                        if start_with_ramp:
                            self.headphone_monitor.trigger_safety_ramp(MEDIA_SAFETY_RAMP_SECONDS)
                        transition = (
                            0.1 if first_texture and not was_calibrating else command["transition_seconds"]
                        )
                        self.headphone_monitor.update_states(left, right, transition)
                        if first_texture and not self.playing and self.video_clock is None:
                            self.playing = True
                            self.headphone_monitor.resume()
                            self.monitor_banner.configure(
                                text=f"Monitor {self.monitor_gain.get():.0f}% · PLAYING",
                                foreground="#176b32",
                            )
                            self.device_status.configure(
                                text="LATCHED — MONITOR PLAYING", foreground="#176b32"
                            )
                            self.last_tick = time.monotonic()
                        device_label = (
                            self.device_latch.selected.label if self.device_latch.selected else "monitor"
                        )
                        if start_with_ramp:
                            self._write_log(
                                f"HEADPHONE MONITOR started on {device_label} "
                                f"| {MEDIA_SAFETY_RAMP_SECONDS:g}s safety ramp from 0% to channel trim"
                            )
                        else:
                            self._write_log(
                                f"HEADPHONE MONITOR staged transition on {device_label} "
                                "| one perceptual parameter at a time | intensity last"
                            )
                    self._publish_live_state(left, right)
                elif event.get("type") == "level":
                    if self._is_mp3_mode() or not (
                        self._band_active() and self.playing and (self.director_texture or self.reference_lanes)
                    ):
                        self._write_log("LEVEL request skipped: MP3 active, band off, paused or no texture yet")
                        continue
                    if event.get("left") is not None and self.level_band_left.get():
                        self.level_offsets[0] = clamp_offset(event["left"])
                    if event.get("right") is not None and self.level_band_right.get():
                        self.level_offsets[1] = clamp_offset(event["right"])
                    self.level_request_id = event["request_id"]
                    if event.get("hold") is not None:
                        self.level_hold = bool(event["hold"])
                    self._write_log(
                        f"LEVEL id={event['request_id']} L={self.level_offsets[0]:+g}% "
                        f"R={self.level_offsets[1]:+g}% transition={event['transition_seconds']:g}s"
                    )
                    self._restage_levels(float(event["transition_seconds"]))
                elif event.get("type") == "preset":
                    name = str(event.get("name") or "")
                    if name and name in self.preset_store.names():
                        self.preset_box.set(name)
                        self._sync_preset_to_orchestra(self.preset_store.active())
                        self._apply_preset_start_controls()
                        self._sync_preset_sliders()
                        self._update_preset_summary()
                        self._write_log(f"DIRECTOR PRESET selected {name} (style={self.orchestra.style.label})")
                elif event.get("type") == "heart_tempo":
                    self._update_heart_tempo_status()
                    if not self._is_mp3_mode():
                        left, right = self._monitor_states()
                        if self.headphone_monitor.armed and live_active:
                            self.headphone_monitor.update_states(
                                left, right, transition_seconds=HEART_TEMPO_RESPONSE_SECONDS
                            )
                elif event.get("type") == "heart_tempo_control":
                    if self._is_mp3_mode() or not self.gwendolyn_heart_tempo.get():
                        self._write_log("HEART TEMPO CONTROL ignored (MP3 active or disabled in Director tab)")
                        continue
                    control = event.get("control") or {}
                    active = bool(control.get("active"))
                    if active:
                        self.heart_tempo_target.set(str(control["target"]))
                        self.heart_tempo_ratio_override = float(control["ratio"])
                        self.heart_tempo_enabled.set(True)
                    else:
                        self.heart_tempo_enabled.set(False)
                        self.heart_tempo_ratio_override = None
                    left, right = self._monitor_states()
                    if self.headphone_monitor.armed and live_active:
                        self.headphone_monitor.update_states(
                            left, right, transition_seconds=HEART_TEMPO_RESPONSE_SECONDS
                        )
                    self._publish_live_state(left, right)
                    self._update_heart_tempo_status()
                    self._write_log(
                        f"HEART TEMPO CONTROL {control.get('mode')} target={control.get('target')} "
                        f"ratio={control.get('ratio')} | verified by live readback"
                    )
                elif event.get("type") == "neutral":
                    self.calibration.set(False)
                    self.calibration_ended = False
                    self.reference_receipt = None
                    self._stop()
                    self.headphone_monitor.stop()
                    self.director_texture = None
                    self.director_texture_request_id = None
                    self.reference_lanes.clear()
                    self.last_intensity = None
                    self._reset_level_band()
                    self.monitor_button.configure(text="Arm monitor")
                    self.monitor_banner.configure(
                        text=f"Monitor {self.monitor_gain.get():.0f}% · DISARMED", foreground="#a02b2b"
                    )
                    if not self._is_mp3_mode():
                        self.director_display_active = self.texture_mode.get() == "Gwendolyn"
                        self.left_state.configure(text="Offline neutral — no applied Director state")
                        self.right_state.configure(text="Offline neutral — no applied Director state")
                    self._write_log(f"DIRECTOR NEUTRAL reason={event.get('reason')} | AUDIO=DISABLED")
                    self._publish_live_state({}, {})
        self.after(40, self._poll_director)

    def _director_neutral(self) -> None:
        if self.bridge:
            self.bridge.state.neutral("Signal Lab Offline Neutral button")

    # -------------------------------------------------------------------------
    # Presets
    # -------------------------------------------------------------------------
    def _update_preset_summary(self) -> None:
        preset = self.preset_store.active()
        self.preset_summary.configure(
            text=(
                f"{preset.frequency_min_hz:g}–{preset.frequency_max_hz:g} Hz  •  "
                f"volume {preset.volume_min:g}–{preset.volume_max:g}  •  "
                f"AM {preset.am_depth_min_percent:g}–{preset.am_depth_max_percent:g}%  •  "
                f"2AM {preset.secondary_am_depth_min_percent:g}–{preset.secondary_am_depth_max_percent:g}%"
            )
        )
        if "transition" in self.control_vars:
            self.control_vars["transition"].set(
                min(
                    preset.transition_max_seconds,
                    max(preset.transition_min_seconds, self.control_vars["transition"].get()),
                )
            )

    def _apply_preset_start_controls(self) -> None:
        if not self.control_vars:
            return
        preset = self.preset_store.active()

        def position(start: float, low: float, high: float) -> float:
            return 0.0 if high <= low else 100.0 * (start - low) / (high - low)

        self.control_vars["intensity"].set(position(preset.volume_start, preset.volume_min, preset.volume_max))
        self.control_vars["texture"].set(
            position(preset.frequency_start_hz, preset.frequency_min_hz, preset.frequency_max_hz)
        )
        self.right_control_vars["texture"].set(self.control_vars["texture"].get())
        self.control_vars["transition"].set(preset.transition_min_seconds)

    def _select_preset(self) -> None:
        try:
            preset = self.preset_store.select(self.preset_box.get())
            if not self._is_mp3_mode():
                self.director_display_active = self.texture_mode.get() == "Gwendolyn"
            self.playing = False
            if self.bridge:
                self.bridge.state.neutral(f"Preset changed to {preset.name}")
            self._sync_preset_to_orchestra(preset)
            self._apply_preset_start_controls()
            self._sync_preset_sliders()
            self._update_preset_summary()
            self._update_position(set_scale=False)
            self._write_log(f"PRESET selected {preset.name} | style={self.orchestra.style.label} | offline state neutralised | AUDIO=DISABLED")
        except Exception as exc:
            messagebox.showerror("Cannot select preset", str(exc))

    def _trigger_safety_note_highlight(self, _low: float = 0.0, _high: float = 0.0) -> None:
        self._safety_note_highlight_until = time.monotonic() + 3.5

    def _sync_orch_summary(self) -> None:
        if not hasattr(self, "orch_summary_label"):
            return
        preset_name = self.preset_store.active().name
        mix_name = self.symphony_panel.mix_preset_var.get() if self.symphony_panel is not None else "Balanced Classic"
        harm_name = self.orchestra.style.label
        self.orch_summary_label.configure(
            text=f"Signal Preset: {preset_name}  •  Symphony Mix: {mix_name}  •  Ch B Harmony: {harm_name}"
        )

    def _symphony_changed(self) -> None:
        self._sync_orch_summary()
        self._schedule_output_save()
        if self._is_orchestra_mode():
            self._update_position(set_scale=False)

    def _sync_preset_to_orchestra(self, preset: SignalPreset) -> None:
        style_obj = self.orchestra.set_style(getattr(preset, "orchestra_style", DEFAULT_STYLE_KEY))
        self.orchestra_style.set(style_obj.label)
        self._sync_orch_summary()
        self._schedule_output_save()

    def _update_preset_slider_actuals(self, left: dict | None) -> None:
        if not self.preset_range_sliders:
            return
        if not left or not bool(left.get("active", True)):
            for slider in self.preset_range_sliders.values():
                slider.set_actual(None)
            return
        self.preset_range_sliders["freq"].set_actual(left.get("freq"))
        self.preset_range_sliders["vol"].set_actual(left.get("volume"))
        self.preset_range_sliders["am_rate"].set_actual(left.get("amFreq"))
        self.preset_range_sliders["am_depth"].set_actual(left.get("amDepth"))
        freq_val = float(left.get("freq") or 0.0)
        fm_hz = float(left.get("fmDepth") or 0.0)
        fm_pct = (100.0 * fm_hz / freq_val) if freq_val > 1.0 else 0.0
        self.preset_range_sliders["fm_depth"].set_actual(fm_pct)

    def _open_safety_limits(self) -> None:
        current = self.preset_store.active()
        win = tk.Toplevel(self)
        win.title("Safety limits")
        win.transient(self)
        win.grab_set()
        win.resizable(False, False)

        body = ttk.Frame(win, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Safety limits", font=("Segoe UI", 13, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )
        min_var = tk.StringVar(value=f"{current.frequency_min_hz:g}")
        max_var = tk.StringVar(value=f"{current.frequency_max_hz:g}")
        ttk.Label(body, text="Minimum frequency [Hz]").grid(row=1, column=0, sticky="w", pady=3, padx=(0, 12))
        ttk.Spinbox(body, from_=50, to=5000, increment=50, textvariable=min_var, width=18).grid(
            row=1, column=1, sticky="ew", pady=3
        )
        ttk.Label(body, text="Maximum frequency [Hz]").grid(row=2, column=0, sticky="w", pady=3, padx=(0, 12))
        ttk.Spinbox(body, from_=50, to=5000, increment=50, textvariable=max_var, width=18).grid(
            row=2, column=1, sticky="ew", pady=3
        )

        guidance = (
            "Recommended settings for audio-based devices:\n"
            "Continuous: 500–1000Hz\n"
            "Pulse-based: 500–2000Hz+\n\n"
            "Low frequencies can cause electrochemical issues that look like burn marks. "
            "The lowest frequency that can be safely used depends on electrode size and placement, "
            "but 500Hz seems to be safe for most users.\n\n"
            "High frequencies can cause thermal burns, though pulse-based waveforms with lower duty cycles "
            "reduce thermal load.\n\n"
            "Recommended settings for 312/2B:\n"
            "For 312/2B these settings have no safety implications; a frequency around 100Hz works best with the 312."
        )
        ttk.Label(body, text=guidance, wraplength=440, justify="left").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(12, 12)
        )

        def apply_limits() -> None:
            try:
                lo = float(min_var.get())
                hi = float(max_var.get())
                start = min(hi, max(lo, current.frequency_start_hz))
                updated = self.preset_store.put(
                    replace(current, frequency_min_hz=lo, frequency_max_hz=hi, frequency_start_hz=start)
                )
                freq_slider = self.preset_range_sliders.get("freq")
                if freq_slider is not None:
                    freq_slider.max_limit = max(3000.0, updated.frequency_max_hz)
                    freq_slider.min_limit = min(100.0, updated.frequency_min_hz)
                self._sync_preset_sliders()
                self._update_preset_summary()
                self._write_log(f"SAFETY LIMITS updated {updated.name}: {lo:g}–{hi:g} Hz")
                win.destroy()
            except Exception as exc:
                messagebox.showerror("Invalid safety limits", str(exc), parent=win)

        btns = ttk.Frame(body)
        btns.grid(row=4, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(btns, text="Apply limits", command=apply_limits).pack(side="right", padx=(0, 8))

    def _volume_response_config(self) -> VolumeResponseConfig:
        try:
            la = float(self.vol_curve_lookahead.get())
        except (TypeError, ValueError, tk.TclError):
            la = 2.0
        v = self.orchestra.symphony.volume
        v.lookahead_s = max(0.0, min(3.0, la))
        return VolumeResponseConfig(
            enabled=bool(v.enabled),
            floor_percent=round(v.rest_level * 100.0, 1),
            ceiling_percent=round(v.primary_ceiling * 100.0, 1),
            shape=str(v.shape or "Smooth"),
            lookahead_s=v.lookahead_s,
            attack_s=v.return_ramp_s,
            release_s=v.fall_time_s,
        )

    def _volume_curve_changed(self) -> None:
        self._schedule_output_save()
        if self._is_orchestra_mode():
            self._update_position(set_scale=False)

    def _sync_preset_sliders(self) -> None:
        if not self.preset_range_sliders:
            return
        p = self.preset_store.active()
        self.preset_range_sliders["freq"].set_range(p.frequency_min_hz, p.frequency_max_hz)
        self.preset_range_sliders["vol"].set_range(p.volume_min, p.volume_max)
        self.preset_range_sliders["am_rate"].set_range(p.am_rate_min_hz, p.am_rate_max_hz)
        self.preset_range_sliders["am_depth"].set_range(p.am_depth_min_percent, p.am_depth_max_percent)
        self.preset_range_sliders["fm_depth"].set_range(p.fm_depth_min_percent, p.fm_depth_max_percent)

    def _preset_slider_commit(self, key: str, low: float, high: float) -> None:
        p = self.preset_store.active()
        updates: dict[str, float] = {}
        if key == "freq":
            updates["frequency_min_hz"] = low
            updates["frequency_max_hz"] = high
            updates["frequency_start_hz"] = min(high, max(low, p.frequency_start_hz))
        elif key == "vol":
            updates["volume_min"] = low
            updates["volume_max"] = high
            updates["volume_start"] = min(high, max(low, p.volume_start))
        elif key == "am_rate":
            updates["am_rate_min_hz"] = low
            updates["am_rate_max_hz"] = high
        elif key == "am_depth":
            updates["am_depth_min_percent"] = low
            updates["am_depth_max_percent"] = high
        elif key == "fm_depth":
            updates["fm_depth_min_percent"] = low
            updates["fm_depth_max_percent"] = high
        try:
            saved = self.preset_store.put(replace(p, **updates))
            self._update_preset_summary()
            if key == "freq":
                self._trigger_safety_note_highlight()
            self._update_position(set_scale=False)
            self._write_log(f"PRESET range updated ({saved.name}: {key} {low:g}–{high:g})")
        except Exception as exc:
            self._sync_preset_sliders()
            messagebox.showerror("Invalid preset range", str(exc))

    def _edit_preset(self) -> None:
        current = self.preset_store.active()
        window = tk.Toplevel(self)
        window.title("Signal preset — operator-owned envelope")
        window.transient(self)
        window.grab_set()
        values: dict[str, tk.StringVar] = {"name": tk.StringVar(value=current.name)}
        ttk.Label(window, text="Save with a new name to create another preset.", padding=10).grid(
            row=0, column=0, columnspan=2, sticky="w"
        )
        ttk.Label(window, text="Name").grid(row=1, column=0, sticky="w", padx=10, pady=2)
        ttk.Entry(window, textvariable=values["name"], width=24).grid(
            row=1, column=1, sticky="ew", padx=10, pady=2
        )
        for row, key in enumerate(NUMERIC_FIELDS, start=2):
            values[key] = tk.StringVar(value=f"{getattr(current, key):g}")
            ttk.Label(window, text=key.replace("_", " ").title()).grid(
                row=row, column=0, sticky="w", padx=10, pady=2
            )
            ttk.Entry(window, textvariable=values[key], width=16).grid(
                row=row, column=1, sticky="ew", padx=10, pady=2
            )

        def save() -> None:
            try:
                preset = SignalPreset(
                    name=values["name"].get().strip(),
                    **{key: float(values[key].get()) for key in NUMERIC_FIELDS},
                )
                preset = self.preset_store.put(preset)
                self.preset_box.configure(values=self.preset_store.names())
                self.preset_box.set(preset.name)
                self._apply_preset_start_controls()
                self._sync_preset_sliders()
                self._update_preset_summary()
                if self.bridge:
                    self.bridge.state.neutral(f"Preset saved and selected: {preset.name}")
                self._write_log(f"PRESET saved {preset.name} | offline state neutralised | AUDIO=DISABLED")
                window.destroy()
            except Exception as exc:
                messagebox.showerror("Invalid preset", str(exc), parent=window)

        buttons = ttk.Frame(window, padding=10)
        buttons.grid(row=2 + len(NUMERIC_FIELDS), column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text="Save and select", command=save).pack(side="right", padx=6)
        window.columnconfigure(1, weight=1)

    # -------------------------------------------------------------------------
    # Shutdown
    # -------------------------------------------------------------------------
    def _close(self) -> None:
        self._disconnect_video()
        self.playing = False
        self.headphone_monitor.disarm()
        self.headphone_monitor.set_audio_track(None)
        if self.mp3_track is not None:
            self.mp3_track.close()
            self.mp3_track = None
        if self.output_settings_job is not None:
            self.after_cancel(self.output_settings_job)
        self._save_output_settings()
        self.headphone_monitor.pressure_control.close()
        if self.bridge:
            self.bridge.close()
            self.bridge = None
        self.destroy()


if __name__ == "__main__":
    SignalLab().mainloop()
