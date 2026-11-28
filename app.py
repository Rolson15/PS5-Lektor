"""
PS5-Lektor — czytnik napisów i celów z ekranu PS Remote Play po polsku.
Stworzony z myślą o wygodnym graniu na PS5 przez PS Remote Play.
"""

from __future__ import annotations

import asyncio
import datetime
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional

import mss

from config import APP_DIR, AppConfig, Region, load_config, save_config
from hotkeys import GlobalHotkeyManager, VK_F8, VK_F9, VK_F10
from ocr_engine import (
    WindowsOcrReader,
    capture_region,
    default_subtitle_region_for_window,
    enable_dpi_awareness,
    find_ps_remote_play_window,
)
from region_selector import RegionOutlineOverlay, select_region_overlay
from text_filter import SubtitleStabilizer, clean_ocr_text, is_meaningful_text
from tts_engine import AVAILABLE_VOICES, SpeechEngine

TRANSCRIPT_FILE = APP_DIR / "historia_napisow.txt"


class PS5LektorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("PS5-Lektor — Czytnik napisów z PS Remote Play")
        self.root.geometry("700x755")
        self.root.minsize(640, 680)
        self.root.configure(bg="#0f172a")

        self.cfg: AppConfig = load_config()
        self.running = False
        self._scan_thread: Optional[threading.Thread] = None
        self._stop_scan = threading.Event()
        self._force_read_event = threading.Event()
        self._last_spoken_text = ""

        # Nakładki podglądu obszarów
        self._primary_outline = RegionOutlineOverlay(self.root, color="#22d3ee")
        self._secondary_outline = RegionOutlineOverlay(self.root, color="#f59e0b")

        # Silnik OCR
        try:
            self.ocr = WindowsOcrReader(lang_tag="pl")
            self.ocr_status_text = f"OCR Windows gotowy ({self.ocr.language_tag})"
        except Exception as exc:
            self.ocr = None
            self.ocr_status_text = f"Błąd OCR: {exc}"

        # Silnik mowy
        self.speech = SpeechEngine(
            voice=self.cfg.voice,
            rate_percent=self.cfg.rate_percent,
            pitch_level=self.cfg.pitch_level,
            volume=self.cfg.volume,
            on_status=self._on_speech_status,
        )

        self._build_ui()
        self._refresh_region_labels()
        self._update_outlines()

        # Globalne skróty klawiszowe (działają nawet gdy fokus jest w PS Remote Play)
        self.hotkeys = GlobalHotkeyManager()
        self.hotkeys.register(1, VK_F8, lambda: self.root.after(0, self.toggle_running))
        self.hotkeys.register(2, VK_F9, lambda: self.root.after(0, self.read_now_or_repeat))
        self.hotkeys.register(3, VK_F10, lambda: self.root.after(0, self.silence_now))
        self.hotkeys.start()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ UI --

    def _build_ui(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        bg = "#0f172a"
        card_bg = "#1e293b"
        fg = "#f8fafc"
        muted = "#94a3b8"

        container = tk.Frame(self.root, bg=bg, padx=16, pady=14)
        container.pack(fill=tk.BOTH, expand=True)

        # --- Nagłówek + duży przycisk START/STOP ---
        top_row = tk.Frame(container, bg=bg)
        top_row.pack(fill=tk.X, pady=(0, 12))

        title_col = tk.Frame(top_row, bg=bg)
        title_col.pack(side=tk.LEFT, fill=tk.X, expand=True)

        tk.Label(
            title_col,
            text="PS5-Lektor",
            font=("Segoe UI", 20, "bold"),
            fg=fg,
            bg=bg,
        ).pack(anchor="w")

        self.status_label = tk.Label(
            title_col,
            text=f"⏸ Zatrzymany • {self.ocr_status_text}",
            font=("Segoe UI", 10),
            fg="#fbbf24",
            bg=bg,
        )
        self.status_label.pack(anchor="w")

        self.start_btn = tk.Button(
            top_row,
            text="▶  START (F8)",
            command=self.toggle_running,
            font=("Segoe UI", 13, "bold"),
            bg="#16a34a",
            fg="#ffffff",
            activebackground="#15803d",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=22,
            pady=10,
            cursor="hand2",
        )
        self.start_btn.pack(side=tk.RIGHT)

        # --- Karta 1: Obszar ekranu ---
        area_card = tk.LabelFrame(
            container,
            text="  1. Obszar ekranu do czytania (PS Remote Play)  ",
            font=("Segoe UI", 10, "bold"),
            fg="#38bdf8",
            bg=card_bg,
            padx=12,
            pady=10,
            bd=1,
            relief=tk.GROOVE,
        )
        area_card.pack(fill=tk.X, pady=(0, 10))

        btn_row1 = tk.Frame(area_card, bg=card_bg)
        btn_row1.pack(fill=tk.X, pady=(0, 6))

        tk.Button(
            btn_row1,
            text="🔍 Wykryj okno PS Remote Play",
            command=self.auto_detect_remote_play,
            font=("Segoe UI", 10, "bold"),
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            btn_row1,
            text="📐 Zaznacz napisy myszką (dół ekranu)",
            command=self.pick_primary_region,
            font=("Segoe UI", 10, "bold"),
            bg="#334155",
            fg="#ffffff",
            activebackground="#475569",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        self.primary_region_lbl = tk.Label(
            area_card,
            text="",
            font=("Segoe UI", 9),
            fg=muted,
            bg=card_bg,
        )
        self.primary_region_lbl.pack(anchor="w", pady=(2, 6))

        # Drugi opcjonalny obszar (np. cel misji / wskazówka na górze lub z boku)
        btn_row2 = tk.Frame(area_card, bg=card_bg)
        btn_row2.pack(fill=tk.X)

        self.secondary_enabled_var = tk.BooleanVar(value=self.cfg.secondary_enabled)
        tk.Checkbutton(
            btn_row2,
            text="Włącz 2. obszar (np. aktualne zadanie / cel)",
            variable=self.secondary_enabled_var,
            command=self._on_settings_changed,
            font=("Segoe UI", 9),
            fg=fg,
            bg=card_bg,
            selectcolor="#0f172a",
            activebackground=card_bg,
            activeforeground=fg,
        ).pack(side=tk.LEFT)

        tk.Button(
            btn_row2,
            text="🎯 Zaznacz 2. obszar",
            command=self.pick_secondary_region,
            font=("Segoe UI", 9),
            bg="#475569",
            fg="#ffffff",
            activebackground="#64748b",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(10, 0))

        self.secondary_region_lbl = tk.Label(
            area_card,
            text="",
            font=("Segoe UI", 9),
            fg=muted,
            bg=card_bg,
        )
        self.secondary_region_lbl.pack(anchor="w", pady=(2, 4))

        self.show_frame_var = tk.BooleanVar(value=self.cfg.show_overlay_frame)
        tk.Checkbutton(
            area_card,
            text="Pokaż kolorową ramkę obszaru na ekranie (nie przeszkadza w klikaniu)",
            variable=self.show_frame_var,
            command=self._on_settings_changed,
            font=("Segoe UI", 9),
            fg=fg,
            bg=card_bg,
            selectcolor="#0f172a",
            activebackground=card_bg,
            activeforeground=fg,
        ).pack(anchor="w")

        # --- Karta 2: Lektor i zachowanie ---
        voice_card = tk.LabelFrame(
            container,
            text="  2. Lektor po polsku i opcje czytania  ",
            font=("Segoe UI", 10, "bold"),
            fg="#38bdf8",
            bg=card_bg,
            padx=12,
            pady=10,
            bd=1,
            relief=tk.GROOVE,
        )
        voice_card.pack(fill=tk.X, pady=(0, 10))

        v_row = tk.Frame(voice_card, bg=card_bg)
        v_row.pack(fill=tk.X, pady=(0, 8))

        tk.Label(v_row, text="Głos:", font=("Segoe UI", 10), fg=fg, bg=card_bg).pack(side=tk.LEFT)

        self._voice_labels = list(AVAILABLE_VOICES.values())
        self._voice_keys = list(AVAILABLE_VOICES.keys())
        current_voice_label = AVAILABLE_VOICES.get(self.cfg.voice, self._voice_labels[0])
        self.voice_var = tk.StringVar(value=current_voice_label)

        voice_combo = ttk.Combobox(
            v_row,
            textvariable=self.voice_var,
            values=self._voice_labels,
            state="readonly",
            width=40,
        )
        voice_combo.pack(side=tk.LEFT, padx=(8, 12))
        voice_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_changed())

        tk.Button(
            v_row,
            text="🧪 Test głosu",
            command=self.test_voice,
            font=("Segoe UI", 9, "bold"),
            bg="#334155",
            fg="#ffffff",
            activebackground="#475569",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        # Suwaki: szybkość, grubość (ton) i głośność
        sliders_row = tk.Frame(voice_card, bg=card_bg)
        sliders_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(sliders_row, text="Szybkość:", font=("Segoe UI", 9), fg=fg, bg=card_bg).pack(side=tk.LEFT)
        self.rate_var = tk.IntVar(value=self.cfg.rate_percent)
        self.rate_lbl = tk.Label(sliders_row, text=f"{self.cfg.rate_percent:+d}%", font=("Segoe UI", 9, "bold"), fg="#38bdf8", bg=card_bg, width=5)
        self.rate_lbl.pack(side=tk.LEFT)
        tk.Scale(
            sliders_row,
            from_=-30,
            to=50,
            resolution=5,
            orient=tk.HORIZONTAL,
            variable=self.rate_var,
            showvalue=False,
            bg=card_bg,
            fg=fg,
            troughcolor="#0f172a",
            highlightthickness=0,
            length=150,
            command=lambda _v: self._on_settings_changed(),
        ).pack(side=tk.LEFT, padx=(4, 18))

        tk.Label(sliders_row, text="Głośność:", font=("Segoe UI", 9), fg=fg, bg=card_bg).pack(side=tk.LEFT)
        self.vol_var = tk.IntVar(value=int(self.cfg.volume * 100))
        self.vol_lbl = tk.Label(sliders_row, text=f"{int(self.cfg.volume * 100)}%", font=("Segoe UI", 9, "bold"), fg="#38bdf8", bg=card_bg, width=5)
        self.vol_lbl.pack(side=tk.LEFT)
        tk.Scale(
            sliders_row,
            from_=20,
            to=100,
            resolution=5,
            orient=tk.HORIZONTAL,
            variable=self.vol_var,
            showvalue=False,
            bg=card_bg,
            fg=fg,
            troughcolor="#0f172a",
            highlightthickness=0,
            length=130,
            command=lambda _v: self._on_settings_changed(),
        ).pack(side=tk.LEFT, padx=(4, 0))

        pitch_row = tk.Frame(voice_card, bg=card_bg)
        pitch_row.pack(fill=tk.X, pady=(0, 8))

        tk.Label(pitch_row, text="Grubość głosu:", font=("Segoe UI", 9), fg=fg, bg=card_bg).pack(side=tk.LEFT)
        self.pitch_var = tk.IntVar(value=self.cfg.pitch_level)
        self.pitch_lbl = tk.Label(
            pitch_row,
            text=self._format_pitch_label(self.cfg.pitch_level),
            font=("Segoe UI", 9, "bold"),
            fg="#38bdf8",
            bg=card_bg,
            width=15,
            anchor="w",
        )
        self.pitch_lbl.pack(side=tk.LEFT, padx=(6, 4))
        tk.Label(pitch_row, text="grubszy", font=("Segoe UI", 8), fg=muted, bg=card_bg).pack(side=tk.LEFT)
        tk.Scale(
            pitch_row,
            from_=-10,
            to=10,
            resolution=1,
            orient=tk.HORIZONTAL,
            variable=self.pitch_var,
            showvalue=False,
            bg=card_bg,
            fg=fg,
            troughcolor="#0f172a",
            highlightthickness=0,
            length=220,
            command=lambda _v: self._on_settings_changed(),
        ).pack(side=tk.LEFT, padx=(4, 4))
        tk.Label(pitch_row, text="wyższy", font=("Segoe UI", 8), fg=muted, bg=card_bg).pack(side=tk.LEFT)

        # Checkboxy zachowania
        self.interrupt_var = tk.BooleanVar(value=self.cfg.interrupt_on_new)
        tk.Checkbutton(
            voice_card,
            text="Przerwij poprzednią kwestię, gdy pojawi się nowa (zapobiega nawarstwianiu dialogów)",
            variable=self.interrupt_var,
            command=self._on_settings_changed,
            font=("Segoe UI", 9),
            fg=fg,
            bg=card_bg,
            selectcolor="#0f172a",
            activebackground=card_bg,
            activeforeground=fg,
        ).pack(anchor="w")

        self.instant_var = tk.BooleanVar(value=self.cfg.instant_mode)
        tk.Checkbutton(
            voice_card,
            text="⚡ Tryb błyskawiczny (czytaj od 1. wykrytej klatki bez czekania — najszybsza reakcja)",
            variable=self.instant_var,
            command=self._on_settings_changed,
            font=("Segoe UI", 9),
            fg=fg,
            bg=card_bg,
            selectcolor="#0f172a",
            activebackground=card_bg,
            activeforeground=fg,
        ).pack(anchor="w")

        self.contrast_var = tk.BooleanVar(value=self.cfg.high_contrast_mode)
        tk.Checkbutton(
            voice_card,
            text="Tryb wysokiego kontrastu (włącz, jeśli napisy są białe/żółte na bardzo jasnym, ruchomym tle)",
            variable=self.contrast_var,
            command=self._on_settings_changed,
            font=("Segoe UI", 9),
            fg=fg,
            bg=card_bg,
            selectcolor="#0f172a",
            activebackground=card_bg,
            activeforeground=fg,
        ).pack(anchor="w")

        self.save_log_var = tk.BooleanVar(value=self.cfg.save_transcript)
        tk.Checkbutton(
            voice_card,
            text="Zapisuj przeczytane napisy do pliku historia_napisow.txt",
            variable=self.save_log_var,
            command=self._on_settings_changed,
            font=("Segoe UI", 9),
            fg=fg,
            bg=card_bg,
            selectcolor="#0f172a",
            activebackground=card_bg,
            activeforeground=fg,
        ).pack(anchor="w")

        # Szybkie przyciski sterujące
        action_row = tk.Frame(voice_card, bg=card_bg)
        action_row.pack(fill=tk.X, pady=(8, 0))

        tk.Button(
            action_row,
            text="🔊 Czytaj teraz / Powtórz (F9)",
            command=self.read_now_or_repeat,
            font=("Segoe UI", 9, "bold"),
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#1d4ed8",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=5,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            action_row,
            text="🔇 Ucisz (F10)",
            command=self.silence_now,
            font=("Segoe UI", 9, "bold"),
            bg="#dc2626",
            fg="#ffffff",
            activebackground="#b91c1c",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            padx=12,
            pady=5,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        # --- Karta 3: Podgląd rozpoznanego tekstu na żywo ---
        log_card = tk.LabelFrame(
            container,
            text="  3. Ostatnio odczytany tekst z gry  ",
            font=("Segoe UI", 10, "bold"),
            fg="#38bdf8",
            bg=card_bg,
            padx=10,
            pady=8,
            bd=1,
            relief=tk.GROOVE,
        )
        log_card.pack(fill=tk.BOTH, expand=True)

        self.log_box = tk.Text(
            log_card,
            height=9,
            font=("Segoe UI", 12),
            bg="#0b1220",
            fg="#f1f5f9",
            insertbackground="#f1f5f9",
            wrap=tk.WORD,
            relief=tk.FLAT,
            padx=10,
            pady=8,
            state=tk.DISABLED,
        )
        self.log_box.pack(fill=tk.BOTH, expand=True)

        # Stopka ze skrótami
        tk.Label(
            container,
            text="Skróty działające w tle podczas gry:   F8 = Start / Stop    •    F9 = Przeczytaj teraz / Powtórz    •    F10 = Ucisz",
            font=("Segoe UI", 9),
            fg=muted,
            bg=bg,
        ).pack(anchor="center", pady=(8, 0))

    # ------------------------------------------------------------ Helpers --

    def _append_log(self, text: str, prefix: str = "") -> None:
        now = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{now}] {prefix}{text}\n"
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, line)
        # Utrzymuj rozsądną długość historii w oknie
        if int(self.log_box.index("end-1c").split(".")[0]) > 120:
            self.log_box.delete("1.0", "30.0")
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

        if self.cfg.save_transcript:
            try:
                with TRANSCRIPT_FILE.open("a", encoding="utf-8") as f:
                    f.write(line)
            except Exception:
                pass

    def _refresh_region_labels(self) -> None:
        r1 = self.cfg.get_primary_region()
        if r1:
            self.primary_region_lbl.configure(
                text=f"Obszar napisów: x={r1.left}, y={r1.top}, szer. {r1.width} px × wys. {r1.height} px",
                fg="#4ade80",
            )
        else:
            self.primary_region_lbl.configure(
                text="Nie zaznaczono jeszcze obszaru — kliknij 'Wykryj okno PS Remote Play' lub zaznacz myszką.",
                fg="#fbbf24",
            )

        r2 = self.cfg.get_secondary_region()
        if r2:
            self.secondary_region_lbl.configure(
                text=f"2. obszar (cel/zadanie): x={r2.left}, y={r2.top}, {r2.width} × {r2.height} px",
                fg="#fbbf24" if self.cfg.secondary_enabled else "#64748b",
            )
        else:
            self.secondary_region_lbl.configure(
                text="2. obszar nie został jeszcze zaznaczony (opcjonalny).",
                fg="#64748b",
            )

    def _update_outlines(self) -> None:
        if self.cfg.show_overlay_frame:
            self._primary_outline.show(self.cfg.get_primary_region())
            if self.cfg.secondary_enabled:
                self._secondary_outline.show(self.cfg.get_secondary_region())
            else:
                self._secondary_outline.hide()
        else:
            self._primary_outline.hide()
            self._secondary_outline.hide()

    @staticmethod
    def _format_pitch_label(level: int) -> str:
        if level == 0:
            return "0 (normalny)"
        if level < 0:
            return f"{level} (grubszy)"
        return f"+{level} (wyższy)"

    def _on_settings_changed(self) -> None:
        selected_label = self.voice_var.get()
        for key, label in AVAILABLE_VOICES.items():
            if label == selected_label:
                self.cfg.voice = key
                break

        self.cfg.rate_percent = int(self.rate_var.get())
        self.cfg.pitch_level = int(self.pitch_var.get())
        self.cfg.volume = round(self.vol_var.get() / 100.0, 2)
        self.cfg.interrupt_on_new = bool(self.interrupt_var.get())
        self.cfg.instant_mode = bool(self.instant_var.get())
        self.cfg.high_contrast_mode = bool(self.contrast_var.get())
        self.cfg.secondary_enabled = bool(self.secondary_enabled_var.get())
        self.cfg.show_overlay_frame = bool(self.show_frame_var.get())
        self.cfg.save_transcript = bool(self.save_log_var.get())

        self.rate_lbl.configure(text=f"{self.cfg.rate_percent:+d}%")
        self.pitch_lbl.configure(text=self._format_pitch_label(self.cfg.pitch_level))
        self.vol_lbl.configure(text=f"{int(self.cfg.volume * 100)}%")

        self.speech.configure(
            voice=self.cfg.voice,
            rate_percent=self.cfg.rate_percent,
            pitch_level=self.cfg.pitch_level,
            volume=self.cfg.volume,
        )
        save_config(self.cfg)
        self._refresh_region_labels()
        self._update_outlines()

    def _on_speech_status(self, status: str) -> None:
        def _update() -> None:
            if status == "speaking":
                self.status_label.configure(text="🔊 Lektor czyta na głos...", fg="#38bdf8")
            elif status == "idle":
                if self.running:
                    self.status_label.configure(text="🟢 Nasłuchuję nowych napisów na ekranie...", fg="#4ade80")
                else:
                    self.status_label.configure(text=f"⏸ Zatrzymany • {self.ocr_status_text}", fg="#fbbf24")
            else:
                self.status_label.configure(text=status, fg="#f87171")

        try:
            self.root.after(0, _update)
        except Exception:
            pass

    # ------------------------------------------------------------ Actions --

    def auto_detect_remote_play(self) -> None:
        found = find_ps_remote_play_window()
        if not found:
            messagebox.showwarning(
                "Nie znaleziono PS Remote Play",
                "Nie wykryto otwartego okna 'PS Remote Play'.\n\n"
                "Uruchom PS Remote Play, a potem kliknij ponownie albo użyj przycisku "
                "'Zaznacz napisy myszką'.",
            )
            return
        title, win_rect = found
        sub_region = default_subtitle_region_for_window(win_rect)
        self.cfg.primary_region = sub_region.to_mss()
        save_config(self.cfg)
        self._refresh_region_labels()
        self._update_outlines()
        self._append_log(f"Wykryto okno '{title}' i ustawiono domyślny obszar napisów na dole ekranu.", prefix="ℹ️ ")

    def pick_primary_region(self) -> None:
        self._primary_outline.hide()
        self._secondary_outline.hide()
        self.root.withdraw()
        self.root.update()
        time.sleep(0.15)
        region = select_region_overlay(
            self.root,
            prompt_text="Zaznacz myszką obszar NAPISÓW (zwykle dół ekranu gry). ESC anuluje.",
            accent_color="#22d3ee",
        )
        self.root.deiconify()
        self.root.lift()
        if region:
            self.cfg.primary_region = region.to_mss()
            save_config(self.cfg)
            self._refresh_region_labels()
            self._append_log(
                f"Ustawiono obszar napisów ({region.width}×{region.height} px).",
                prefix="📐 ",
            )
        self._update_outlines()

    def pick_secondary_region(self) -> None:
        self._primary_outline.hide()
        self._secondary_outline.hide()
        self.root.withdraw()
        self.root.update()
        time.sleep(0.15)
        region = select_region_overlay(
            self.root,
            prompt_text="Zaznacz 2. obszar — np. CEL MISJI / WSKAZÓWKĘ dla gracza. ESC anuluje.",
            accent_color="#f59e0b",
        )
        self.root.deiconify()
        self.root.lift()
        if region:
            self.cfg.secondary_region = region.to_mss()
            self.cfg.secondary_enabled = True
            self.secondary_enabled_var.set(True)
            save_config(self.cfg)
            self._refresh_region_labels()
            self._append_log(
                f"Ustawiono 2. obszar ({region.width}×{region.height} px).",
                prefix="🎯 ",
            )
        self._update_outlines()

    def test_voice(self) -> None:
        self.speech.speak(
            "Cześć! Lektor PS5 działa poprawnie. Będę czytać na głos dialogi oraz wskazówki z gry.",
            interrupt=True,
        )

    def silence_now(self) -> None:
        self.speech.stop_speaking()

    def read_now_or_repeat(self) -> None:
        if self.running:
            self._force_read_event.set()
            return
        if self._last_spoken_text:
            self.speech.speak(self._last_spoken_text, interrupt=True)
            return
        # Jeśli zatrzymany, zrób jednorazowy skan zaznaczonego obszaru
        region = self.cfg.get_primary_region()
        if region and self.ocr:
            threading.Thread(target=self._single_read_once, args=(region,), daemon=True).start()

    def _single_read_once(self, region: Region) -> None:
        try:
            with mss.mss() as sct:
                img = capture_region(sct, region)
            text = clean_ocr_text(
                self.ocr.recognize_image(img, high_contrast=self.cfg.high_contrast_mode)
            )
            if is_meaningful_text(text, min_chars=self.cfg.min_chars):
                self._last_spoken_text = text
                self.root.after(0, lambda t=text: self._append_log(t))
                self.speech.speak(text, interrupt=True)
            else:
                self.speech.speak("Nie widzę teraz żadnego tekstu w zaznaczonym obszarze.", interrupt=True)
        except Exception as exc:
            self.root.after(0, lambda e=exc: self._append_log(f"Błąd odczytu: {e}", prefix="⚠️ "))

    def toggle_running(self) -> None:
        if self.running:
            self.stop_monitoring()
        else:
            self.start_monitoring()

    def start_monitoring(self) -> None:
        if self.ocr is None:
            messagebox.showerror("Brak OCR", self.ocr_status_text)
            return

        if not self.cfg.get_primary_region():
            # Spróbuj automatycznie znaleźć PS Remote Play zanim poprosisz użytkownika
            found = find_ps_remote_play_window()
            if found:
                _, win_rect = found
                self.cfg.primary_region = default_subtitle_region_for_window(win_rect).to_mss()
                save_config(self.cfg)
                self._refresh_region_labels()
            else:
                messagebox.showinfo(
                    "Najpierw zaznacz obszar",
                    "Zaznacz najpierw obszar na ekranie, gdzie pojawiają się napisy w grze "
                    "(przycisk 'Zaznacz napisy myszką' lub 'Wykryj okno PS Remote Play').",
                )
                return

        self.running = True
        self._stop_scan.clear()
        self._force_read_event.clear()
        self.start_btn.configure(text="⏹  STOP (F8)", bg="#dc2626", activebackground="#b91c1c")
        self.status_label.configure(text="🟢 Nasłuchuję nowych napisów na ekranie...", fg="#4ade80")
        self._update_outlines()

        self._scan_thread = threading.Thread(target=self._monitor_loop, name="OCRMonitor", daemon=True)
        self._scan_thread.start()

    def stop_monitoring(self) -> None:
        self.running = False
        self._stop_scan.set()
        self.speech.stop_speaking()
        self.start_btn.configure(text="▶  START (F8)", bg="#16a34a", activebackground="#15803d")
        self.status_label.configure(text=f"⏸ Zatrzymany • {self.ocr_status_text}", fg="#fbbf24")

    # --------------------------------------------------------- OCR Loop --

    def _monitor_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        primary_stab = SubtitleStabilizer(
            similarity_threshold=self.cfg.similarity_threshold,
            stability_scans=1 if self.cfg.instant_mode else self.cfg.stability_scans,
            min_chars=self.cfg.min_chars,
        )
        secondary_stab = SubtitleStabilizer(
            similarity_threshold=self.cfg.similarity_threshold,
            stability_scans=2,
            min_chars=self.cfg.min_chars,
            repeat_cooldown_sec=30.0,
        )

        try:
            with mss.mss() as sct:
                while not self._stop_scan.is_set():
                    t0 = time.monotonic()
                    primary_stab.stability_scans = 1 if self.cfg.instant_mode else self.cfg.stability_scans
                    force_now = self._force_read_event.is_set()
                    if force_now:
                        self._force_read_event.clear()

                    r1 = self.cfg.get_primary_region()
                    if r1 is not None and self.ocr is not None:
                        try:
                            img1 = capture_region(sct, r1)
                            raw1 = loop.run_until_complete(
                                self.ocr.recognize_image_async(
                                    img1, high_contrast=self.cfg.high_contrast_mode
                                )
                            )
                            if force_now:
                                cleaned = clean_ocr_text(raw1)
                                if is_meaningful_text(cleaned, min_chars=self.cfg.min_chars):
                                    self._speak_detected(cleaned, prefix="🔁 ")
                                elif self._last_spoken_text:
                                    self.speech.speak(self._last_spoken_text, interrupt=True)
                            else:
                                ready1 = primary_stab.feed(raw1)
                                if ready1:
                                    self._speak_detected(ready1)
                        except Exception as exc:
                            self.root.after(
                                0,
                                lambda e=exc: self._append_log(f"Błąd skanowania: {e}", prefix="⚠️ "),
                            )

                    if self.cfg.secondary_enabled and self.ocr is not None:
                        r2 = self.cfg.get_secondary_region()
                        if r2 is not None:
                            try:
                                img2 = capture_region(sct, r2)
                                raw2 = loop.run_until_complete(
                                    self.ocr.recognize_image_async(
                                        img2, high_contrast=self.cfg.high_contrast_mode
                                    )
                                )
                                ready2 = secondary_stab.feed(raw2)
                                if ready2:
                                    self._speak_detected(ready2, prefix="🎯 Cel: ", spoken_prefix="Cel: ")
                            except Exception:
                                pass

                    elapsed = time.monotonic() - t0
                    target_delay = max(0.08, self.cfg.scan_interval_ms / 1000.0)
                    wait_left = target_delay - elapsed
                    if wait_left > 0:
                        self._stop_scan.wait(timeout=wait_left)
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def _speak_detected(self, text: str, prefix: str = "", spoken_prefix: str = "") -> None:
        self._last_spoken_text = f"{spoken_prefix}{text}"
        self.root.after(0, lambda t=text, p=prefix: self._append_log(t, prefix=p))
        self.speech.speak(f"{spoken_prefix}{text}", interrupt=self.cfg.interrupt_on_new)

    def _on_close(self) -> None:
        self.stop_monitoring()
        self._primary_outline.hide()
        self._secondary_outline.hide()
        self.hotkeys.stop()
        self.speech.shutdown()
        save_config(self.cfg)
        self.root.destroy()


def _run_self_test() -> int:
    """Wbudowany autotest weryfikujący OCR, Piper WAV (dokładny czas trwania), SAPI5 i GUI."""
    import io
    import time as _time
    import pygame
    import pythoncom
    import win32com.client
    from PIL import Image, ImageDraw, ImageFont
    from tts_engine import SpeechEngine, pcm_to_wav_bytes

    log_path = APP_DIR / "selftest_result.txt"
    lines = []
    try:
        # 1. OCR
        img = Image.new("RGB", (800, 120), (20, 25, 35))
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.truetype(r"C:\Windows\Fonts\segoeui.ttf", 30)
        except Exception:
            font = ImageFont.load_default()
        draw.text((40, 40), "Idź na północ i otwórz bramę.", fill=(255, 255, 255), font=font)
        ocr = WindowsOcrReader("pl")
        t_ocr = _time.perf_counter()
        text = ocr.recognize_image(img)
        ocr_ms = (_time.perf_counter() - t_ocr) * 1000
        assert "bram" in text.lower(), f"OCR failed: {text}"
        lines.append(f"OCR_OK ({ocr_ms:.0f} ms): {text}")

        # 2. Lokalny Piper TTS + weryfikacja poprawnej długości WAV (brak przyspieszenia 2x!)
        se = SpeechEngine(voice="piper:pl_PL-darkman-medium", rate_percent=0, pitch_level=0, volume=0.0)
        voice_obj = se._load_piper_voice("piper:pl_PL-darkman-medium")
        t_p = _time.perf_counter()
        chunks = list(voice_obj.synthesize("Naciśnij kwadrat, aby otworzyć ciężkie drzwi."))
        p_ms = (_time.perf_counter() - t_p) * 1000
        c0 = chunks[0]
        expected_sec = len(c0.audio_int16_bytes) / (2 * c0.sample_rate)
        wav = pcm_to_wav_bytes(c0.audio_int16_bytes, c0.sample_rate, c0.sample_channels)
        snd = pygame.mixer.Sound(file=io.BytesIO(wav))
        actual_sec = snd.get_length()
        # Czas odtwarzania w pygame musi zgadzać się z oczekiwanym czasem WAV (±5%)
        assert abs(actual_sec - expected_sec) < 0.15, f"Pitch/speed mismatch: expected {expected_sec:.2f}s, got {actual_sec:.2f}s"
        lines.append(f"PIPER_WAV_OK ({p_ms:.0f} ms): expected={expected_sec:.2f}s, pygame={actual_sec:.2f}s")

        # 3. Natywny Windows SAPI5 (Paulina) w wątku SpeechWorker z volume=0 (cichy test wywołania + przerwania)
        se.configure(voice="offline", rate_percent=0, pitch_level=-3, volume=0.0)
        se.speak("Test głosu systemowego Windows z obniżonym tonem.", interrupt=True)
        _time.sleep(0.35)
        se.stop_speaking()
        se.shutdown()

        pythoncom.CoInitialize()
        sp = win32com.client.Dispatch("SAPI.SpVoice")
        vcount = sp.GetVoices().Count
        pythoncom.CoUninitialize()
        lines.append(f"WINDOWS_SAPI5_OK: {vcount} voices")

        # 4. GUI init
        enable_dpi_awareness()
        root = tk.Tk()
        root.withdraw()
        app_inst = PS5LektorApp(root)
        root.update()
        app_inst._on_close()
        lines.append("GUI_OK")
        lines.append("ALL_EXE_TESTS_PASSED")
        log_path.write_text("\n".join(lines), encoding="utf-8")
        return 0
    except Exception as exc:
        import traceback
        lines.append(f"ERROR: {exc}\n{traceback.format_exc()}")
        log_path.write_text("\n".join(lines), encoding="utf-8")
        return 1


def main() -> None:
    import sys
    if "--self-test" in sys.argv:
        raise SystemExit(_run_self_test())

    enable_dpi_awareness()
    root = tk.Tk()
    PS5LektorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
