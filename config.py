"""Zarządzanie konfiguracją aplikacji PS5-Lektor."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"


@dataclass
class Region:
    left: int
    top: int
    width: int
    height: int

    def to_mss(self) -> Dict[str, int]:
        return {
            "left": int(self.left),
            "top": int(self.top),
            "width": max(10, int(self.width)),
            "height": max(10, int(self.height)),
        }

    def is_valid(self) -> bool:
        return self.width >= 20 and self.height >= 15


@dataclass
class AppConfig:
    # Obszar główny (np. napisy / dialogi na dole ekranu)
    primary_region: Optional[Dict[str, int]] = None
    # Obszar dodatkowy (opcjonalny, np. aktualny cel / wskazówka dla gracza)
    secondary_region: Optional[Dict[str, int]] = None
    secondary_enabled: bool = False

    # Ustawienia lektora (domyślnie szybki lokalny neuronowy Piper PL ~160ms, naturalne tempo)
    voice: str = "piper:pl_PL-darkman-medium"
    rate_percent: int = 5  # od -30 do +50
    pitch_level: int = 0  # grubość/ton głosu: od -10 (bardzo gruby/niski) do +10 (wyższy)
    volume: float = 1.0  # od 0.2 do 1.0
    interrupt_on_new: bool = True  # przerywa poprzednią kwestię przy nowym tekście

    # Ustawienia przechwytywania i OCR (niskie opóźnienie)
    scan_interval_ms: int = 120  # co ile ms sprawdzać ekran (~8 razy/s)
    instant_mode: bool = False  # True = reaguj po 1 skanie (~100ms), False = po 2 skanach (~220ms)
    high_contrast_mode: bool = False  # filtr jasnych napisów dla trudnego tła
    stability_scans: int = 2
    min_chars: int = 3  # ignoruj pojedyncze losowe znaki z HUD
    similarity_threshold: float = 0.82  # powyżej tej wartości uznaj tekst za taki sam
    show_overlay_frame: bool = False  # pokazuj subtelną ramkę zaznaczonego obszaru
    save_transcript: bool = False  # zapisuj odczytane teksty do pliku tekstowego

    def get_primary_region(self) -> Optional[Region]:
        if not self.primary_region:
            return None
        try:
            r = Region(**self.primary_region)
            return r if r.is_valid() else None
        except Exception:
            return None

    def get_secondary_region(self) -> Optional[Region]:
        if not self.secondary_region:
            return None
        try:
            r = Region(**self.secondary_region)
            return r if r.is_valid() else None
        except Exception:
            return None


def load_config() -> AppConfig:
    if not CONFIG_PATH.exists():
        return AppConfig()
    try:
        raw: Dict[str, Any] = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        defaults = asdict(AppConfig())
        merged = {k: raw.get(k, v) for k, v in defaults.items()}
        return AppConfig(**merged)
    except Exception:
        return AppConfig()


def save_config(cfg: AppConfig) -> None:
    CONFIG_PATH.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
