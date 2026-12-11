"""Dual-handle horizontal range slider widget for visual preset bounds."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable


class RangeSlider(ttk.Frame):
    """Compact two-handle min/max range slider with fixed-width numeric readout."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        label: str,
        min_limit: float,
        max_limit: float,
        low: float,
        high: float,
        step: float = 1.0,
        unit: str = "",
        decimals: int = 0,
        on_change: Callable[[float, float], None] | None = None,
        on_commit: Callable[[float, float], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.min_limit = float(min_limit)
        self.max_limit = max(self.min_limit + 1e-6, float(max_limit))
        self.step = max(1e-4, float(step))
        self.unit = unit
        self.decimals = max(0, int(decimals))
        self._on_change = on_change
        self._on_commit = on_commit
        self._low = self._snap(low)
        self._high = max(self._low, self._snap(high))
        self._actual: float | None = None
        self._active_handle: str | None = None
        self._pad = 10

        self.label_widget = ttk.Label(self, text=label, width=20, anchor="w")
        self.label_widget.pack(side="left", padx=(0, 6))

        self.canvas = tk.Canvas(self, height=24, highlightthickness=0, bd=0, cursor="hand2")
        self.canvas.pack(side="left", fill="x", expand=True)

        self.readout = ttk.Label(self, text="", width=18, anchor="e")
        self.readout.pack(side="right", padx=(6, 0))

        self.canvas.bind("<Configure>", lambda _e: self._redraw())
        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self._update_readout()

    def _snap(self, value: float) -> float:
        clamped = min(self.max_limit, max(self.min_limit, float(value)))
        snapped = round((clamped - self.min_limit) / self.step) * self.step + self.min_limit
        return round(min(self.max_limit, max(self.min_limit, snapped)), self.decimals)

    def get_range(self) -> tuple[float, float]:
        return (self._low, self._high)

    def set_actual(self, value: float | None) -> None:
        new_val = None if value is None else round(min(self.max_limit, max(self.min_limit, float(value))), self.decimals + 1)
        if new_val == self._actual:
            return
        self._actual = new_val
        self._redraw()

    def set_range(self, low: float, high: float, *, notify: bool = False) -> None:
        lo = self._snap(low)
        hi = max(lo, self._snap(high))
        if lo == self._low and hi == self._high:
            return
        self._low = lo
        self._high = hi
        self._update_readout()
        self._redraw()
        if notify and self._on_change is not None:
            self._on_change(self._low, self._high)

    def _format_val(self, val: float) -> str:
        return f"{val:.{self.decimals}f}"

    def _update_readout(self) -> None:
        suffix = f" {self.unit}" if self.unit else ""
        self.readout.configure(text=f"{self._format_val(self._low)} – {self._format_val(self._high)}{suffix}")

    def _x_for(self, value: float, width: int) -> float:
        usable = max(1, width - 2 * self._pad)
        frac = (value - self.min_limit) / (self.max_limit - self.min_limit)
        return self._pad + frac * usable

    def _val_for(self, x: float, width: int) -> float:
        usable = max(1, width - 2 * self._pad)
        frac = min(1.0, max(0.0, (x - self._pad) / usable))
        return self._snap(self.min_limit + frac * (self.max_limit - self.min_limit))

    def _redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        w = max(80, c.winfo_width())
        h = max(22, c.winfo_height())
        cy = h // 2
        x0 = self._pad
        x1 = w - self._pad
        xl = self._x_for(self._low, w)
        xh = self._x_for(self._high, w)

        c.create_line(x0, cy, x1, cy, width=4, fill="#d0d7de", capstyle="round")
        c.create_line(xl, cy, max(xl + 1, xh), cy, width=5, fill="#1f6feb", capstyle="round")
        if self._actual is not None:
            xa = self._x_for(self._actual, w)
            c.create_line(xa, 2, xa, h - 2, width=2, fill="#d96b00")
            c.create_polygon(xa, 2, xa + 4, 6, xa, 10, xa - 4, 6, fill="#d96b00", outline="#a84d00")
        for hx, active in ((xl, self._active_handle == "low"), (xh, self._active_handle == "high")):
            fill = "#0969da" if active else "#ffffff"
            outline = "#0969da"
            c.create_oval(hx - 6, cy - 6, hx + 6, cy + 6, fill=fill, outline=outline, width=2)

    def _press(self, event: tk.Event) -> None:
        w = max(80, self.canvas.winfo_width())
        xl = self._x_for(self._low, w)
        xh = self._x_for(self._high, w)
        if abs(event.x - xl) <= abs(event.x - xh):
            # If handles overlap and click is to the right, move high handle
            if abs(xl - xh) < 4 and event.x > xh:
                self._active_handle = "high"
            else:
                self._active_handle = "low"
        else:
            self._active_handle = "high"
        self._drag(event)

    def _drag(self, event: tk.Event) -> None:
        if self._active_handle is None:
            return
        w = max(80, self.canvas.winfo_width())
        val = self._val_for(event.x, w)
        if self._active_handle == "low":
            self._low = min(val, self._high)
        else:
            self._high = max(val, self._low)
        self._update_readout()
        self._redraw()
        if self._on_change is not None:
            self._on_change(self._low, self._high)

    def _release(self, _event: tk.Event) -> None:
        if self._active_handle is None:
            return
        self._active_handle = None
        self._redraw()
        if self._on_commit is not None:
            self._on_commit(self._low, self._high)
