"""Przechwytywanie ekranu (mss) + szybki polski OCR (Windows.Media.Ocr) + wykrywanie okna PS Remote Play."""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
from typing import List, Optional, Tuple

import mss
from PIL import Image, ImageEnhance, ImageOps

from config import Region


def enable_dpi_awareness() -> None:
    """Włącza tryb Per-Monitor DPI Aware, aby współrzędne ekranu były w 100% zgodne z mss."""
    try:
        # Windows 10 1703+: DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def get_virtual_screen_bounds() -> Tuple[int, int, int, int]:
    """Zwraca (left, top, width, height) dla całego pulpitu (wszystkich monitorów)."""
    user32 = ctypes.windll.user32
    left = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    top = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    width = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
    height = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    return int(left), int(top), int(width), int(height)


def find_ps_remote_play_window() -> Optional[Tuple[str, Region]]:
    """
    Szuka widocznego okna PS Remote Play (lub Chiaki) i zwraca (tytuł_okna, Region całego okna).
    """
    user32 = ctypes.windll.user32
    found: List[Tuple[str, Region]] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        lower = title.lower()
        if any(k in lower for k in ("ps remote play", "remote play", "chiaki")):
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w >= 200 and h >= 150:
                    found.append((title, Region(rect.left, rect.top, w, h)))
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    if not found:
        return None
    # Wybierz największe pasujące okno
    found.sort(key=lambda item: item[1].width * item[1].height, reverse=True)
    return found[0]


def default_subtitle_region_for_window(win: Region) -> Region:
    """Wyznacza domyślny pasek napisów na dole okna gry (środkowe 84% szerokości, dolne 26% wysokości)."""
    margin_x = int(win.width * 0.08)
    top_offset = int(win.height * 0.70)
    height = int(win.height * 0.26)
    return Region(
        left=win.left + margin_x,
        top=win.top + top_offset,
        width=max(100, win.width - 2 * margin_x),
        height=max(40, height),
    )


def preprocess_for_ocr(img: Image.Image, high_contrast: bool = False) -> Image.Image:
    """
    Przygotowuje wycinek z gry pod Windows OCR:
    - powiększa małe napisy (2x Lanczos), żeby polskie znaki diakrytyczne były ostre,
    - w trybie wysokiego kontrastu izoluje jasne napisy (białe/żółte/jasnoniebieskie) na ciemnym tle.
    """
    w, h = img.size
    if h < 320:
        scale = 2.0 if h < 200 else 1.5
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    if high_contrast:
        # Wyciągnij jasne napisy z gier (białe, żółte, jasnoniebieskie) na kontrastowe tło
        gray = ImageOps.grayscale(img)
        bright = ImageEnhance.Contrast(gray).enhance(2.2)
        # Binarny próg dla jasnych napisów -> czarny tekst na białym tle (najlepsze dla OCR)
        bw = bright.point(lambda p: 0 if p >= 175 else 255)
        return bw.convert("RGBA")

    return img.convert("RGBA")


class WindowsOcrReader:
    """Natywny silnik OCR Windows (WinRT Windows.Media.Ocr) dla języka polskiego."""

    def __init__(self, lang_tag: str = "pl") -> None:
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        self._engine = None
        # Najpierw spróbuj dokładnie wskazanego języka (pl)
        try:
            lang = Language(lang_tag)
            if OcrEngine.is_language_supported(lang):
                self._engine = OcrEngine.try_create_from_language(lang)
        except Exception:
            self._engine = None

        # Jeśli nie udało się dla 'pl', sprawdź dostępne języki (np. pl-PL)
        if self._engine is None:
            for avail in OcrEngine.available_recognizer_languages:
                if avail.language_tag.lower().startswith(lang_tag.lower()):
                    self._engine = OcrEngine.try_create_from_language(avail)
                    break

        if self._engine is None:
            self._engine = OcrEngine.try_create_from_user_profile_languages()

        if self._engine is None:
            raise RuntimeError(
                "Nie znaleziono silnika Windows OCR. Zainstaluj pakiet języka polskiego w Ustawieniach Windows."
            )

        self.language_tag = self._engine.recognizer_language.language_tag

    async def recognize_image_async(self, img: Image.Image, high_contrast: bool = False) -> str:
        from winrt.windows.graphics.imaging import (
            BitmapAlphaMode,
            BitmapPixelFormat,
            SoftwareBitmap,
        )
        from winrt.windows.storage.streams import DataWriter

        prepared = preprocess_for_ocr(img, high_contrast=high_contrast)
        width, height = prepared.size
        raw_bytes = prepared.tobytes("raw", "RGBA")

        writer = DataWriter()
        writer.write_bytes(raw_bytes)
        ibuffer = writer.detach_buffer()

        bitmap = SoftwareBitmap.create_copy_from_buffer(
            ibuffer,
            BitmapPixelFormat.RGBA8,
            width,
            height,
            BitmapAlphaMode.STRAIGHT,
        )

        result = await self._engine.recognize_async(bitmap)
        # Łączymy linie w kolejności od góry do dołu
        lines = [line.text.strip() for line in result.lines if line.text.strip()]
        return " ".join(lines)

    def recognize_image(self, img: Image.Image, high_contrast: bool = False) -> str:
        return asyncio.run(self.recognize_image_async(img, high_contrast=high_contrast))


def capture_region(sct: mss.mss, region: Region) -> Image.Image:
    """Robi błyskawiczny zrzut wybranego prostokąta ekranu jako PIL.Image (RGB)."""
    shot = sct.grab(region.to_mss())
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
