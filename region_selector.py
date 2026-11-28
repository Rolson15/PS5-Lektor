"""Nakładka do zaznaczania obszaru napisów myszką oraz opcjonalna przezroczysta ramka podglądu."""

from __future__ import annotations

import ctypes
import tkinter as tk
from typing import Optional

from config import Region
from ocr_engine import get_virtual_screen_bounds

# Stałe Win32 dla okna klikalnego "na wylot" (nie blokuje klikania w PS Remote Play)
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020


def select_region_overlay(
    parent: tk.Misc,
    prompt_text: str = "Zaznacz myszką obszar z napisami (np. dół okna PS Remote Play). ESC anuluje.",
    accent_color: str = "#22d3ee",
) -> Optional[Region]:
    """
    Otwiera półprzezroczystą nakładkę na wszystkich monitorach i pozwala zaznaczyć prostokąt myszką.
    Zwraca Region w dokładnych pikselach ekranu lub None, jeśli anulowano.
    """
    v_left, v_top, v_width, v_height = get_virtual_screen_bounds()
    result: dict[str, Optional[Region]] = {"region": None}

    overlay = tk.Toplevel(parent)
    overlay.overrideredirect(True)
    overlay.attributes("-topmost", True)
    overlay.attributes("-alpha", 0.34)
    overlay.geometry(f"{v_width}x{v_height}+{v_left}+{v_top}")
    overlay.configure(bg="#020617", cursor="crosshair")

    canvas = tk.Canvas(
        overlay,
        width=v_width,
        height=v_height,
        bg="#020617",
        highlightthickness=0,
    )
    canvas.pack(fill=tk.BOTH, expand=True)

    # Czytelny baner z instrukcją na głównym monitorze
    banner_x = max(40, -v_left + 40)
    banner_y = max(30, -v_top + 30)
    canvas.create_rectangle(
        banner_x - 16,
        banner_y - 12,
        banner_x + 760,
        banner_y + 44,
        fill="#0f172a",
        outline=accent_color,
        width=2,
    )
    canvas.create_text(
        banner_x,
        banner_y + 16,
        text=prompt_text,
        fill="#f8fafc",
        anchor="w",
        font=("Segoe UI", 13, "bold"),
    )

    state = {"start_x": 0, "start_y": 0, "rect_id": None, "label_id": None}

    def on_press(event: tk.Event) -> None:
        state["start_x"] = event.x
        state["start_y"] = event.y
        if state["rect_id"]:
            canvas.delete(state["rect_id"])
        if state["label_id"]:
            canvas.delete(state["label_id"])
        state["rect_id"] = canvas.create_rectangle(
            event.x,
            event.y,
            event.x,
            event.y,
            outline=accent_color,
            width=3,
            fill="#1e293b",
            stipple="gray25",
        )
        state["label_id"] = canvas.create_text(
            event.x,
            max(16, event.y - 14),
            text="",
            fill="#ffffff",
            anchor="sw",
            font=("Segoe UI", 11, "bold"),
        )

    def on_drag(event: tk.Event) -> None:
        if not state["rect_id"]:
            return
        x0, y0 = state["start_x"], state["start_y"]
        x1, y1 = event.x, event.y
        canvas.coords(state["rect_id"], x0, y0, x1, y1)
        w = abs(x1 - x0)
        h = abs(y1 - y0)
        canvas.coords(state["label_id"], min(x0, x1), max(16, min(y0, y1) - 10))
        canvas.itemconfigure(state["label_id"], text=f"{w} × {h} px")

    def on_release(event: tk.Event) -> None:
        x0, y0 = state["start_x"], state["start_y"]
        x1, y1 = event.x, event.y
        left = min(x0, x1) + v_left
        top = min(y0, y1) + v_top
        width = abs(x1 - x0)
        height = abs(y1 - y0)
        if width >= 25 and height >= 18:
            result["region"] = Region(left=left, top=top, width=width, height=height)
        overlay.destroy()

    def on_cancel(_event: tk.Event) -> None:
        result["region"] = None
        overlay.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    overlay.bind("<Escape>", on_cancel)
    overlay.bind("<Button-3>", on_cancel)
    overlay.focus_force()
    overlay.grab_set()
    parent.wait_window(overlay)

    return result["region"]


class RegionOutlineOverlay:
    """
    Pokazuje cienką, przezroczystą ramkę wokół obserwowanego obszaru napisów.
    Ramka jest 'click-through' — nie przeszkadza w klikaniu w okno PS Remote Play.
    """

    TRANSPARENT_KEY = "#ff00ff"

    def __init__(self, parent: tk.Misc, color: str = "#22d3ee") -> None:
        self._parent = parent
        self._color = color
        self._win: Optional[tk.Toplevel] = None

    def show(self, region: Optional[Region]) -> None:
        self.hide()
        if region is None or not region.is_valid():
            return

        win = tk.Toplevel(self._parent)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-transparentcolor", self.TRANSPARENT_KEY)
        win.configure(bg=self.TRANSPARENT_KEY)
        win.geometry(f"{region.width}x{region.height}+{region.left}+{region.top}")

        canvas = tk.Canvas(
            win,
            width=region.width,
            height=region.height,
            bg=self.TRANSPARENT_KEY,
            highlightthickness=0,
        )
        canvas.pack(fill=tk.BOTH, expand=True)
        canvas.create_rectangle(
            1,
            1,
            region.width - 2,
            region.height - 2,
            outline=self._color,
            width=3,
        )

        win.update_idletasks()
        try:
            hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
            if not hwnd:
                hwnd = win.winfo_id()
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ctypes.windll.user32.SetWindowLongW(
                hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT
            )
        except Exception:
            pass

        self._win = win

    def hide(self) -> None:
        if self._win is not None:
            try:
                self._win.destroy()
            except Exception:
                pass
            self._win = None
