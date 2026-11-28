"""
Lektor głosowy o bardzo niskim opóźnieniu:
- Piper TTS (lokalne polskie głosy neuronowe Gosia / Darkman — ok. 150 ms opóźnienia, 100% offline),
- Microsoft Edge TTS (Marek / Zofia — opcjonalne głosy online),
- Systemowy Windows SAPI5 (natychmiastowy zapasowy głos offline).
"""

from __future__ import annotations

import asyncio
import io
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import edge_tts
import pygame

from config import APP_DIR

AVAILABLE_VOICES = {
    "piper:pl_PL-gosia-medium": "⚡ Gosia (PL - błyskawiczny lokalny, zalecany)",
    "piper:pl_PL-darkman-medium": "⚡ Darkman (PL - męski, błyskawiczny lokalny)",
    "offline": "⚡ Systemowy Windows (natychmiastowy)",
    "pl-PL-MarekNeural": "Marek (PL - online Edge, wyższe opóźnienie)",
    "pl-PL-ZofiaNeural": "Zofia (PL - online Edge, wyższe opóźnienie)",
}

PIPER_SAMPLE_RATE = 22050
MAX_QUEUE_PENDING = 2


def get_voices_dir() -> Path:
    """Zwraca katalog z modelami Piper (.onnx) zarówno dla wersji źródłowej, jak i .exe."""
    candidates = [APP_DIR / "voices"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "voices")
    for c in candidates:
        if c.exists():
            return c
    d = APP_DIR / "voices"
    d.mkdir(parents=True, exist_ok=True)
    return d


class SpeechEngine:
    """
    Asynchroniczny lektor zoptymalizowany pod szybkie napisy w grach:
    - odtwarza lokalne głosy Piper bezpośrednio jako PCM w RAM (start w ~120-200 ms),
    - wstępnie ładuje i rozgrzewa model Piper przy starcie aplikacji,
    - natychmiast przerywa poprzednią wypowiedź (<5 ms) gdy pojawi się nowa,
    - w trybie kolejki ogranicza bufor do maks. 2 oczekujących kwestii, żeby tekst się nie nawarstwiał.
    """

    def __init__(
        self,
        voice: str = "piper:pl_PL-gosia-medium",
        rate_percent: int = 15,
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
        self._channel: Optional[pygame.mixer.Channel] = None
        self._offline_engine = None
        self._piper_cache: Dict[str, object] = {}

        self._init_mixer()
        self._worker = threading.Thread(target=self._run_worker, name="SpeechWorker", daemon=True)
        self._worker.start()

    def _init_mixer(self) -> None:
        try:
            if not pygame.mixer.get_init():
                pygame.mixer.init(
                    frequency=PIPER_SAMPLE_RATE,
                    size=-16,
                    channels=1,
                    buffer=512,
                )
            self._channel = pygame.mixer.Channel(0)
            self._channel.set_volume(self._volume)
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

    def configure(
        self,
        voice: Optional[str] = None,
        rate_percent: Optional[int] = None,
        volume: Optional[float] = None,
    ) -> None:
        voice_changed_to_piper = False
        with self._lock:
            if voice is not None and voice != self._voice:
                self._voice = voice
                voice_changed_to_piper = voice.startswith("piper:")
            if rate_percent is not None:
                self._rate_percent = max(-40, min(60, int(rate_percent)))
            if volume is not None:
                self._volume = max(0.1, min(1.0, float(volume)))
                if self._mixer_ready:
                    try:
                        if self._channel is not None:
                            self._channel.set_volume(self._volume)
                        pygame.mixer.music.set_volume(self._volume)
                    except Exception:
                        pass

        # Rozgrzej nowo wybrany model Piper w tle, żeby kolejne zdanie było natychmiastowe
        if voice_changed_to_piper:
            threading.Thread(
                target=self._warmup_piper_voice,
                args=(voice,),
                name="PiperWarmup",
                daemon=True,
            ).start()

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
            else:
                # Zapobiegaj nawarstwianiu: zostaw maksymalnie MAX_QUEUE_PENDING najnowszych linii
                while self._queue.qsize() >= MAX_QUEUE_PENDING:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        break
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
                if self._channel is not None:
                    self._channel.stop()
                pygame.mixer.music.stop()
            except Exception:
                pass
        if self._offline_engine is not None:
            try:
                self._offline_engine.stop()
            except Exception:
                pass

    # --------------------------------------------------------- Piper TTS --

    def _load_piper_voice(self, voice_key: str):
        model_name = voice_key.split(":", 1)[1]
        if model_name in self._piper_cache:
            return self._piper_cache[model_name]

        import piper
        from piper.download_voices import download_voice
        from piper.voice import PiperVoice

        vdir = get_voices_dir()
        onnx_path = vdir / f"{model_name}.onnx"
        json_path = vdir / f"{model_name}.onnx.json"

        if not onnx_path.exists() or not json_path.exists():
            self._emit_status(f"Pobieram lokalny głos {model_name}...")
            download_voice(model_name, vdir)

        espeak_dir = Path(piper.__file__).resolve().parent / "espeak-ng-data"
        voice_obj = PiperVoice.load(
            str(onnx_path),
            config_path=str(json_path) if json_path.exists() else None,
            espeak_data_dir=espeak_dir if espeak_dir.exists() else None,
        )
        # Krótkie rozgrzanie ONNX Runtime, żeby 1. zdanie w grze było błyskawiczne
        try:
            list(voice_obj.synthesize("a"))
        except Exception:
            pass

        self._piper_cache[model_name] = voice_obj
        return voice_obj

    def _warmup_piper_voice(self, voice_key: str) -> None:
        try:
            self._load_piper_voice(voice_key)
        except Exception:
            pass

    def _is_cancelled(self, gen: int) -> bool:
        if self._stop_event.is_set() or self._interrupt_event.is_set():
            return True
        with self._lock:
            return gen != self._generation

    def _speak_piper(self, text: str, voice_key: str, rate_percent: int, volume: float, gen: int) -> None:
        from piper.config import SynthesisConfig

        if not self._mixer_ready:
            self._init_mixer()
        if not self._mixer_ready or self._channel is None:
            return

        voice_obj = self._load_piper_voice(voice_key)
        if self._is_cancelled(gen):
            return

        # length_scale < 1.0 przyspiesza mowę naturalnie bez zmiany barwy głosu
        speed_factor = max(0.6, min(1.75, 1.0 + rate_percent / 100.0))
        length_scale = 1.0 / speed_factor
        syn_cfg = SynthesisConfig(length_scale=length_scale)

        for chunk in voice_obj.synthesize(text, syn_config=syn_cfg):
            if self._is_cancelled(gen):
                self._channel.stop()
                return

            pcm_bytes = chunk.audio_int16_bytes
            if not pcm_bytes:
                continue

            sound = pygame.mixer.Sound(buffer=pcm_bytes)
            sound.set_volume(volume)

            # Jeśli poprzedni fragment zdania jeszcze gra, poczekaj aż skończy (lub przerwij natychmiast)
            while self._channel.get_busy():
                if self._is_cancelled(gen):
                    self._channel.stop()
                    return
                time.sleep(0.015)

            if self._is_cancelled(gen):
                return

            self._channel.set_volume(volume)
            self._channel.play(sound)

        # Poczekaj na zakończenie ostatniego fragmentu
        while self._channel.get_busy():
            if self._is_cancelled(gen):
                self._channel.stop()
                return
            time.sleep(0.015)

    # ---------------------------------------------------------- Edge TTS --

    async def _synthesize_edge_tts(self, text: str, voice: str, rate_percent: int) -> bytes:
        rate_str = f"{rate_percent:+d}%"
        communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate_str)
        chunks = bytearray()
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                chunks.extend(chunk["data"])
        return bytes(chunks)

    def _play_mp3_bytes(self, mp3_data: bytes, gen: int) -> None:
        if not mp3_data:
            return
        if not self._mixer_ready:
            self._init_mixer()
        if not self._mixer_ready:
            return
        if self._is_cancelled(gen):
            return

        with self._lock:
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
            if self._is_cancelled(gen):
                try:
                    pygame.mixer.music.stop()
                except Exception:
                    pass
                return
            time.sleep(0.02)

    # ----------------------------------------------------- Offline SAPI5 --

    def _speak_offline(self, text: str, rate_percent: int, volume: float) -> None:
        try:
            import pyttsx3

            if self._offline_engine is None:
                eng = pyttsx3.init()
                for v in eng.getProperty("voices") or []:
                    name = (getattr(v, "name", "") or "").lower()
                    vid = (getattr(v, "id", "") or "").lower()
                    if "polish" in name or "paulina" in name or "pl-pl" in vid or "pl_pl" in vid:
                        eng.setProperty("voice", v.id)
                        break
                self._offline_engine = eng

            base_rate = 195
            self._offline_engine.setProperty("rate", int(base_rate * (1.0 + rate_percent / 100.0)))
            self._offline_engine.setProperty("volume", volume)
            self._offline_engine.say(text)
            self._offline_engine.runAndWait()
        except Exception as exc:
            self._emit_status(f"Błąd głosu offline: {exc}")

    # ------------------------------------------------------------ Worker --

    def _run_worker(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        # Wstępne rozgrzanie domyślnego modelu Piper od razu po starcie programu
        with self._lock:
            initial_voice = self._voice
        if initial_voice.startswith("piper:"):
            self._warmup_piper_voice(initial_voice)

        try:
            while not self._stop_event.is_set():
                try:
                    gen, text = self._queue.get(timeout=0.15)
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

                if voice.startswith("piper:"):
                    try:
                        self._speak_piper(text, voice, rate_percent, volume, gen)
                    except Exception:
                        if not self._is_cancelled(gen):
                            self._emit_status("Przełączam zapasowo na głos Windows")
                            self._speak_offline(text, rate_percent, volume)
                elif voice == "offline":
                    self._speak_offline(text, rate_percent, volume)
                else:
                    try:
                        audio = loop.run_until_complete(
                            asyncio.wait_for(
                                self._synthesize_edge_tts(text, voice, rate_percent),
                                timeout=8.0,
                            )
                        )
                        if not self._is_cancelled(gen):
                            self._play_mp3_bytes(audio, gen)
                    except Exception:
                        if not self._is_cancelled(gen):
                            self._emit_status("Brak sieci — przełączam na lokalny głos")
                            try:
                                self._speak_piper(
                                    text, "piper:pl_PL-gosia-medium", rate_percent, volume, gen
                                )
                            except Exception:
                                self._speak_offline(text, rate_percent, volume)

                self._emit_status("idle")
        finally:
            try:
                loop.close()
            except Exception:
                pass
