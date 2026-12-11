"""Tkinter UI cards for Symphony Mixer, Volume & Response, and Ch B Harmony."""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable, Sequence

from .range_slider import RangeSlider
from .symphony import (
    MODULATION_SOURCES,
    RESPONSE_SHAPES,
    SYMPHONY_MIX_PRESETS,
    MixerChannelConfig,
    SymphonyEngine,
    VolumeResponseSettings,
)


class SymphonyPanel:
    """Controller building Volume & Response (top) and Mixer + Ch B Harmony (side-by-side)."""

    def __init__(
        self,
        engine: SymphonyEngine,
        *,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.engine = engine
        self._on_change = on_change
        self.mix_preset_var = tk.StringVar(value="Balanced Classic")
        self._channel_vars: dict[str, dict[str, object]] = {}
        self._vol_vars: dict[str, tk.Variable] = {}
        self._vol_slider: RangeSlider | None = None
        self._vol_live_label: ttk.Label | None = None
        self._root: tk.Misc | None = None

    def _notify(self) -> None:
        self._sync_to_engine()
        if self._on_change is not None:
            self._on_change()

    def mount_volume_card(self, parent: tk.Misc) -> ttk.LabelFrame:
        """Mount the Volume & Response card (placed above Signal preset)."""
        self._root = parent
        vol_card = ttk.LabelFrame(parent, text="Volume & Response", style="Card.TLabelframe", padding=10)
        vol_card.pack(fill="x", pady=(0, 8))

        ttk.Label(vol_card, text="1 · Generated response", style="Status.TLabel").pack(anchor="w", pady=(0, 4))
        v = self.engine.volume
        self._vol_vars = {
            "enabled": tk.BooleanVar(value=v.enabled),
            "ramp_speed_ratio": tk.DoubleVar(value=v.ramp_speed_ratio),
            "fall_time_s": tk.DoubleVar(value=v.fall_time_s),
            "rest_level": tk.DoubleVar(value=v.rest_level),
            "rest_after_s": tk.DoubleVar(value=v.rest_after_s),
            "return_ramp_s": tk.DoubleVar(value=v.return_ramp_s),
            "reversal_window_s": tk.DoubleVar(value=v.reversal_window_s),
            "shape": tk.StringVar(value=v.shape),
            "primary_min": tk.DoubleVar(value=v.primary_min),
            "primary_max": tk.DoubleVar(value=v.primary_max),
            "primary_ceiling": tk.DoubleVar(value=v.primary_ceiling),
        }

        g = ttk.Frame(vol_card)
        g.pack(fill="x", pady=(0, 4))
        ttk.Checkbutton(
            g,
            text="Reduce volume at rest",
            variable=self._vol_vars["enabled"],
            command=self._notify,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)

        specs_left = [
            ("Ramp / speed ratio", "ramp_speed_ratio", 1.0, 60.0, 1.0, "%.1f"),
            ("Fall time (s)", "fall_time_s", 0.2, 20.0, 0.2, "%.1f"),
        ]
        for r, (lbl, k, lo, hi, inc, fmt) in enumerate(specs_left, start=1):
            ttk.Label(g, text=lbl).grid(row=r, column=0, sticky="w", padx=(0, 6), pady=2)
            sb = ttk.Spinbox(g, from_=lo, to=hi, increment=inc, format=fmt, textvariable=self._vol_vars[k], width=7, command=self._notify)
            sb.grid(row=r, column=1, sticky="w", pady=2)
            sb.bind("<Return>", lambda _e: self._notify())

        specs_mid = [
            ("Rest level", "rest_level", 0.0, 1.0, 0.05, "%.2f"),
            ("Rest after (s)", "rest_after_s", 0.0, 10.0, 0.2, "%.1f"),
            ("Reversal window (s)", "reversal_window_s", 0.0, 8.0, 0.2, "%.1f"),
        ]
        for r, (lbl, k, lo, hi, inc, fmt) in enumerate(specs_mid):
            ttk.Label(g, text=lbl).grid(row=r, column=2, sticky="w", padx=(18, 6), pady=2)
            sb = ttk.Spinbox(g, from_=lo, to=hi, increment=inc, format=fmt, textvariable=self._vol_vars[k], width=7, command=self._notify)
            sb.grid(row=r, column=3, sticky="w", pady=2)
            sb.bind("<Return>", lambda _e: self._notify())

        ttk.Label(g, text="Return ramp (s)").grid(row=0, column=4, sticky="w", padx=(18, 6), pady=2)
        sb_ret = ttk.Spinbox(g, from_=0.1, to=10.0, increment=0.1, format="%.1f", textvariable=self._vol_vars["return_ramp_s"], width=7, command=self._notify)
        sb_ret.grid(row=0, column=5, sticky="w", pady=2)
        sb_ret.bind("<Return>", lambda _e: self._notify())

        ttk.Button(g, text="Edit response curves…", command=self._edit_response_curve).grid(
            row=1, column=4, columnspan=2, sticky="w", padx=(18, 0), pady=2
        )

        live_row = ttk.Frame(vol_card)
        live_row.pack(fill="x", pady=(4, 6))
        self._vol_slider = RangeSlider(
            live_row,
            label="Primary response",
            min_limit=0.0,
            max_limit=1.0,
            low=v.primary_min,
            high=v.primary_max,
            step=0.01,
            decimals=2,
            on_commit=self._vol_range_commit,
        )
        self._vol_slider.pack(side="left", fill="x", expand=True)
        self._vol_live_label = ttk.Label(live_row, text=f"{v.rest_level:.4f}", width=8, anchor="e")
        self._vol_live_label.pack(side="right", padx=(6, 0))

        ttk.Label(vol_card, text="2 · Output levels", style="Status.TLabel").pack(anchor="w", pady=(4, 2))
        lvl_row = ttk.Frame(vol_card)
        lvl_row.pack(fill="x")
        ttk.Label(lvl_row, text="Primary ceiling").pack(side="left", padx=(0, 6))
        sb_ceil = ttk.Spinbox(
            lvl_row, from_=0.1, to=1.0, increment=0.05, format="%.2f",
            textvariable=self._vol_vars["primary_ceiling"], width=7, command=self._notify,
        )
        sb_ceil.pack(side="left")
        sb_ceil.bind("<Return>", lambda _e: self._notify())
        ttk.Button(lvl_row, text="Volume guide…", command=self._show_volume_guide).pack(side="right")
        return vol_card

    def mount_mixer_and_harmony(
        self,
        parent: tk.Misc,
        *,
        orchestra_style_var: tk.StringVar,
        orchestra_styles: Sequence[str],
        on_style_change: Callable[[object], None],
    ) -> ttk.Frame:
        """Mount Symphony Mixer (left) adjacent to Channel B Harmony (right)."""
        self._root = parent
        split = ttk.Frame(parent)
        split.pack(fill="x", pady=(0, 8))
        split.columnconfigure(0, weight=3)
        split.columnconfigure(1, weight=1)

        # Left: Compressed Symphony Mixer
        mix_card = ttk.LabelFrame(
            split,
            text="Pulse Channels — Symphony Mixer",
            style="Card.TLabelframe",
            padding=8,
        )
        mix_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        top = ttk.Frame(mix_card)
        top.pack(fill="x", pady=(0, 6))
        ttk.Label(top, text="Symphony mix:").pack(side="left", padx=(0, 4))
        ttk.Combobox(
            top,
            textvariable=self.mix_preset_var,
            values=list(SYMPHONY_MIX_PRESETS.keys()),
            state="readonly",
            width=18,
        ).pack(side="left", padx=(0, 4))
        ttk.Button(top, text="Apply mix", command=self._apply_mix_preset).pack(side="left")
        ttk.Button(top, text="Guide…", command=self._show_symphony_guide).pack(side="right")

        grid_frame = ttk.Frame(mix_card)
        grid_frame.pack(fill="x", pady=(2, 2))
        ttk.Label(grid_frame, text="Channel", width=22, style="Status.TLabel", anchor="w").grid(row=0, column=0, sticky="w")
        ttk.Label(grid_frame, text="Send", width=4, style="Status.TLabel", anchor="center").grid(row=0, column=1)
        ttk.Label(grid_frame, text="Primary / Secondary", style="Status.TLabel").grid(row=0, column=2, sticky="w", padx=4)
        ttk.Label(grid_frame, text="Mix% / Lag / Damp", style="Status.TLabel").grid(row=0, column=3, sticky="w", padx=4)
        ttk.Label(grid_frame, text="Live", width=6, anchor="e", style="Status.TLabel").grid(row=0, column=4, sticky="e")
        grid_frame.columnconfigure(2, weight=1)

        for row_idx, (key, ch) in enumerate(self.engine.channels.items(), start=1):
            self._build_channel_row(grid_frame, row_idx, key, ch)

        ttk.Label(
            mix_card,
            text="Routes L0, Speed, Cadence & Ramp level inside Signal preset bounds. Uncheck Send to hold steady.",
            style="Muted.TLabel",
            wraplength=620,
        ).pack(anchor="w", pady=(4, 0))

        # Right: Channel B Harmony box
        harm_card = ttk.LabelFrame(
            split,
            text="Channel B Harmony",
            style="Card.TLabelframe",
            padding=8,
        )
        harm_card.grid(row=0, column=1, sticky="nsew")
        ttk.Label(harm_card, text="Ch B harmony style", style="Status.TLabel").pack(anchor="w", pady=(0, 4))
        cb_harm = ttk.Combobox(
            harm_card,
            textvariable=orchestra_style_var,
            values=list(orchestra_styles),
            state="readonly",
            width=24,
        )
        cb_harm.pack(fill="x", pady=(0, 8))
        cb_harm.bind("<<ComboboxSelected>>", on_style_change)
        ttk.Label(
            harm_card,
            text=(
                "Links Right (Channel B) musically to Left (Channel A) in Funscript Orchestra:\n"
                "• Carrier interval (1.06×–1.17×) keeps both channels resonant.\n"
                "• Polyrhythm ratio (1:1, 2:1, 3:2, 4:3, 5:4) locks B's pulse tempo to A (folding cleanly inside preset limits).\n"
                "• Depth bias & sub-breathing shift emphasis without discord."
            ),
            style="Muted.TLabel",
            wraplength=250,
            justify="left",
        ).pack(anchor="w", fill="both", expand=True)

        return split

    def _build_channel_row(self, parent: ttk.Frame, row_idx: int, key: str, ch: MixerChannelConfig) -> None:
        enabled_var = tk.BooleanVar(value=ch.enabled)
        p_src_var = tk.StringVar(value=ch.primary_source)
        p_inv_var = tk.BooleanVar(value=ch.primary_invert)
        s_src_var = tk.StringVar(value=ch.secondary_source)
        s_inv_var = tk.BooleanVar(value=ch.secondary_invert)
        mix_var = tk.DoubleVar(value=ch.mix_percent)
        lag_var = tk.DoubleVar(value=ch.lag_ms)
        damp_var = tk.DoubleVar(value=ch.damping_s)

        left_col = ttk.Frame(parent)
        left_col.grid(row=row_idx, column=0, sticky="w", padx=(0, 4), pady=2)
        ttk.Label(left_col, text=ch.label, width=22, anchor="w", style="Status.TLabel").pack(anchor="w")
        sub_lbl = ttk.Label(left_col, text=self._mix_summary(ch), width=26, anchor="w", style="Muted.TLabel")
        sub_lbl.pack(anchor="w")

        ttk.Checkbutton(parent, variable=enabled_var, command=self._notify).grid(row=row_idx, column=1, padx=2, pady=2)

        src_box = ttk.Frame(parent)
        src_box.grid(row=row_idx, column=2, sticky="w", padx=4, pady=2)
        p_cb = ttk.Combobox(src_box, textvariable=p_src_var, values=list(MODULATION_SOURCES), state="readonly", width=11)
        p_cb.grid(row=0, column=0, padx=(0, 2))
        p_cb.bind("<<ComboboxSelected>>", lambda _e: self._notify())
        ttk.Checkbutton(src_box, text="Inv", variable=p_inv_var, command=self._notify).grid(row=0, column=1, padx=(0, 3))
        s_cb = ttk.Combobox(src_box, textvariable=s_src_var, values=list(MODULATION_SOURCES), state="readonly", width=11)
        s_cb.grid(row=1, column=0, padx=(0, 2))
        s_cb.bind("<<ComboboxSelected>>", lambda _e: self._notify())
        ttk.Checkbutton(src_box, text="Inv", variable=s_inv_var, command=self._notify).grid(row=1, column=1, padx=(0, 3))

        num_box = ttk.Frame(parent)
        num_box.grid(row=row_idx, column=3, sticky="w", padx=4, pady=2)
        ttk.Label(num_box, text="Mix%").grid(row=0, column=0, sticky="w")
        sb_m = ttk.Spinbox(num_box, from_=0, to=100, increment=5, textvariable=mix_var, width=4, command=self._notify)
        sb_m.grid(row=0, column=1, padx=2)
        sb_m.bind("<Return>", lambda _e: self._notify())
        ttk.Label(num_box, text="Lag").grid(row=1, column=0, sticky="w")
        sb_l = ttk.Spinbox(num_box, from_=0, to=2000, increment=25, textvariable=lag_var, width=4, command=self._notify)
        sb_l.grid(row=1, column=1, padx=2)
        sb_l.bind("<Return>", lambda _e: self._notify())
        ttk.Label(num_box, text="Damp").grid(row=0, column=2, sticky="w", padx=(4, 0))
        sb_d = ttk.Spinbox(num_box, from_=0.0, to=10.0, increment=0.5, format="%.1f", textvariable=damp_var, width=4, command=self._notify)
        sb_d.grid(row=0, column=3, padx=2)
        sb_d.bind("<Return>", lambda _e: self._notify())

        live_lbl = ttk.Label(parent, text="0.5000", width=6, anchor="e")
        live_lbl.grid(row=row_idx, column=4, sticky="e", pady=2)

        self._channel_vars[key] = {
            "enabled": enabled_var,
            "p_src": p_src_var,
            "p_inv": p_inv_var,
            "s_src": s_src_var,
            "s_inv": s_inv_var,
            "mix": mix_var,
            "lag": lag_var,
            "damp": damp_var,
            "sub": sub_lbl,
            "live": live_lbl,
        }

    @staticmethod
    def _mix_summary(ch: MixerChannelConfig) -> str:
        p_w = round(100.0 - ch.mix_percent)
        s_w = round(ch.mix_percent)
        p_inv = "Inv " if ch.primary_invert else ""
        s_inv = "Inv " if ch.secondary_invert else ""
        return f"{p_w}% {p_inv}{ch.primary_source} / {s_w}% {s_inv}{ch.secondary_source}"

    def _vol_range_commit(self, lo: float, hi: float) -> None:
        self._vol_vars["primary_min"].set(lo)
        self._vol_vars["primary_max"].set(hi)
        self._notify()

    def _sync_to_engine(self) -> None:
        self.engine.mixer_enabled = True
        for key, cv in self._channel_vars.items():
            ch = self.engine.channels[key]
            ch.enabled = bool(cv["enabled"].get())  # type: ignore[union-attr]
            ch.primary_source = str(cv["p_src"].get())  # type: ignore[union-attr]
            ch.primary_invert = bool(cv["p_inv"].get())  # type: ignore[union-attr]
            ch.secondary_source = str(cv["s_src"].get())  # type: ignore[union-attr]
            ch.secondary_invert = bool(cv["s_inv"].get())  # type: ignore[union-attr]
            try:
                ch.mix_percent = float(cv["mix"].get())  # type: ignore[union-attr]
            except (TypeError, ValueError, tk.TclError):
                pass
            try:
                ch.lag_ms = float(cv["lag"].get())  # type: ignore[union-attr]
            except (TypeError, ValueError, tk.TclError):
                pass
            try:
                ch.damping_s = max(0.0, min(10.0, float(cv["damp"].get())))  # type: ignore[union-attr]
            except (TypeError, ValueError, tk.TclError):
                pass
            ch.min_norm = 0.0
            ch.max_norm = 1.0
            cv["sub"].configure(text=self._mix_summary(ch))  # type: ignore[union-attr]

        v = self.engine.volume
        try:
            v.enabled = bool(self._vol_vars["enabled"].get())
            v.ramp_speed_ratio = float(self._vol_vars["ramp_speed_ratio"].get())
            v.fall_time_s = float(self._vol_vars["fall_time_s"].get())
            v.rest_level = float(self._vol_vars["rest_level"].get())
            v.rest_after_s = float(self._vol_vars["rest_after_s"].get())
            v.return_ramp_s = float(self._vol_vars["return_ramp_s"].get())
            v.reversal_window_s = float(self._vol_vars["reversal_window_s"].get())
            v.shape = str(self._vol_vars["shape"].get())
            v.primary_min = float(self._vol_vars["primary_min"].get())
            v.primary_max = float(self._vol_vars["primary_max"].get())
            v.primary_ceiling = float(self._vol_vars["primary_ceiling"].get())
        except (TypeError, ValueError, tk.TclError):
            pass

    def _apply_mix_preset(self) -> None:
        self.engine.apply_mix_preset(self.mix_preset_var.get())
        for key, ch in self.engine.channels.items():
            cv = self._channel_vars[key]
            cv["enabled"].set(ch.enabled)  # type: ignore[union-attr]
            cv["p_src"].set(ch.primary_source)  # type: ignore[union-attr]
            cv["p_inv"].set(ch.primary_invert)  # type: ignore[union-attr]
            cv["s_src"].set(ch.secondary_source)  # type: ignore[union-attr]
            cv["s_inv"].set(ch.secondary_invert)  # type: ignore[union-attr]
            cv["mix"].set(ch.mix_percent)  # type: ignore[union-attr]
            cv["lag"].set(ch.lag_ms)  # type: ignore[union-attr]
            cv["damp"].set(ch.damping_s)  # type: ignore[union-attr]
            cv["sub"].configure(text=self._mix_summary(ch))  # type: ignore[union-attr]
        if self._on_change is not None:
            self._on_change()

    def _edit_response_curve(self) -> None:
        parent_win = self._root.winfo_toplevel() if self._root is not None else None
        win = tk.Toplevel(parent_win)
        win.title("Response curve")
        if parent_win is not None:
            win.transient(parent_win)
        win.grab_set()
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Volume response curve shape", style="Status.TLabel").pack(anchor="w", pady=(0, 6))
        shape_var = tk.StringVar(value=str(self._vol_vars["shape"].get()))
        cb = ttk.Combobox(body, textvariable=shape_var, values=list(RESPONSE_SHAPES), state="readonly", width=18)
        cb.pack(anchor="w", pady=(0, 8))
        canvas = tk.Canvas(body, width=260, height=130, background="#111a21", highlightthickness=0)
        canvas.pack(pady=(0, 8))

        def draw_preview(_e=None) -> None:
            canvas.delete("all")
            tmp = VolumeResponseSettings(shape=shape_var.get())
            pts: list[float] = []
            for i in range(41):
                x = i / 40.0
                y = tmp.apply_shape(x)
                pts.extend([12 + x * 236, 118 - y * 106])
            canvas.create_line(*pts, fill="#2f81f7", width=2, smooth=True)

        cb.bind("<<ComboboxSelected>>", draw_preview)
        draw_preview()

        def apply_curve() -> None:
            self._vol_vars["shape"].set(shape_var.get())
            self._notify()
            win.destroy()

        ttk.Button(body, text="Apply", command=apply_curve).pack(side="right")
        ttk.Button(body, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 6))

    def _show_symphony_guide(self) -> None:
        messagebox.showinfo(
            "Symphony Mixer guide",
            "Each row shapes one synth parameter by blending a Primary and Secondary source:\n"
            "• Ramp level: smooth Volume & Response envelope (0..1)\n"
            "• Position (L0): stroke position (0..1)\n"
            "• Speed: rolling stroke energy (0..1)\n"
            "• Cadence: live stroke frequency\n\n"
            "Use Mix % to blend Primary vs Secondary, Inv to flip a source, and Lag / Damp(s) to smooth rapid transitions.",
            parent=self._root.winfo_toplevel() if self._root is not None else None,
        )

    def _show_volume_guide(self) -> None:
        messagebox.showinfo(
            "Volume & Response guide",
            "• Reduce volume at rest: settles output to Rest level after Rest after (s) of stillness.\n"
            "• Reversal window (s): holds intensity across brief stroke turnarounds.\n"
            "• Fall time (s) / Return ramp (s): controls fade-down and swell-up speeds.\n"
            "• Primary ceiling: caps peak swell inside the active preset's Volume [min, max].",
            parent=self._root.winfo_toplevel() if self._root is not None else None,
        )

    def update_live_readouts(self) -> None:
        primary, ch_vals = self.engine.live_readouts()
        if self._vol_slider is not None:
            self._vol_slider.set_actual(primary)
        if self._vol_live_label is not None:
            self._vol_live_label.configure(text=f"{primary:.4f}")
        for key, cv in self._channel_vars.items():
            val = ch_vals.get(key, 0.5)
            cv["live"].configure(text=f"{val:.4f}")  # type: ignore[union-attr]
