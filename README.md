# PS5-Lektor

Program dla systemu Windows, który czyta na głos po polsku napisy, dialogi oraz zadania z gry wyświetlanej przez **PS Remote Play**.

## Pobieranie gotowej wersji dla Windows (bez instalowania Pythona)
1. Wejdź w zakładkę **Releases** po prawej stronie i pobierz **`PS5-Lektor-Windows.zip`**.
2. Rozpakuj archiwum i uruchom **`PS5-Lektor.exe`**.

## Jak używać?
1. Uruchom **PS Remote Play** i połącz się z konsolą PS5.
2. Uruchom **`PS5-Lektor.exe`** (lub `URUCHOM_PS5_LEKTOR.bat` z wersji źródłowej).
3. Kliknij **„🔍 Wykryj okno PS Remote Play”** (automatycznie ustawi dół ekranu) albo **„📐 Zaznacz napisy myszką”**, aby dokładnie obrysować miejsce napisów.
4. (Opcjonalnie) Zaznacz **2. obszar**, jeśli gra wyświetla aktualny cel / zadanie w innym miejscu.
5. Kliknij **▶ START** (lub naciśnij **F8**).

## Skróty klawiszowe działające w tle (podczas gry)
- **F8** — Start / Stop czytania
- **F9** — Przeczytaj aktualny tekst z ekranu teraz / powtórz ostatnią wypowiedź
- **F10** — Natychmiast ucisz lektora

## Uruchomienie z kodu źródłowego (Python 3.11+)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```

## Wskazówki do gier na PS5
- W ustawieniach gry na PS5 warto włączyć **napisy z ciemnym tłem** oraz **większy rozmiar czcionki** — zwiększa to trafność rozpoznawania tekstu.
- Jeśli w danej grze napisy nie mają tła i zlewają się z jasnym obrazem, zaznacz w programie opcję **„Tryb wysokiego kontrastu”**.
- Wymagany jest system Windows 10/11 z zainstalowanym językiem polskim (wbudowany Windows OCR `pl`).
