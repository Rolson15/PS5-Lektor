"""Lektor głosowy: naturalne polskie głosy Microsoft Edge TTS + zapasowy głos offline Windows."""

from __future__ import annotations

import asyncio
import io
import queue
import threading
import time
from typing import Callable, Optional, Tuple

import edge_tts
import pygame

AVAILABLE_VOICES = {
    "pl-PL-MarekNeural": "Marek (PL - męski, naturalny)",
    "pl-PL-ZofiaNeural": "Zofia (PL - damski, naturalny)",
    "offline": "Systemowy Windows (100% offline)",
}


class SpeechEngine:
    """
    Asynchroniczny lektor z obsługą:
    - natychmiastowego przerywania poprzedniej wypowiedzi (interrupt=True),
    - trybu kolejki (interrupt=False),
    - automatycznego przełączenia na głos offline Windows w razie braku internetu.
    """

    def __init__(
        self,
        voice: str = "pl-PL-MarekNeural",
        rate_percent: int = 10,
        volume: float = 1.0,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._voice = voice
        self._rate_percent = rate_percent
        self._volume = max(0.1, min(1.0, volume))
        self._on_status = on_status

        self._lock = threading.Lock()
        self._generation = 0
        self._queue: queue.Queue[Tuple[int, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._interrupt_event = threading.Event()
        self._mixer_ready = False
        self._offline_engine = None

        self._init_mixer()
        self._worker = threading.Thread(target=self._run_worker, name="SpeechWorker", daemon=True)
        self._worker.start()

    def _init_mixer(self) -> None:
        try:
            if not pygame.mixer.get_init():
                pygame.mixer.init(frequency=24000, size=-16, channels=1, buffer=1024)
            pygame.mixer.music.set_volume(self._volume)
            self._mixer_ready = True
        except Exception as exc:
            self._mixer_ready = False
            self._emit_status(f"Błąd audio pygame: {exc}")

    def _emit_status(self, msg: str) -> None:
        if self._on_status:
            try:
                self._on_status(msg)
            except Exception:
                pass

    def configure(self, voice: Optional[str] = None, rate_percent: Optional[int] = None, volume: Optional[float] = None) -> None:
        with self._lock:
            if voice is not None:
                self._voice = voice
            if rate_percent is not None:
                self._rate_percent = max(-40, min(60, int(rate_percent)))
            if volume is not None:
                self._volume = max(0.1, min(1.0, float(volume)))
                if self._mixer_ready:
                    try:
                        pygame.mixer.music.set_volume(self._volume)
                    except Exception:
                        pass

    def speak(self, text: str, interrupt: bool = True) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        with self._lock:
            if interrupt:
                self._generation += 1
                self._clear_queue_locked()
                self._interrupt_event.set()
                self._stop_audio_now()
            gen = self._generation
        self._queue.put((gen, cleaned))

    def stop_speaking(self) -> None:
        with self._lock:
            self._generation += 1
            self._clear_queue_locked()
            self._interrupt_event.set()
            self._stop_audio_now()

    def shutdown(self) -> None:
        self._stop_event.set()
        self.stop_speaking()
        self._queue.put((-1, ""))

    def _clear_queue_locked(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _stop_audio_now(self) -> None:
        if self._mixer_ready:
            try:
                pygame.mixer.music.stop()
            except Exception:
                pass
        if self._offline_engine is not None:
            try:
                self._offline_engine.stop()
            except Exception:
                pass

    async def _synthesize_edge_tts(self, text: str, voice: str, rate_percent: int) -> bytes:
        rate_str = f"{rate_percent:+d}%"
        communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate_str)
        chunks = bytearray()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                chunks.extend(chunk["data"])
        return bytes(chunks)

    def _speak_offline(self, text: str, rate_percent: int, volume: float) -> None:
        try:
            import pyttsx3

            if self._offline_engine is None:
                eng = pyttsx3.init()
                # Wybierz polski głos SAPI5 jeśli jest zainstalowany (np. Paulina)
                for v in eng.getProperty("voices") or []:
                    name = (getattr(v, "name", "") or "").lower()
                    vid = (getattr(v, "id", "") or "").lower()
                    if "polish" in name or "paulina" in name or "pl-pl" in vid or "pl_pl" in vid:
                        eng.setProperty("voice", v.id)
                        break
                self._offline_engine = eng

            base_rate = 185
            self._offline_engine.setProperty("rate", int(base_rate * (1.0 + rate_percent / 100.0)))
            self._offline_engine.setProperty("volume", volume)
            self._offline_engine.say(text)
            self._offline_engine.runAndWait()
        except Exception as exc:
            self._emit_status(f"Błąd głosu offline: {exc}")

    def _play_mp3_bytes(self, mp3_data: bytes, gen: int) -> None:
        if not mp3_data:
            return
        if not self._mixer_ready:
            self._init_mixer()
        if not self._mixer_ready:
            return

        with self._lock:
            if gen != self._generation:
                return
            volume = self._volume

        try:
            buf = io.BytesIO(mp3_data)
            pygame.mixer.music.load(buf)
            pygame.mixer.music.set_volume(volume)
            pygame.mixer.music.play()
        except Exception as exc:
            self._emit_status(f"Błąd odtwarzania MP3: {exc}")
            return

        while pygame.mixer.music.get_busy():
            if self._stop_event.is_set() or self._interrupt_event.is_set():
                try:
                    pygame.mixer.music.stop()
                except Exception:
                    pass
                return
            with self._lock:
                if gen != self._generation:
                    try:
                        pygame.mixer.music.stop()
                    except Exception:
                        pass
                    return
            time.sleep(0.03)

    def _run_worker(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while not self._stop_event.is_set():
                try:
                    gen, text = self._queue.get(timeout=0.25)
                except queue.Empty:
                    continue

                if self._stop_event.is_set() or not text:
                    continue

                with self._lock:
                    if gen != self._generation:
                        continue
                    voice = self._voice
                    rate_percent = self._rate_percent
                    volume = self._volume
                    self._interrupt_event.clear()

                self._emit_status("speaking")

                if voice == "offline":
                    self._speak_offline(text, rate_percent, volume)
                else:
                    try:
                        audio = loop.run_until_complete(
                            asyncio.wait_for(
                                self._synthesize_edge_tts(text, voice, rate_percent),
                                timeout=8.0,
                            )
                        )
                        with self._lock:
                            still_current = gen == self._generation
                        if still_current and not self._interrupt_event.is_set():
                            self._play_mp3_bytes(audio, gen)
                    except Exception:
                        # Automatyczny fallback offline w razie braku internetu / błędu Edge TTS
                        with self._lock:
                            still_current = gen == self._generation
                        if still_current and not self._interrupt_event.is_set():
                            self._emit_status("Brak sieci — przełączam tymczasowo na głos Windows")
                            self._speak_offline(text, rate_percent, volume)

                self._emit_status("idle")
        finally:
            try:
                loop.close()
            except Exception:
                pass
