"""
Lektor głosowy o bardzo niskim opóźnieniu z regulacją szybkości, głośności i grubości (tonu) głosu:
- Piper TTS (lokalne polskie głosy neuronowe Darkman / Gosia — ok. 150 ms, 100% offline, poprawny WAV),
- Natywny głos systemowy Windows SAPI5 (Microsoft Paulina — natychmiastowy start ~20 ms, 100% offline),
- Microsoft Edge TTS (Marek / Zofia — opcjonalne głosy online).
"""

from __future__ import annotations

import asyncio
import io
import queue
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import edge_tts
import pygame

from config import APP_DIR

AVAILABLE_VOICES = {
    "piper:pl_PL-darkman-medium": "⚡ Darkman (PL - męski, lokalny naturalny)",
    "piper:pl_PL-gosia-medium": "⚡ Gosia (PL - damski, lokalny naturalny)",
    "offline": "⚡ Systemowy Windows (Paulina PL — natychmiastowy)",
    "pl-PL-MarekNeural": "Marek (PL - online Edge, wolniejszy)",
    "pl-PL-ZofiaNeural": "Zofia (PL - online Edge, wolniejszy)",
}

PIPER_SAMPLE_RATE = 22050
MAX_QUEUE_PENDING = 2

# Flagi Windows SAPI5 SpVoice.Speak
SVSFlagsAsync = 1
SVSFPurgeBeforeSpeak = 2
SVSFIsXML = 8
SRSEDone = 1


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


def pcm_to_wav_bytes(pcm_int16: bytes, sample_rate: int, channels: int = 1) -> bytes:
    """
    Pakuje surowe próbki PCM int16 w poprawny nagłówek WAV w pamięci.
    Dzięki temu pygame.mixer zawsze odtwarza dokładną częstotliwość i liczbę kanałów
    (nawet gdy karta dźwiękowa Windows działa w trybie stereo 44100/48000 Hz).
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit int16
        wf.setframerate(max(8000, int(sample_rate)))
        wf.writeframes(pcm_int16)
    return buf.getvalue()


class SpeechEngine:
    """
    Asynchroniczny lektor zoptymalizowany pod szybkie napisy w grach:
    - odtwarza lokalne głosy Piper jako WAV w pamięci (poprawne tempo i naturalna barwa, start ~150 ms),
    - natywny Windows SAPI5 (SAPI.SpVoice z CoInitialize) — 0 ms opóźnienia i pewne przerywanie,
    - pełna regulacja grubości (tonu) głosu (-10..+10) dla wszystkich silników,
    - natychmiastowe przerywanie (<15 ms) lub limit kolejki (maks. 2 oczekujące kwestie).
    """

    def __init__(
        self,
        voice: str = "piper:pl_PL-darkman-medium",
        rate_percent: int = 5,
        pitch_level: int = 0,
        volume: float = 1.0,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._voice = voice
        self._rate_percent = rate_percent
        self._pitch_level = max(-10, min(10, int(pitch_level)))
        self._volume = max(0.1, min(1.0, volume))
        self._on_status = on_status

        self._lock = threading.Lock()
        self._generation = 0
        self._queue: queue.Queue[Tuple[int, str]] = queue.Queue()
        self._stop_event = threading.Event()
        self._interrupt_event = threading.Event()
        self._mixer_ready = False
        self._channel: Optional[pygame.mixer.Channel] = None
        self._sapi_voice = None
        self._piper_cache: Dict[str, object] = {}

        self._init_mixer()
        self._worker = threading.Thread(target=self._run_worker, name="SpeechWorker", daemon=True)
        self._worker.start()

    def _init_mixer(self) -> None:
        try:
            if not pygame.mixer.get_init():
                pygame.mixer.init(
                    frequency=44100,
                    size=-16,
                    channels=2,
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
        pitch_level: Optional[int] = None,
        volume: Optional[float] = None,
    ) -> None:
        voice_changed_to_piper = False
        with self._lock:
            if voice is not None and voice != self._voice:
                self._voice = voice
                voice_changed_to_piper = voice.startswith("piper:")
            if rate_percent is not None:
                self._rate_percent = max(-40, min(60, int(rate_percent)))
            if pitch_level is not None:
                self._pitch_level = max(-10, min(10, int(pitch_level)))
            if volume is not None:
                self._volume = max(0.1, min(1.0, float(volume)))
                if self._mixer_ready:
                    try:
                        if self._channel is not None:
                            self._channel.set_volume(self._volume)
                        pygame.mixer.music.set_volume(self._volume)
                    except Exception:
                        pass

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
                self._stop_pygame_audio_now()
            else:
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
            self._stop_pygame_audio_now()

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

    def _stop_pygame_audio_now(self) -> None:
        if self._mixer_ready:
            try:
                if self._channel is not None:
                    self._channel.stop()
                pygame.mixer.music.stop()
            except Exception:
                pass

    def _is_cancelled(self, gen: int) -> bool:
        if self._stop_event.is_set() or self._interrupt_event.is_set():
            return True
        with self._lock:
            return gen != self._generation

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

    def _speak_piper(
        self,
        text: str,
        voice_key: str,
        rate_percent: int,
        pitch_level: int,
        volume: float,
        gen: int,
    ) -> None:
        from piper.config import SynthesisConfig

        if not self._mixer_ready:
            self._init_mixer()
        if not self._mixer_ready or self._channel is None:
            return

        voice_obj = self._load_piper_voice(voice_key)
        if self._is_cancelled(gen):
            return

        # pitch_level: -10 (grubszy/niższy 0.78x) .. 0 (1.0x naturalny) .. +10 (cieńszy 1.22x)
        pitch_factor = max(0.75, min(1.25, 1.0 + pitch_level * 0.022))
        speed_factor = max(0.65, min(1.65, 1.0 + rate_percent / 100.0))
        # Kompensujemy zmianę częstotliwości próbkowania tak, aby szybkość mowy była dokładnie taka, jak ustawił użytkownik
        length_scale = max(0.55, min(1.65, pitch_factor / speed_factor))
        syn_cfg = SynthesisConfig(length_scale=length_scale)

        for chunk in voice_obj.synthesize(text, syn_config=syn_cfg):
            if self._is_cancelled(gen):
                self._channel.stop()
                return

            pcm_bytes = chunk.audio_int16_bytes
            if not pcm_bytes:
                continue

            base_sr = int(getattr(chunk, "sample_rate", PIPER_SAMPLE_RATE) or PIPER_SAMPLE_RATE)
            channels = int(getattr(chunk, "sample_channels", 1) or 1)
            effective_sr = int(round(base_sr * pitch_factor))

            wav_bytes = pcm_to_wav_bytes(pcm_bytes, sample_rate=effective_sr, channels=channels)
            sound = pygame.mixer.Sound(file=io.BytesIO(wav_bytes))
            sound.set_volume(volume)

            while self._channel.get_busy():
                if self._is_cancelled(gen):
                    self._channel.stop()
                    return
                time.sleep(0.015)

            if self._is_cancelled(gen):
                return

            self._channel.set_volume(volume)
            self._channel.play(sound)

        while self._channel.get_busy():
            if self._is_cancelled(gen):
                self._channel.stop()
                return
            time.sleep(0.015)

    # ---------------------------------------------- Natywny Windows SAPI5 --

    def _ensure_sapi5(self):
        if self._sapi_voice is not None:
            return self._sapi_voice

        import win32com.client

        sp = win32com.client.Dispatch("SAPI.SpVoice")
        # Wybierz polski głos (np. Microsoft Paulina Desktop - Polish)
        voices = sp.GetVoices()
        for i in range(voices.Count):
            v = voices.Item(i)
            desc = (v.GetDescription() or "").lower()
            vid = (v.Id or "").lower()
            if "polish" in desc or "paulina" in desc or "pl-pl" in vid or "pl_pl" in vid:
                sp.Voice = v
                break
        self._sapi_voice = sp
        return sp

    def _speak_sapi5(
        self,
        text: str,
        rate_percent: int,
        pitch_level: int,
        volume: float,
        gen: int,
    ) -> None:
        try:
            sp = self._ensure_sapi5()
            if self._is_cancelled(gen):
                return

            # SAPI5 Rate: -10..+10 (0 = normalna prędkość; +50% ≈ +4, -30% ≈ -3)
            sapi_rate = max(-10, min(10, int(round(rate_percent / 10.0))))
            sp.Rate = sapi_rate
            sp.Volume = max(0, min(100, int(round(volume * 100))))

            # Natywna zmiana grubości/tonu głosu w SAPI5 XML (-10..+10)
            sapi_pitch = max(-10, min(10, int(pitch_level)))
            safe_text = xml_escape(text)
            xml_payload = f'<pitch absmiddle="{sapi_pitch}">{safe_text}</pitch>'

            sp.Speak(xml_payload, SVSFlagsAsync | SVSFPurgeBeforeSpeak | SVSFIsXML)

            # Czekaj aż skończy mówić, jednocześnie reagując na przerwanie w <15 ms
            while True:
                if self._is_cancelled(gen):
                    sp.Speak("", SVSFlagsAsync | SVSFPurgeBeforeSpeak)
                    return
                if sp.Status.RunningState == SRSEDone:
                    return
                time.sleep(0.015)
        except Exception as exc:
            self._emit_status(f"Błąd głosu Windows SAPI5: {exc}")

    # ---------------------------------------------------------- Edge TTS --

    async def _synthesize_edge_tts(
        self, text: str, voice: str, rate_percent: int, pitch_level: int
    ) -> bytes:
        rate_str = f"{rate_percent:+d}%"
        pitch_hz = int(pitch_level * 5)
        pitch_str = f"{pitch_hz:+d}Hz"
        communicate = edge_tts.Communicate(
            text=text, voice=voice, rate=rate_str, pitch=pitch_str
        )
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

    # ------------------------------------------------------------ Worker --

    def _run_worker(self) -> None:
        import pythoncom

        pythoncom.CoInitialize()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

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
                    pitch_level = self._pitch_level
                    volume = self._volume
                    self._interrupt_event.clear()

                self._emit_status("speaking")

                if voice.startswith("piper:"):
                    try:
                        self._speak_piper(text, voice, rate_percent, pitch_level, volume, gen)
                    except Exception:
                        if not self._is_cancelled(gen):
                            self._emit_status("Przełączam zapasowo na głos Windows")
                            self._speak_sapi5(text, rate_percent, pitch_level, volume, gen)
                elif voice == "offline":
                    self._speak_sapi5(text, rate_percent, pitch_level, volume, gen)
                else:
                    try:
                        audio = loop.run_until_complete(
                            asyncio.wait_for(
                                self._synthesize_edge_tts(text, voice, rate_percent, pitch_level),
                                timeout=8.0,
                            )
                        )
                        if not self._is_cancelled(gen):
                            self._play_mp3_bytes(audio, gen)
                    except Exception:
                        if not self._is_cancelled(gen):
                            self._emit_status("Brak sieci — przełączam na głos lokalny")
                            self._speak_sapi5(text, rate_percent, pitch_level, volume, gen)

                self._emit_status("idle")
        finally:
            try:
                if self._sapi_voice is not None:
                    self._sapi_voice.Speak("", SVSFlagsAsync | SVSFPurgeBeforeSpeak)
                    self._sapi_voice = None
            except Exception:
                pass
            try:
                loop.close()
            except Exception:
                pass
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
