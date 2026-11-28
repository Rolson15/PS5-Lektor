"""Inteligentne filtrowanie i deduplikacja napisów rozpoznanych z gry."""

from __future__ import annotations

import re
import time
from collections import deque
from difflib import SequenceMatcher
from typing import Deque, Optional, Tuple

# Usuwa typowe śmieci OCR (ciągi samych symboli, puste nawiasy, przypadkowe kreski)
_NOISE_CHARS_RE = re.compile(r"[|_~`^\\<>]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
# Sprawdza, czy tekst zawiera wystarczająco dużo normalnych polskich/łacińskich liter
_LETTERS_RE = re.compile(r"[A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż]")
_ALNUM_RE = re.compile(r"[A-Za-zĄĆĘŁŃÓŚŹŻąćęłńóśźż0-9]")


def clean_ocr_text(raw: str) -> str:
    """Czyści surowy tekst z OCR do naturalnej postaci dla lektora."""
    if not raw:
        return ""
    text = raw.replace("\r", " ").replace("\n", " ")
    text = _NOISE_CHARS_RE.sub(" ", text)
    # Usuń zbędne spacje przed znakami interpunkcyjnymi
    text = re.sub(r"\s+([.,!?;:])", r"\1", text)
    text = _MULTI_SPACE_RE.sub(" ", text).strip()
    # Usuń pojedyncze śmieciowe znaki na samych krańcach (poza literami/cyframi/interpunkcją)
    text = text.strip(" -–—•·*#=")
    return text


def is_meaningful_text(text: str, min_chars: int = 3) -> bool:
    """Odrzuca szum z tła gry (np. pojedyncze cyfry, ikony przycisków, artefakty)."""
    if not text or len(text) < min_chars:
        return False
    letters = _LETTERS_RE.findall(text)
    if len(letters) < min_chars:
        return False
    alnum = _ALNUM_RE.findall(text)
    # Jeśli większość tekstu to dziwne symbole zamiast liter/cyfr -> szum
    if len(alnum) / max(1, len(text.replace(" ", ""))) < 0.55:
        return False
    return True


def normalize_for_compare(text: str) -> str:
    """Normalizuje tekst do porównywania podobieństwa (bez wielkości liter i interpunkcji)."""
    t = text.lower()
    t = re.sub(r"[^a-ząćęłńóśźż0-9\s]", "", t)
    return _MULTI_SPACE_RE.sub(" ", t).strip()


def similarity(a: str, b: str) -> float:
    na = normalize_for_compare(a)
    nb = normalize_for_compare(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    return SequenceMatcher(None, na, nb).ratio()


class SubtitleStabilizer:
    """
    Stabilizuje napisy wykrywane co ułamek sekundy:
    - ignoruje drgania OCR (drobne różnice 1-2 liter),
    - czeka aż tekst przestanie się "dopisywać" (efekt maszyny do pisania / fade-in),
    - pamięta niedawno odczytane kwestie, żeby nie powtarzać tego samego tekstu,
    - pozwala przeczytać tylko nową część, gdy gra dopisuje drugą linijkę pod pierwszą.
    """

    def __init__(
        self,
        similarity_threshold: float = 0.82,
        stability_scans: int = 2,
        min_chars: int = 3,
        recent_memory_size: int = 4,
        repeat_cooldown_sec: float = 12.0,
    ) -> None:
        self.similarity_threshold = similarity_threshold
        self.stability_scans = max(1, stability_scans)
        self.min_chars = min_chars
        self.repeat_cooldown_sec = repeat_cooldown_sec

        self._candidate_text: str = ""
        self._candidate_hits: int = 0
        self._last_spoken_text: str = ""
        self._recent_spoken: Deque[Tuple[str, float]] = deque(maxlen=recent_memory_size)
        self._empty_scans: int = 0

    def reset(self) -> None:
        self._candidate_text = ""
        self._candidate_hits = 0
        self._last_spoken_text = ""
        self._recent_spoken.clear()
        self._empty_scans = 0

    def _was_recently_spoken(self, text: str, now: float) -> bool:
        for prev_text, ts in self._recent_spoken:
            if now - ts > self.repeat_cooldown_sec:
                continue
            if similarity(text, prev_text) >= self.similarity_threshold:
                return True
        return False

    def _extract_new_suffix(self, candidate: str) -> str:
        """
        Jeśli napisy wyświetlają się w oknie czatu / dwóch linijkach i nowa linia
        dopisuje się pod starą, wyciąga samą nową końcówkę.
        """
        if not self._last_spoken_text:
            return candidate
        norm_prev = normalize_for_compare(self._last_spoken_text)
        norm_cand = normalize_for_compare(candidate)
        if not norm_prev or len(norm_cand) <= len(norm_prev) + 4:
            return candidate

        # Jeśli początek nowego tekstu bardzo przypomina poprzednio przeczytany
        prefix = norm_cand[: len(norm_prev)]
        if SequenceMatcher(None, norm_prev, prefix).ratio() >= 0.86:
            # Spróbuj uciąć zbliżoną liczbę słów od początku oryginału
            prev_words = self._last_spoken_text.split()
            cand_words = candidate.split()
            if len(cand_words) > len(prev_words):
                tail = " ".join(cand_words[len(prev_words) :]).strip()
                if is_meaningful_text(tail, min_chars=self.min_chars):
                    return tail
        return candidate

    def feed(self, raw_text: str) -> Optional[str]:
        """
        Przyjmuje nowy wynik OCR.
        Zwraca tekst gotowy do przeczytania albo None, jeśli nie ma nowej wiadomości.
        """
        cleaned = clean_ocr_text(raw_text)
        now = time.monotonic()

        if not is_meaningful_text(cleaned, min_chars=self.min_chars):
            self._empty_scans += 1
            if self._empty_scans >= 3:
                self._candidate_text = ""
                self._candidate_hits = 0
            return None

        self._empty_scans = 0

        # Czy to dokładnie to samo, co aktualny kandydat?
        if self._candidate_text and similarity(cleaned, self._candidate_text) >= self.similarity_threshold:
            # Preferuj dłuższą / pełniejszą wersję kandydata (np. mniej uciętych znaków)
            if len(cleaned) > len(self._candidate_text):
                self._candidate_text = cleaned
            self._candidate_hits += 1
        else:
            self._candidate_text = cleaned
            self._candidate_hits = 1

        if self._candidate_hits < self.stability_scans:
            return None

        ready_text = self._candidate_text

        # Sprawdź czy to nie powtórzenie ostatnio odczytanej kwestii
        if self._last_spoken_text and similarity(ready_text, self._last_spoken_text) >= self.similarity_threshold:
            return None

        if self._was_recently_spoken(ready_text, now):
            return None

        to_speak = self._extract_new_suffix(ready_text)
        self._last_spoken_text = ready_text
        self._recent_spoken.append((ready_text, now))
        return to_speak
