"""
utils.py - małe, "czyste" funkcje pomocnicze.

"Czysta" funkcja bierze argumenty i zwraca wynik. Nie dotyka bazy, sieci ani plików,
więc łatwo ją przetestować i można jej użyć w dowolnym miejscu programu.
"""

import re
import unicodedata
from datetime import datetime

import config as cfg


def truncate_text(value, limit=3000):
    value = str(value)

    if len(value) <= limit:
        return value

    return value[:limit] + f"\n... [ucieto, calosc miala {len(value)} znakow]"


def get_now_string():
    return datetime.now(cfg.TIMEZONE).strftime("%d-%m-%Y %H:%M:%S")


def first_non_empty(*values):
    for value in values:
        if value is None:
            continue

        value = str(value).strip()

        if value:
            return value

    return ""


def normalize_name(value):
    value = str(value or "").strip()
    # "l" z kreska nie rozklada sie w NFKD na litere + akcent, wiec zamieniamy je recznie.
    value = value.replace("ł", "l").replace("Ł", "L")
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = " ".join(value.split())
    return value


def token_set(value):
    normalized = normalize_name(value)
    return {token for token in normalized.split() if token}


def names_match(source_name, user_display_name):
    source_normalized = normalize_name(source_name)
    user_normalized = normalize_name(user_display_name)

    if not source_normalized or not user_normalized:
        return False

    if source_normalized == user_normalized:
        return True

    source_tokens = token_set(source_name)
    user_tokens = token_set(user_display_name)

    if len(source_tokens) >= 2 and source_tokens == user_tokens:
        return True

    if len(source_tokens) >= 2 and source_tokens.issubset(user_tokens):
        return True

    if len(user_tokens) >= 2 and user_tokens.issubset(source_tokens):
        return True

    return False


# =========================
# CZAS W REKORDACH CDR
# =========================

def duration_to_seconds(duration):
    duration = str(duration).strip()

    if not duration:
        return None

    try:
        if ":" not in duration:
            return int(float(duration))

        parts = [int(part.strip()) for part in duration.split(":")]

        if len(parts) == 3:
            hours, minutes, seconds = parts
            return hours * 3600 + minutes * 60 + seconds

        if len(parts) == 2:
            minutes, seconds = parts
            return minutes * 60 + seconds

        return None

    except Exception:
        return None


# Formaty znacznikow czasu spotykane w CDR z 3CX (podstawowy: "2026/12/02 16:53:59").
CDR_TIME_FORMATS = (
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y.%m.%d %H:%M:%S",  # format wysylany przez nasz 3CX, np. "2026.12.04 08:12:26"
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y.%m.%d %H:%M:%S.%f",
    "%d/%m/%Y %H:%M:%S",
    "%d-%m-%Y %H:%M:%S",
    "%d.%m.%Y %H:%M:%S",
)


def parse_cdr_time(value):
    """
    Zamienia tekst z CDR na datetime. Zwraca None dla pustego pola, zer i nierozpoznanego formatu.
    Strefa czasowa nie ma znaczenia: liczymy tylko RÓŻNICE czasów z jednego rekordu.
    """

    text = str(value or "").strip()

    if not text or text in ("0", "-"):
        return None

    parsed = None

    for time_format in CDR_TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, time_format)
            break
        except ValueError:
            continue

    if parsed is None:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None

    # Puste daty 3CX bywają zapisane jako 1970/01/01 albo 0001/01/01.
    return parsed if parsed.year >= 2000 else None


def format_seconds(seconds):
    """90 -> "00:01:30". Dla None lub wartości ujemnej zwraca None."""

    if seconds is None or seconds < 0:
        return None

    total = int(seconds)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)

    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def compute_wait_seconds(cdr, answered):
    """
    Ile sekund dzwoniący czekał na linii.
      odebrane:    od początku połączenia do odebrania (time-answered - time-start),
      nieodebrane: od początku połączenia do rozłączenia (time-end - time-start).
    Zwraca None, gdy rekord nie ma potrzebnych znaczników czasu (CDR bez pól time-*).
    """

    start = cdr.get("time_start")
    end = cdr.get("time_answered") if answered else cdr.get("time_end")

    if not start or not end:
        return None

    seconds = (end - start).total_seconds()

    if answered and seconds == 0:
        # Przy polaczeniach przez kolejke/IVR 3CX wpisuje time-answered = time-start (odebrala centrala,
        # nie technik). Wtedy czekanie = caly czas polaczenia minus czas rozmowy (duration).
        time_end = cdr.get("time_end")
        talk = duration_to_seconds(cdr.get("duration") or "")

        if time_end and talk is not None:
            fallback = (time_end - start).total_seconds() - talk

            if fallback > 0:
                return fallback

    return seconds if seconds >= 0 else None
