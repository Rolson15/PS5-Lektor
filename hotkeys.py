"""Globalne skróty klawiszowe Windows (RegisterHotKey) bez uprawnień administratora."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Callable, Dict

# Kody klawiszy wirtualnych Windows
VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_NOREPEAT = 0x4000


class GlobalHotkeyManager:
    """Nasłuchuje globalnych klawiszy F8 / F9 / F10 w osobnym wątku Win32."""

    def __init__(self) -> None:
        self._callbacks: Dict[int, Callable[[], None]] = {}
        self._key_defs: Dict[int, int] = {}
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._running = False

    def register(self, hotkey_id: int, vk_code: int, callback: Callable[[], None]) -> None:
        self._key_defs[hotkey_id] = vk_code
        self._callbacks[hotkey_id] = callback

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="GlobalHotkeys", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass

    def _loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = kernel32.GetCurrentThreadId()

        registered_ids = []
        for hid, vk in self._key_defs.items():
            if user32.RegisterHotKey(None, hid, MOD_NOREPEAT, vk):
                registered_ids.append(hid)

        msg = wintypes.MSG()
        try:
            while self._running:
                res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    hid = int(msg.wParam)
                    cb = self._callbacks.get(hid)
                    if cb:
                        try:
                            cb()
                        except Exception:
                            pass
        finally:
            for hid in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass
