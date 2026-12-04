"""
cdr_to_glpi.py - GŁÓWNA USŁUGA (to ten plik uruchamia systemd).

Co robi:
  1. łączy się z centralą 3CX i odbiera rekordy rozmów (CDR),
  2. rozpoznaje, czy rozmowa dotyczy numeru IT i czy była odebrana, czy nie,
  3. tworzy ticket w GLPI (treść i przypisanie: tickets.py, komunikacja: glpi_client.py).

Reszta programu jest w osobnych plikach:
  config.py       - ustawienia            utils.py        - małe funkcje pomocnicze
  logger.py       - logi + rotacja        db.py           - baza SQLite
  glpi_client.py  - HTTP do GLPI          glpi_cache.py   - cache userów/sal/telefonów
  tickets.py      - logika ticketów       admin_panel.py  - panel TUI
"""

import csv
import errno
import json
import socket
import time
import traceback
from datetime import datetime
from io import StringIO

import config as cfg
from call_groups import MissedCallCollector, merge_missed_legs
from db import init_db, is_verbose_log_enabled, mark_as_done, mark_as_failed, save_it_cdr
from glpi_cache import refresh_glpi_phones_cache
from glpi_client import GLPIRequestError, create_glpi_ticket
from logger import log
from tickets import (
    build_answered_call_payload,
    build_missed_call_payload,
    resolve_owner_id,
    resolve_ticket_location_id,
)
from utils import duration_to_seconds, parse_cdr_time

# Zabezpieczenie: gdyby 3CX wysyłało dane bez znaku nowej linii, nie pozwalamy
# buforowi rosnąć w nieskończoność.
MAX_CDR_BUFFER_BYTES = 1_000_000

# Co ile sekund petla odbioru "budzi sie" bez danych z 3CX, zeby wyslac ticket z zebranych nieodebranych.
LOOP_TICK_SECONDS = 1.0

# Pola, bez ktorych rekord CDR nie ma sensu, oraz opcjonalne znaczniki czasu (do czasu oczekiwania).
REQUIRED_CDR_FIELDS = ("callid", "duration", "from-no", "from-dispname", "to-no", "final-dn", "final-dispname")
TIME_CDR_FIELDS = (("time-start", "time_start"), ("time-answered", "time_answered"), ("time-end", "time_end"))

_unparsed_time_fields = set()
_missed_collector = None
_warned_no_ring_time = False


# =========================
# ROZPOZNAWANIE ROZMÓW
# =========================

def is_missed_call_ticket_time():
    now = datetime.now(cfg.TIMEZONE)
    return cfg.MISSED_CALL_START_HOUR <= now.hour < cfg.MISSED_CALL_END_HOUR




def is_zero_duration(duration):
    seconds = duration_to_seconds(duration)

    if seconds is None:
        return True

    return seconds == 0


def is_missed_call_cdr(cdr):
    """
    Nieodebrane rozpoznajemy po:
    1. final-dn (lub awaryjnie to-no) jest jednym z naszych numerow IT
    2. duration = 0
    3. lub polaczenie zakonczylo sie bezposrednio na numerze kolejki (517 lub 699) #699 to kolejka z sal wykładowych
    4. lub final-dn to akcja konca kolejki (np. "EndCall"): nikt nie odebral, choc 3CX policzyl kilka sekund
    """

    final_dn = str(cdr.get("final_dn") or "").strip()
    to_no = str(cdr.get("to_no") or "").strip()

    if final_dn.lower() in cfg.MISSED_CALL_END_ACTIONS:
        return to_no in cfg.MISSED_CALL_FINAL_DNS

    target_number = final_dn or to_no

    if target_number not in cfg.MISSED_CALL_FINAL_DNS:
        return False

    if is_zero_duration(cdr.get("duration")):
        return True

    if final_dn in ("517", "225435517", "699", "225435699"):
        return True

    return False


# =========================
# PARSOWANIE CDR
# =========================

def validate_cdr_layout():
    """Zwraca liste problemow z ustawieniem CDR_FIELDS (pusta lista = uklad poprawny)."""

    layout = list(cfg.CDR_FIELDS)
    present = set(layout) | ({"callid"} if "historyid" in layout else set())
    problems = []

    missing = [name for name in REQUIRED_CDR_FIELDS if name not in present]

    if missing:
        problems.append(f"w CDR_FIELDS brakuje wymaganych pol: {', '.join(missing)}")

    duplicates = sorted({name for name in layout if layout.count(name) > 1})

    if duplicates:
        problems.append(f"w CDR_FIELDS powtarzaja sie pola: {', '.join(duplicates)}")

    return problems


def parse_cdr_line(line: str):
    """
    Uklad rekordu CDR jest opisany w config.py (CDR_FIELDS) i musi byc zgodny z ustawieniami 3CX.
    Domyslnie: callid, duration, from-no, from-dispname, to-no, final-dn, final-dispname.
    Opcjonalnie na koncu: time-start, time-answered, time-end (czas oczekiwania w tickecie).

    from-dn dalej pomijamy, bo nie jest nam potrzebne.
    final-dn wraca, bo jest najlepszy do ownera i missed calls.
    """

    reader = csv.reader(StringIO(line))
    values = next(reader)
    values = [v.strip() for v in values]

    layout = list(cfg.CDR_FIELDS)
    named = {name: values[index] for index, name in enumerate(layout) if index < len(values)}

    if "callid" not in named and "historyid" in named:
        named["callid"] = named["historyid"]

    missing = [name for name in REQUIRED_CDR_FIELDS if name not in named]

    if missing:
        raise ValueError(
            f"Za malo wartosci w CDR: {len(values)}. Brakuje pol: {', '.join(missing)}. "
            f"Oczekiwany uklad (CDR_FIELDS): {', '.join(layout)}."
        )

    if len(values) > len(layout) and is_verbose_log_enabled("log_cdr_payload"):
        log("CDR DEBUG", f"CDR ma {len(values)} pol, ale CDR_FIELDS opisuje {len(layout)}. Nadmiarowe sa ignorowane. Sprawdz ustawienia 3CX.")

    callid = named["callid"]

    if callid.startswith("Call "):
        callid = callid[5:]

    named["callid"] = callid

    cdr = {
        "raw_line": line,
        "raw_values_count": len(values),
        "numbered_fields": [
            {"nr": index + 1, "field": name, "value": named.get(name, "")}
            for index, name in enumerate(layout)
        ],
        "callid": callid,
        "duration": named["duration"],
        "from_no": named["from-no"],
        "from_dispname": named["from-dispname"],
        "to_no": named["to-no"],
        "final_dn": named["final-dn"],
        "final_dispname": named["final-dispname"],
    }

    for field_name, key in TIME_CDR_FIELDS:
        raw_value = named.get(field_name, "")
        parsed = parse_cdr_time(raw_value)

        if raw_value not in ("", "0", "-") and parsed is None and field_name not in _unparsed_time_fields:
            _unparsed_time_fields.add(field_name)
            log("ERROR", f"Nie rozpoznano formatu czasu w polu {field_name}: '{raw_value}'. Czas oczekiwania nie bedzie pokazywany dla tego pola.")

        cdr[key] = parsed

    # Aliasy dla reszty logiki, zeby nie robic piruetow w kazdej funkcji.
    cdr["caller_number"] = cdr["from_no"]
    cdr["caller_name"] = cdr["from_dispname"]
    cdr["dialed_number"] = cdr["to_no"]
    cdr["final_number"] = cdr["final_dn"]
    cdr["final_name"] = cdr["final_dispname"]

    return cdr


def log_cdr_debug(cdr):
    if not is_verbose_log_enabled("log_cdr_payload"):
        return

    debug_payload = {
        "raw_line": cdr.get("raw_line"),
        "raw_values_count": cdr.get("raw_values_count"),
        "numbered_fields": cdr.get("numbered_fields"),
        "mapped_for_app": {
            "caller_number/from-no": cdr.get("from_no"),
            "caller_name/from-dispname": cdr.get("from_dispname"),
            "dialed_number/to-no": cdr.get("to_no"),
            "final_number/final-dn": cdr.get("final_dn"),
            "final_name/final-dispname": cdr.get("final_dispname")
        }
    }

    log("CDR DEBUG", "Pelny payload CDR po parsowaniu:")
    log("CDR DEBUG", json.dumps(debug_payload, ensure_ascii=False, indent=2))


# =========================
# LOGIKA CDR
# =========================

def handle_cdr_line(line: str):
    line = line.strip()

    if not line:
        return

    try:
        cdr = parse_cdr_line(line)
        log_cdr_debug(cdr)
    except Exception as e:
        log("BLEDNY CDR", line)
        log("ERROR", e)
        return

    to_no = cdr["to_no"]
    final_dn = cdr.get("final_dn")

    if to_no not in cfg.IT_NUMBERS and final_dn not in cfg.IT_NUMBERS:
        log("SPOZA IT", line)
        return

    if is_missed_call_cdr(cdr):
        handle_missed_call_record(cdr)
        return

    log("CDR TYPE", f"Odebrane. callid={cdr['callid']}, from-no={cdr['from_no']}, duration={cdr['duration']}, to-no={cdr['to_no']}, final-dn={cdr['final_dn']}, final-dispname={cdr['final_dispname']}, from-dispname={cdr['from_dispname']}")

    # Polaczenie odebrane: nieodebrane rekordy tego samego polaczenia (niedobrane nogi kolejki) odrzucamy.
    dropped = get_missed_collector().note_answered(cdr)

    if dropped:
        log("DEDUP", f"Polaczenie odebrane. Pominieto {dropped} nieodebranych rekordow tego samego polaczenia (nogi kolejki).")

    location_id = resolve_ticket_location_id(cdr)

    record_id = save_it_cdr(cdr)

    log("IT", f"Zapisano odebrany CDR do bazy. ID rekordu: {record_id}")
    log("IT", f"CDR: {line}")

    owner_id = resolve_owner_id(cdr)

    payload = build_answered_call_payload(cdr, owner_id, location_id)

    try:
        status_code, ticket_id = create_glpi_ticket(payload)
        mark_as_done(record_id, ticket_id, status_code, location_id)

        log("GLPI SUCCESS", f"Utworzono ticket z odebranego polaczenia. Ticket ID: {ticket_id}. HTTP {status_code}. owner_id={owner_id}. location_id={location_id}")

    except GLPIRequestError as e:
        error_text = str(e)
        log("GLPI ERROR", error_text)
        mark_as_failed(record_id, e.status_code, error_text)

    except Exception as e:
        error_text = f"Nieoczekiwany blad GLPI: {type(e).__name__}: {e}"
        log("GLPI ERROR", error_text)
        mark_as_failed(record_id, None, error_text)


def handle_missed_call_record(cdr):
    """Rekord nieodebrany: wchodzi do grupy i czeka, az nikt z tego samego polaczenia nie odbierze."""

    log("CDR TYPE", f"Nieodebrane. callid={cdr['callid']}, from-no={cdr['from_no']}, duration={cdr['duration']}, to-no={cdr['to_no']}, final-dn={cdr['final_dn']}, final-dispname={cdr['final_dispname']}, from-dispname={cdr['from_dispname']}")

    if not is_missed_call_ticket_time():
        log("POMINIETO GLPI", "Nieodebrane polaczenie poza godzinami 08:00-20:00. Nie tworze ticketa i nie zapisuje do bazy.")
        return

    collector = get_missed_collector()
    outcome = collector.add_missed(cdr)

    if outcome == "immediate":
        create_missed_call_ticket([cdr])
    elif outcome == "suppressed":
        log("DEDUP", "Pominieto rekord nieodebranego polaczenia: to samo polaczenie jest juz rozstrzygniete (odebrane albo ma ticket).")
    else:
        log("DEDUP", f"Nieodebrane zebrane w grupe ({outcome}). Ticket powstanie po {collector.window:g}s, o ile nikt nie odbierze.")


def get_missed_collector():
    """Jeden wspolny zbieracz nieodebranych rekordow (okno czasowe z MISSED_CALL_GROUP_WINDOW_SECONDS)."""

    global _missed_collector

    if _missed_collector is None:
        _missed_collector = MissedCallCollector(cfg.MISSED_CALL_GROUP_WINDOW_SECONDS)

    return _missed_collector


def reset_missed_collector():
    global _missed_collector
    _missed_collector = None


def should_skip_short_missed_call(cdr):
    """
    True, gdy polaczenie dzwonilo krocej niz MISSED_CALL_MIN_RING_SECONDS (zwykle pomylka albo odlozona
    sluchawka). Czas dzwonienia pochodzi ze znacznikow czasu w CDR; bez nich nie filtrujemy (fail-open).
    """

    global _warned_no_ring_time

    minimum = cfg.MISSED_CALL_MIN_RING_SECONDS

    if minimum <= 0:
        return False

    ring_seconds = cdr.get("wait_seconds")

    if ring_seconds is None:
        if not _warned_no_ring_time:
            _warned_no_ring_time = True
            log("ERROR", f"MISSED_CALL_MIN_RING_SECONDS={minimum:g}, ale rekord CDR nie ma time-start/time-end, wiec nie da sie ustalic czasu dzwonienia. Tickety z krotkich nieodebranych powstaja jak dotad. Dopisz te pola w 3CX i w CDR_FIELDS.")

        return False

    return ring_seconds < minimum


def create_missed_call_ticket(legs):
    """Tworzy JEDEN ticket z listy rekordow tego samego nieodebranego polaczenia."""

    cdr = merge_missed_legs(legs)

    if should_skip_short_missed_call(cdr):
        log("POMINIETO GLPI", f"Nieodebrane polaczenie od {cdr['from_dispname'] or cdr['from_no']} dzwonilo {cdr['wait_seconds']:.0f}s (mniej niz {cfg.MISSED_CALL_MIN_RING_SECONDS:g}s). Nie tworze ticketa.")
        return

    location_id = resolve_ticket_location_id(cdr)
    payload = build_missed_call_payload(cdr, location_id)

    try:
        status_code, ticket_id = create_glpi_ticket(payload)
        log("GLPI SUCCESS", f"Utworzono ticket z nieodebranego polaczenia. Ticket ID: {ticket_id}. HTTP {status_code}. location_id={location_id}. Rekordow CDR w polaczeniu: {len(legs)}")

    except GLPIRequestError as e:
        log("GLPI ERROR", e)

    except Exception as e:
        log("GLPI ERROR", f"Nieoczekiwany blad przy nieodebranym polaczeniu: {type(e).__name__}: {e}")


def flush_pending_missed_calls(force=False):
    """Tworzy tickety z grup, ktorych czas oczekiwania minal (force=True: ze wszystkich, np. po zerwaniu polaczenia)."""

    for legs in get_missed_collector().pop_due(force=force):
        try:
            create_missed_call_ticket(legs)
        except Exception as e:
            log("ERROR", f"Nie udalo sie utworzyc ticketu z grupy nieodebranych ({len(legs)} rekordow): {type(e).__name__}: {e}")
            log("ERROR", traceback.format_exc())


def safe_flush_pending_missed_calls(force=False):
    """Jak flush_pending_missed_calls, ale nigdy nie przepuszcza wyjatku do petli odbioru z 3CX."""

    try:
        flush_pending_missed_calls(force=force)
    except Exception as e:
        log("ERROR", f"Nieoczekiwany blad przy wysylaniu zebranych nieodebranych: {type(e).__name__}: {e}")
        log("ERROR", traceback.format_exc())


def safe_handle_cdr_line(line):
    """
    Obsługuje jedną linię CDR i NIGDY nie przepuszcza wyjątku dalej.

    Dlaczego: gdyby jedna "zła" linia (np. chwilowy błąd bazy) wyrzuciła wyjątek poza pętlę
    odbioru, program zerwałby połączenie z 3CX, połączył się od nowa i zgubił resztę
    bufora. Teraz błąd jest tylko zalogowany, a następne rozmowy lecą dalej.
    """

    try:
        handle_cdr_line(line)
    except Exception as e:
        log("ERROR", f"Nieoczekiwany blad przy obsludze CDR: {type(e).__name__}: {e}")
        log("ERROR", f"Linia CDR, ktorej dotyczy blad: {line.strip()}")
        log("ERROR", traceback.format_exc())


def split_complete_lines(buffer, data):
    """
    Dokłada nowe bajty do bufora i zwraca (lista_pełnych_linii, reszta_bufora).

    Pracujemy na BAJTACH i dekodujemy dopiero całą linię. Gdyby dekodować każdą porcję
    osobno, polska litera (2 bajty w UTF-8) rozcięta granicą porcji zamieniłaby się w "�".
    """

    buffer += data
    *complete, rest = buffer.split(b"\n")

    if len(rest) > MAX_CDR_BUFFER_BYTES:
        log("ERROR", f"Bufor CDR przekroczyl {MAX_CDR_BUFFER_BYTES} bajtow bez znaku nowej linii. Czyszcze bufor.")
        rest = b""

    lines = [part.decode("utf-8", errors="replace") for part in complete]

    return lines, rest


# =========================
# POŁĄCZENIE Z 3CX
# =========================

def get_connection_duration(start_time):
    if not start_time:
        return "brak danych"

    seconds = int((datetime.now(cfg.TIMEZONE) - start_time).total_seconds())
    return f"{seconds}s"


def describe_connection_error(error, connection_started_at=None):
    duration = get_connection_duration(connection_started_at)

    if isinstance(error, ConnectionError) and getattr(error, "errno", None) is None:
        return f"Polaczenie zamkniete normalnie przez druga strone albo urzadzenie po drodze. Czas polaczenia: {duration}. Error: {error}"

    if isinstance(error, ConnectionResetError):
        return f"Polaczenie zostalo zerwane resetem TCP. Czas polaczenia: {duration}. Error: {error}"

    if isinstance(error, ConnectionAbortedError):
        return f"Polaczenie zostalo przerwane lokalnie albo przez system. Czas polaczenia: {duration}. Error: {error}"

    if isinstance(error, TimeoutError):
        return f"Timeout polaczenia albo operacji socketu. Czas polaczenia: {duration}. Error: {error}"

    if isinstance(error, BrokenPipeError):
        return f"Broken pipe, druga strona zamknela polaczenie podczas uzywania socketu. Czas polaczenia: {duration}. Error: {error}"

    if isinstance(error, OSError):
        if error.errno == errno.ECONNRESET:
            return f"ECONNRESET, polaczenie zresetowane przez druga strone. Czas polaczenia: {duration}. Error: {error}"

        if error.errno == errno.ETIMEDOUT:
            return f"ETIMEDOUT, timeout TCP. Czas polaczenia: {duration}. Error: {error}"

        if error.errno == errno.EPIPE:
            return f"EPIPE, socket zamkniety po drugiej stronie. Czas polaczenia: {duration}. Error: {error}"

        if error.errno == errno.ENETUNREACH:
            return f"ENETUNREACH, siec nieosiagalna. Czas polaczenia: {duration}. Error: {error}"

        if error.errno == errno.EHOSTUNREACH:
            return f"EHOSTUNREACH, host nieosiagalny. Czas polaczenia: {duration}. Error: {error}"

        if error.errno == errno.ECONNREFUSED:
            return f"ECONNREFUSED, host odrzucil polaczenie. Czas polaczenia: {duration}. Error: {error}"

        return f"OSError errno={error.errno}. Czas polaczenia: {duration}. Error: {error}"

    return f"{type(error).__name__}. Czas polaczenia: {duration}. Error: {error}"


def configure_tcp_keepalive(sock):
    settings = []

    sock.settimeout(None)

    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    settings.append("SO_KEEPALIVE=1")

    if hasattr(socket, "TCP_KEEPIDLE"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, cfg.TCP_KEEPALIVE_IDLE)
        settings.append(f"TCP_KEEPIDLE={cfg.TCP_KEEPALIVE_IDLE}")

    if hasattr(socket, "TCP_KEEPINTVL"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, cfg.TCP_KEEPALIVE_INTERVAL)
        settings.append(f"TCP_KEEPINTVL={cfg.TCP_KEEPALIVE_INTERVAL}")

    if hasattr(socket, "TCP_KEEPCNT"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, cfg.TCP_KEEPALIVE_COUNT)
        settings.append(f"TCP_KEEPCNT={cfg.TCP_KEEPALIVE_COUNT}")

    if hasattr(socket, "TCP_USER_TIMEOUT"):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, cfg.TCP_USER_TIMEOUT_MS)
        settings.append(f"TCP_USER_TIMEOUT={cfg.TCP_USER_TIMEOUT_MS}ms")

    return ", ".join(settings)


def connect_to_3cx():
    while True:
        connection_started_at = None

        try:
            log("INFO", f"Connecting to 3CX CDR passive socket {cfg.HOST}:{cfg.PORT}...")

            with socket.create_connection((cfg.HOST, cfg.PORT), timeout=10) as sock:
                connection_started_at = datetime.now(cfg.TIMEZONE)

                keepalive_info = configure_tcp_keepalive(sock)

                # Krotki timeout odbioru: bez danych petla i tak "budzi sie" co chwile, zeby wyslac
                # ticket z zebranych nieodebranych po uplywie okna czasowego.
                sock.settimeout(LOOP_TICK_SECONDS)

                local_addr = sock.getsockname()
                remote_addr = sock.getpeername()

                log("OK", f"Connected to 3CX. Local: {local_addr}. Remote: {remote_addr}")
                log("TCP", f"Keepalive wlaczony: {keepalive_info}")
                log("INFO", "Waiting for CDR data...")

                buffer = b""

                while True:
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        safe_flush_pending_missed_calls()
                        continue

                    if not data:
                        raise ConnectionError(
                            "3CX zamknal polaczenie albo firewall/proxy zamknal sesje. "
                            "recv() zwrocilo 0 bajtow, czyli druga strona zamknela socket bez danych."
                        )

                    lines, buffer = split_complete_lines(buffer, data)

                    for line in lines:
                        safe_handle_cdr_line(line)

                    safe_flush_pending_missed_calls()

        except Exception as e:
            log("ERROR", describe_connection_error(e, connection_started_at))

            # Po zerwaniu nie ma juz na co czekac: zebrane nieodebrane zamieniamy od razu w tickety.
            safe_flush_pending_missed_calls(force=True)

            log("INFO", f"Reconnecting in {cfg.RECONNECT_DELAY}s...")
            time.sleep(cfg.RECONNECT_DELAY)


# =========================
# START
# =========================

if __name__ == "__main__":
    init_db()

    layout_problems = validate_cdr_layout()

    if layout_problems:
        log("ERROR", "Bledne ustawienie CDR_FIELDS: " + "; ".join(layout_problems) + ". Wszystkie rekordy CDR beda odrzucane!")

    if cfg.MISSED_CALL_MIN_RING_SECONDS > 0 and not {"time-start", "time-end"} <= set(cfg.CDR_FIELDS):
        log("ERROR", f"MISSED_CALL_MIN_RING_SECONDS={cfg.MISSED_CALL_MIN_RING_SECONDS:g}, ale CDR_FIELDS nie zawiera time-start i time-end. Filtr krotkich nieodebranych NIE bedzie dzialal, dopoki ich nie dopiszesz (w 3CX i w .env).")

    # Rozgrzewka cache telefonow, zeby pierwsze polaczenie po starcie nie czekalo na GLPI.
    try:
        refresh_glpi_phones_cache()
    except Exception as e:
        log("GLPI PHONE", f"Start: nie udalo sie pobrac telefonow z GLPI: {type(e).__name__}: {e}. Uzywam cache/config.")

    connect_to_3cx()
