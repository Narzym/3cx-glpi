import contextlib
import curses
import io
import os
import sqlite3
import subprocess
import textwrap
import time

import config as cfg
import db
import glpi_cache


COLOR_GREEN = 1
COLOR_RED = 2
COLOR_YELLOW = 3
COLOR_MAGENTA = 4
COLOR_REVERSE = 5


# Ile ostatnich linii pokazuje "Rozwin logi". Starsze sa w plikach rotacji (.log.1 ...).
LOG_VIEW_MAX_LINES = 3000


class ScreenExit(Exception):
    pass


def safe_addstr(screen, y, x, text, attr=0):
    height, width = screen.getmaxyx()

    if y < 0 or y >= height:
        return

    if x < 0 or x >= width:
        return

    text = str(text)
    max_len = max(0, width - x - 1)

    if max_len <= 0:
        return

    screen.addstr(y, x, text[:max_len], attr)


def draw_box(screen):
    height, width = screen.getmaxyx()

    if height < 5 or width < 30:
        screen.clear()
        safe_addstr(screen, 0, 0, "Terminal za maly. Powieksz okno.")
        screen.refresh()
        return False

    screen.border()
    return True


def clear_terminal_after_exit():
    os.system("clear")


# ---------------------------------------------------------------------------
# Krotka pamiec podreczna (cache) dla rzeczy, ktore panel odswieza co sekunde.
# Bez niej kazde odswiezenie ekranu odpalaloby podproces systemctl i kilka zapytan do bazy.
# ---------------------------------------------------------------------------

_TTL_CACHE = {}


def cached_call(key, ttl_seconds, func):
    """Zwraca wynik func(), ale liczy go najwyzej raz na ttl_seconds."""

    now = time.monotonic()
    hit = _TTL_CACHE.get(key)

    if hit is not None and now - hit[0] < ttl_seconds:
        return hit[1]

    value = func()
    _TTL_CACHE[key] = (now, value)
    return value


def invalidate_cache():
    """Po kazdej akcji (start/stop uslugi, reset bazy...) chcemy swiezych danych od razu."""

    _TTL_CACHE.clear()


# "--no-ask-password" + stdin=DEVNULL: gdy panel uruchomi ktos bez uprawnien roota,
# systemctl od razu zwroci blad zamiast wisiec do 30 s czekajac na haslo (polkit).
SYSTEMCTL_BASE = ["systemctl", "--no-ask-password"]


def is_service_running():
    def check():
        result = subprocess.run(
            SYSTEMCTL_BASE + ["is-active", "--quiet", cfg.SERVICE_NAME],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )
        return result.returncode == 0

    return cached_call("service_running", 2.0, check)


def get_service_status_label():
    if is_service_running():
        return "Running", curses.color_pair(COLOR_GREEN) | curses.A_BOLD

    return "Stopped", curses.color_pair(COLOR_RED) | curses.A_BOLD


def run_systemctl(action):
    result = subprocess.run(
        SYSTEMCTL_BASE + [action, cfg.SERVICE_NAME],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30
    )

    output = ""

    if result.stdout.strip():
        output += result.stdout.strip()

    if result.stderr.strip():
        if output:
            output += "\n"
        output += result.stderr.strip()

    if not output:
        output = f"systemctl {action} {cfg.SERVICE_NAME}: OK"

    return result.returncode, output


def get_systemd_status_text():
    result = subprocess.run(
        SYSTEMCTL_BASE + ["status", cfg.SERVICE_NAME, "--no-pager", "--lines=12"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30
    )

    output = ""

    if result.stdout.strip():
        output += result.stdout.strip()

    if result.stderr.strip():
        if output:
            output += "\n"
        output += result.stderr.strip()

    if not output:
        output = "Brak outputu z systemctl status."

    return output


def draw_header(screen, subtitle=None, footer=True):
    if not draw_box(screen):
        return

    height, width = screen.getmaxyx()

    title = f"3cxToGLPI Admin Panel v{getattr(cfg, 'APP_VERSION', '1.15')}"
    safe_addstr(screen, 1, max(2, (width - len(title)) // 2), title, curses.A_BOLD | curses.color_pair(COLOR_MAGENTA))

    status, attr = get_service_status_label()
    safe_addstr(screen, 3, 3, "Status: ", curses.A_BOLD)
    safe_addstr(screen, 3, 11, status, attr)

    stats = cached_call("db_stats", 2.0, db.get_db_stats)
    stats_text = f"CDR: {stats['cdr_count']} | CDR limit: {stats['cdr_max_records']} | GLPI users cache: {stats['glpi_users_count']} | GLPI locations cache: {stats['glpi_locations_count']} | Service: {cfg.SERVICE_NAME}"
    safe_addstr(screen, 4, 3, stats_text, curses.color_pair(COLOR_YELLOW))

    if subtitle:
        safe_addstr(screen, 6, 3, subtitle, curses.A_BOLD)

    if footer:
        safe_addstr(screen, height - 2, 3, "↑/↓ wybierz | Enter klik | q/Backspace wstecz", curses.A_DIM)


def wrap_lines_for_screen(raw_lines, content_width):
    wrapped_lines = []

    for line in raw_lines:
        wrapped = textwrap.wrap(
            line,
            max(20, content_width),
            replace_whitespace=False,
            drop_whitespace=False
        ) or [""]
        wrapped_lines.extend(wrapped)

    if not wrapped_lines:
        wrapped_lines = [""]

    return wrapped_lines


def log_line_attr(line):
    text = str(line)
    upper = text.upper()

    if "GLPI SUCCESS" in upper or "UTWORZONO TICKET" in upper or "[OK] CONNECTED" in upper:
        return curses.color_pair(COLOR_GREEN) | curses.A_BOLD

    error_markers = [
        "ERROR",
        "BLAD",
        "BŁAD",
        "FAIL",
        "TRACEBACK",
        "EXCEPTION",
        "NIEUDANA",
        "NIEOCZEKIWANY",
        "FORBIDDEN",
    ]

    if any(marker in upper for marker in error_markers):
        return curses.color_pair(COLOR_RED) | curses.A_BOLD

    return curses.A_NORMAL


def is_basic_log_line(line):
    text = str(line)
    upper = text.upper()

    include_markers = [
        "[GLPI SUCCESS]",
        "[SPOZA IT]",
        "[ERROR]",
        "[GLPI ERROR]",
        "[BLEDNY CDR]",
        "[POMINIETO GLPI]",
        "[DEDUP]",
        "RECONNECTING IN",
        "CONNECTING TO 3CX",
        "CONNECTED TO 3CX",
        "WAITING FOR CDR DATA",
    ]

    return any(marker in upper for marker in include_markers)


def read_last_lines(path, max_lines=500, block_size=65536):
    """
    Zwraca ostatnie max_lines linii pliku (kazda konczy sie "\n", jak przy czytaniu pliku).

    Czyta plik OD KONCA w blokach, wiec koszt zalezy od liczby zadanych linii,
    a nie od rozmiaru calego pliku (poprzednio czytalismy caly plik za kazdym razem).
    """

    try:
        with open(path, "rb") as file:
            file.seek(0, os.SEEK_END)
            position = file.tell()
            data = b""

            # Czytamy kolejne bloki od konca, az bedziemy miec wiecej znakow nowej linii niz trzeba
            # (pierwsza, urwana w polowie linia i tak zostanie odrzucona).
            while position > 0 and data.count(b"\n") <= max_lines:
                step = min(block_size, position)
                position -= step
                file.seek(position)
                data = file.read(step) + data

        parts = data.split(b"\n")
        ends_with_newline = parts[-1] == b""

        if ends_with_newline:
            parts = parts[:-1]

        if position > 0:
            parts = parts[1:]  # pierwszy fragment moze byc urwana linia

        lines = [part.decode("utf-8", errors="replace") + "\n" for part in parts[-max_lines:]]

        if lines and not ends_with_newline:
            lines[-1] = lines[-1][:-1]

        return lines

    except FileNotFoundError:
        return []
    except Exception as e:
        return [f"BLAD czytania logow: {type(e).__name__}: {e}\n"]


_LIVE_FEED_CACHE = {"signature": None, "lines": []}


def get_basic_live_feed_lines(max_lines=200):
    """
    Live feed odswieza sie co sekunde. Gdy plik logow sie nie zmienil
    (ten sam czas modyfikacji i rozmiar), oddajemy poprzedni wynik bez czytania dysku.
    """

    try:
        stat = os.stat(cfg.LOG_PATH)
        signature = (stat.st_mtime_ns, stat.st_size, max_lines)
    except OSError:
        signature = None

    if signature is not None and signature == _LIVE_FEED_CACHE["signature"]:
        return _LIVE_FEED_CACHE["lines"]

    lines = read_last_lines(cfg.LOG_PATH, max_lines=max_lines * 5)
    filtered = [line.rstrip("\n") for line in lines if is_basic_log_line(line)]
    result = filtered[-max_lines:]

    _LIVE_FEED_CACHE["signature"] = signature
    _LIVE_FEED_CACHE["lines"] = result

    return result


def prepare_display_lines(raw_lines, content_width, colorize_logs=False, wrap=True):
    display_lines = []

    for raw_line in raw_lines:
        attr = log_line_attr(raw_line) if colorize_logs else curses.A_NORMAL

        if wrap:
            wrapped = textwrap.wrap(
                str(raw_line),
                max(20, content_width),
                replace_whitespace=False,
                drop_whitespace=False
            ) or [""]
        else:
            wrapped = [str(raw_line)]

        for line in wrapped:
            display_lines.append((line, attr))

    if not display_lines:
        display_lines = [("", curses.A_NORMAL)]

    return display_lines


def drain_input_queue(screen):
    """
    Czysci zakolejkowane klawisze.
    Jak przytrzymasz strzalke, terminal potrafi wyslac setki KEY_UP/KEY_DOWN.
    Bez tego panel potem jeszcze minute mieli stare klawisze jak chomik w kolowrotku.
    """

    old_nodelay = False

    try:
        screen.nodelay(True)
        old_nodelay = True

        while screen.getch() != -1:
            pass

    except Exception:
        try:
            curses.flushinp()
        except Exception:
            pass

    finally:
        if old_nodelay:
            screen.nodelay(False)


def show_scrollable_text(screen, title, text, start_bottom=False, scroll_step=5, colorize_logs=False, wrap=True):
    raw_lines = str(text).splitlines()
    scroll = 0
    display_lines = None
    last_width = None
    initialized_bottom = False

    while True:
        screen.clear()
        draw_header(screen, title, footer=False)

        height, width = screen.getmaxyx()
        content_width = max(20, width - 8)
        visible_height = max(1, height - 12)

        if display_lines is None or last_width != content_width:
            display_lines = prepare_display_lines(raw_lines, content_width, colorize_logs=colorize_logs, wrap=wrap)
            last_width = content_width

            if start_bottom and not initialized_bottom:
                scroll = max(0, len(display_lines) - visible_height)
                initialized_bottom = True

        max_scroll = max(0, len(display_lines) - visible_height)
        scroll = min(max(scroll, 0), max_scroll)
        visible = display_lines[scroll:scroll + visible_height]

        y = 8
        for line, attr in visible:
            if y >= height - 4:
                break
            safe_addstr(screen, y, 4, line, attr)
            y += 1

        footer = f"Linie {scroll + 1}-{min(scroll + visible_height, len(display_lines))}/{len(display_lines)} | ↑/↓ scroll | Enter wstecz"
        safe_addstr(screen, height - 2, 3, footer, curses.A_DIM)
        screen.refresh()

        try:
            key = screen.getch()
        except KeyboardInterrupt:
            return

        if key in (10, 13, curses.KEY_ENTER):
            drain_input_queue(screen)
            return

        if key == curses.KEY_UP:
            scroll = max(0, scroll - scroll_step)
            drain_input_queue(screen)

        elif key == curses.KEY_DOWN:
            scroll = min(max_scroll, scroll + scroll_step)
            drain_input_queue(screen)

def show_text(screen, title, text):
    show_scrollable_text(screen, title, text, start_bottom=False)


def confirm(screen, question):
    screen.clear()
    draw_header(screen, "Potwierdzenie")
    safe_addstr(screen, 8, 4, question, curses.A_BOLD | curses.color_pair(COLOR_YELLOW))
    safe_addstr(screen, 10, 4, "T = tak, N = nie")
    screen.refresh()

    while True:
        key = screen.getch()

        if key in (ord("t"), ord("T")):
            return True

        if key in (ord("n"), ord("N"), ord("q"), ord("Q"), 27):
            return False


def prompt_text(screen, title, question, default=""):
    curses.echo()
    curses.curs_set(1)

    try:
        screen.clear()
        draw_header(screen, title)
        safe_addstr(screen, 8, 4, question)
        safe_addstr(screen, 10, 4, f"Aktualnie/domyslnie: {default}", curses.A_DIM)
        safe_addstr(screen, 12, 4, "> ", curses.A_BOLD)
        screen.refresh()

        value = screen.getstr(12, 6, 80).decode("utf-8", errors="replace").strip()

        if not value:
            value = default

        return value

    finally:
        curses.noecho()
        curses.curs_set(0)


def run_action_and_show(screen, title, func):
    invalidate_cache()
    screen.clear()
    draw_header(screen, title)
    safe_addstr(screen, 8, 4, "Wykonuje akcje...", curses.color_pair(COLOR_YELLOW) | curses.A_BOLD)
    screen.refresh()

    captured = io.StringIO()

    try:
        with contextlib.redirect_stdout(captured):
            result = func()

        log_text = captured.getvalue().strip()
        message = "OK"

        if result is not None:
            message += f"\nWynik: {result}"

        if log_text:
            message += "\n\nLogi z akcji:\n" + log_text

        show_text(screen, title, message)

    except Exception as e:
        log_text = captured.getvalue().strip()
        message = f"BLAD: {type(e).__name__}: {e}"

        if log_text:
            message += "\n\nLogi przed bledem:\n" + log_text

        show_text(screen, title, message)

    finally:
        # Po akcji (np. reset bazy, start/stop uslugi) pokaz od razu swieze dane.
        invalidate_cache()


def run_systemctl_and_show(screen, action):
    def do_action():
        code, output = run_systemctl(action)
        return f"Kod wyjscia: {code}\n{output}"

    run_action_and_show(screen, f"systemctl {action}", do_action)


def toggle_service(screen):
    action = "stop" if is_service_running() else "start"
    run_systemctl_and_show(screen, action)


def reset_cdr_db(screen):
    if confirm(screen, "Na pewno wyzerowac baze polaczen it_cdr? To tez przebuduje tabele na nowy schemat CDR."):
        run_action_and_show(screen, "Wyzeruj baze polaczen", db.reset_it_cdr)


def reset_glpi_users_db(screen):
    if confirm(screen, "Na pewno wyzerowac cache userow GLPI? To tez przebuduje tabele."):
        run_action_and_show(screen, "Wyzeruj baze userow GLPI", db.reset_glpi_users)


def reset_glpi_locations_db(screen):
    if confirm(screen, "Na pewno wyzerowac cache lokalizacji GLPI? To tez przebuduje tabele."):
        run_action_and_show(screen, "Wyzeruj baze lokalizacji GLPI", db.reset_glpi_locations)


def set_cdr_limit(screen):
    current = db.get_cdr_max_records_label()
    value = prompt_text(
        screen,
        "Limit bazy polaczen",
        "Podaj limit rekordow CDR: liczba >= 10 albo unlimited",
        current
    )

    def do_action():
        new_value = db.set_cdr_max_records(value)
        return f"Nowy limit: {new_value}"

    run_action_and_show(screen, "Ustaw limit CDR", do_action)


def refresh_glpi_users(screen):
    run_action_and_show(screen, "Update bazy userow GLPI", glpi_cache.refresh_glpi_users_cache)


def refresh_glpi_locations(screen):
    run_action_and_show(screen, "Update bazy lokalizacji GLPI", glpi_cache.refresh_glpi_locations_cache)


def refresh_glpi_phones(screen):
    run_action_and_show(screen, "Update przypisan telefonow GLPI", glpi_cache.refresh_glpi_phones_cache)


def reset_glpi_phones_db(screen):
    if confirm(screen, "Na pewno wyzerowac cache telefonow GLPI? Przypisania pobiora sie ponownie przy najblizszym polaczeniu."):
        run_action_and_show(screen, "Wyzeruj cache telefonow GLPI", db.reset_glpi_phones)


def show_db_stats(screen):
    stats = db.get_db_stats()
    text = (
        f"Baza SQLite: {cfg.DB_PATH}\n"
        f"Rekordy CDR: {stats['cdr_count']}\n"
        f"Limit CDR: {stats['cdr_max_records']}\n"
        f"Userzy GLPI w cache: {stats['glpi_users_count']}\n"
        f"Lokalizacje GLPI w cache: {stats['glpi_locations_count']}\n"
        f"Telefony GLPI w cache: {stats['glpi_phones_count']}\n"
    )
    show_text(screen, "Statystyki bazy", text)


def show_systemd_status(screen):
    show_text(screen, "Status systemd", get_systemd_status_text())


def format_sql_table(headers, rows, max_widths=None):
    headers = [str(header) for header in headers]
    string_rows = [["" if value is None else str(value) for value in row] for row in rows]
    max_widths = max_widths or {}
    widths = []

    for index, header in enumerate(headers):
        values = [row[index] for row in string_rows]
        width = max([len(header)] + [len(value) for value in values])
        width_limit = max_widths.get(header, 50)
        widths.append(min(width, width_limit))

    def cut(value, width):
        value = str(value)
        if len(value) <= width:
            return value
        if width <= 3:
            return value[:width]
        return value[:width - 3] + "..."

    lines = []
    lines.append(" | ".join(cut(header, widths[i]).ljust(widths[i]) for i, header in enumerate(headers)))
    lines.append("-+-".join("-" * width for width in widths))

    for row in string_rows:
        lines.append(" | ".join(cut(value, widths[i]).ljust(widths[i]) for i, value in enumerate(row)))

    return "\n".join(lines)


def query_sqlite(query, max_widths=None, show_query=True):
    try:
        with db.db_session() as conn:
            cursor = conn.execute(query)
            rows = cursor.fetchall()
            headers = [description[0] for description in cursor.description]

        header = f"Liczba rekordow: {len(rows)}\n\n"
        if show_query:
            header = f"Query: {query}\n" + header

        return header + format_sql_table(headers, rows, max_widths=max_widths)

    except sqlite3.Error as e:
        text = f"BLAD SQLite: {type(e).__name__}: {e}\n\nNajpewniej tabela ma stary schemat albo jeszcze nie istnieje. Wyzeruj/odswiez odpowiednia baze z menu."
        if show_query:
            text = f"Query: {query}\n" + text

        return text


def show_cdr_records(screen):
    query = '''
        SELECT
            id,
            substr(created_at, 1, 16) AS created,
            substr(callid, -4) AS callid,
            duration AS dur,
            "from-no" AS from_no,
            "from-dispname" AS from_name,
            "to-no" AS to_no,
            "final-dn" AS final_dn,
            "final-dispname" AS final_name,
            zrobiony AS ok,
            glpi_ticket_id AS ticket,
            glpi_location_id AS loc,
            glpi_error AS error
        FROM it_cdr
        ORDER BY id DESC
    '''

    max_widths = {
        "id": 4,
        "created": 16,
        "callid": 4,
        "dur": 8,
        "from_no": 12,
        "from_name": 22,
        "to_no": 8,
        "final_dn": 8,
        "final_name": 24,
        "ok": 2,
        "ticket": 8,
        "loc": 5,
        "error": 28,
    }

    text = query_sqlite(query, max_widths=max_widths, show_query=False)
    text = "Widok skrocony: callid = ostatnie 4 znaki, dlugie pola sa uciete.\n\n" + text
    show_scrollable_text(screen, "Rekordy bazy polaczen", text, start_bottom=False, wrap=False)


def show_glpi_user_records(screen):
    query = "SELECT glpi_user_id, email, full_name, first_name, last_name FROM glpi_users ORDER BY glpi_user_id"
    show_text(screen, "Rekordy bazy userow GLPI", query_sqlite(query))


def show_glpi_location_records(screen):
    query = "SELECT glpi_location_id, room_number, name, full_path FROM glpi_locations ORDER BY room_number, glpi_location_id"
    show_text(screen, "Rekordy bazy lokalizacji GLPI", query_sqlite(query))


def show_glpi_phone_records(screen):
    query = '''
        SELECT
            p.dn,
            p.phone_name,
            p.glpi_user_id AS user_id,
            COALESCE(u.full_name, '') AS user_name,
            p.updated_at
        FROM glpi_phones p
        LEFT JOIN glpi_users u ON u.glpi_user_id = p.glpi_user_id
        ORDER BY p.dn
    '''
    show_text(screen, "Przypisania telefonow GLPI (cache)", query_sqlite(query))


def show_logs(screen):
    path = cfg.LOG_PATH

    if not os.path.exists(path):
        text = f"Plik logow nie istnieje: {path}"
    else:
        max_lines = LOG_VIEW_MAX_LINES
        lines = read_last_lines(path, max_lines=max_lines)
        size_kb = os.path.getsize(path) // 1024

        text = (
            f"Plik logow: {path} ({size_kb} KB)\n"
            f"Pokazuje ostatnie {len(lines)} linii (limit {max_lines}). "
            f"Starsze wpisy sa w plikach {os.path.basename(path)}.1, .2 ...\n\n"
            + "".join(lines)
        )

    show_scrollable_text(screen, "Rozwin logi", text, start_bottom=True, colorize_logs=True, wrap=True)


def draw_live_feed(screen, top_y):
    height, width = screen.getmaxyx()
    left = 4
    right = max(left + 20, width - 5)
    bottom = height - 4

    if bottom <= top_y + 3:
        return

    title = " Live feed "

    # Ramka bez fajerwerkow, zeby terminale przez SSH nie dostawaly czkawki.
    safe_addstr(screen, top_y, left, "+" + "-" * max(1, right - left - 1) + "+", curses.A_DIM)
    safe_addstr(screen, top_y, left + 2, title, curses.A_BOLD | curses.color_pair(COLOR_MAGENTA))

    for y in range(top_y + 1, bottom):
        safe_addstr(screen, y, left, "|", curses.A_DIM)
        safe_addstr(screen, y, right, "|", curses.A_DIM)

    safe_addstr(screen, bottom, left, "+" + "-" * max(1, right - left - 1) + "+", curses.A_DIM)

    inner_height = max(1, bottom - top_y - 1)
    inner_width = max(20, right - left - 3)

    # Czytamy wiekszy ogon pliku, bo verbose logi potrafia zakopac podstawowe eventy.
    # Sam live feed dalej pokazuje tylko tyle najnowszych linii, ile miesci okienko.
    read_window = max(2000, inner_height * 200)
    lines = get_basic_live_feed_lines(max_lines=read_window)

    if not lines:
        lines = ["Brak podstawowych logow do pokazania."]

    visible = lines[-inner_height:]

    # Live feed ma zachowywac sie jak tail -f: najnowszy log laduje na dole,
    # starsze stoja wyzej. Bez scrolla, bez nadpisywania w tym samym miejscu.
    y = bottom - len(visible)

    for line in visible:
        attr = log_line_attr(line)
        safe_addstr(screen, y, left + 2, str(line)[:inner_width], attr)
        y += 1

def add_label_parts(screen, y, x, parts, selected=False):
    current_x = x

    for text, attr in parts:
        text = str(text)

        if selected:
            # Selected text ma byc zawsze czarny na light magenta,
            # nawet gdy normalnie fragment byl zielony/czerwony.
            attr = curses.color_pair(COLOR_REVERSE)

        safe_addstr(screen, y, current_x, text, attr)
        current_x += len(text)


def draw_menu(screen, title, items, selected_index, live_feed=False):
    screen.clear()
    draw_header(screen, title)

    height, width = screen.getmaxyx()
    start_y = 8
    item_rows = []
    feed_top = None

    if live_feed:
        feed_top = max(14, min(height - 14, start_y + len(items) * 2 + 1))
        max_menu_bottom = feed_top - 2
    else:
        max_menu_bottom = height - 3

    for index, item in enumerate(items):
        y = start_y + index * 2

        if y >= max_menu_bottom:
            break

        prefix = "➜ " if index == selected_index else "  "
        selected_attr = curses.color_pair(COLOR_REVERSE)

        if "label_parts" in item:
            safe_addstr(screen, y, 4, prefix, selected_attr if index == selected_index else curses.A_NORMAL)
            parts = item["label_parts"]() if callable(item["label_parts"]) else item["label_parts"]
            add_label_parts(screen, y, 4 + len(prefix), parts, selected=(index == selected_index))
        else:
            label = item["label"]() if callable(item["label"]) else item["label"]
            attr = selected_attr if index == selected_index else curses.A_NORMAL
            safe_addstr(screen, y, 4, (prefix + label).ljust(max(10, width - 9)), attr)

        item_rows.append((y, index))

    if live_feed and feed_top is not None:
        draw_live_feed(screen, feed_top)

    return item_rows


def menu_loop(screen, title, build_items, live_feed=False):
    selected = 0

    if live_feed:
        screen.timeout(1000)
    else:
        screen.timeout(-1)

    try:
        while True:
            screen.timeout(1000 if live_feed else -1)
            items = build_items()

            if selected >= len(items):
                selected = max(0, len(items) - 1)

            item_rows = draw_menu(screen, title, items, selected, live_feed=live_feed)
            screen.refresh()

            key = screen.getch()

            if key == -1:
                continue

            if key in (ord("q"), ord("Q"), 27, curses.KEY_BACKSPACE, 127, 8):
                return

            if key == curses.KEY_UP:
                selected = (selected - 1) % len(items)
                continue

            if key == curses.KEY_DOWN:
                selected = (selected + 1) % len(items)
                continue

            if key == curses.KEY_MOUSE:
                try:
                    _, mouse_x, mouse_y, _, _ = curses.getmouse()
                except Exception:
                    continue

                for row_y, index in item_rows:
                    if mouse_y == row_y and mouse_x >= 4:
                        selected = index
                        key = 10
                        break

            if key in (10, 13, curses.KEY_ENTER):
                handler = items[selected]["handler"]
                result = handler(screen)

                if result == "EXIT_APP":
                    raise ScreenExit()

                if result == "BACK":
                    return

    finally:
        screen.timeout(-1)


LOG_OPTIONS_MENU = [
    ("log_cdr_payload", "payload z CDR"),
    ("log_glpi_user_sample_payload", "payload z userow GLPI"),
    ("log_glpi_location_sample_payload", "payload z lokalizacji GLPI"),
]


def log_option_label_parts(key, label):
    enabled = db.is_verbose_log_enabled(key)

    if enabled:
        status = "[wlaczone]"
        attr = curses.color_pair(COLOR_GREEN) | curses.A_BOLD
    else:
        status = "[wylaczone]"
        attr = curses.color_pair(COLOR_RED) | curses.A_BOLD

    return [
        (status, attr),
        (f" - {label}", curses.A_NORMAL),
    ]


def make_toggle_log_option_handler(key):
    def handler(screen):
        db.toggle_log_option(key)
        return None

    return handler


def log_options_menu_items():
    items = []

    for key, label in LOG_OPTIONS_MENU:
        items.append({
            "label_parts": lambda key=key, label=label: log_option_label_parts(key, label),
            "handler": make_toggle_log_option_handler(key)
        })

    items.append({
        "label": "Wstecz",
        "handler": lambda screen: "BACK"
    })

    return items


def main_menu_items():
    return [
        {
            "label": lambda: "Zatrzymaj usluge" if is_service_running() else "Uruchom usluge",
            "handler": toggle_service
        },
        {
            "label": "Systemd service",
            "handler": lambda screen: menu_loop(screen, "Systemd service", systemd_menu_items)
        },
        {
            "label": "Opcje bazy polaczen",
            "handler": lambda screen: menu_loop(screen, "Opcje bazy polaczen", cdr_db_menu_items)
        },
        {
            "label": "Opcje bazy userow GLPI",
            "handler": lambda screen: menu_loop(screen, "Opcje bazy userow GLPI", glpi_users_menu_items)
        },
        {
            "label": "Opcje bazy lokalizacji GLPI",
            "handler": lambda screen: menu_loop(screen, "Opcje bazy lokalizacji GLPI", glpi_locations_menu_items)
        },
        {
            "label": "Telefony GLPI (przypisania do technikow)",
            "handler": lambda screen: menu_loop(screen, "Telefony GLPI", glpi_phones_menu_items)
        },
        {
            "label": "Opcje logow",
            "handler": lambda screen: menu_loop(screen, "Opcje logow", log_options_menu_items)
        },
        {
            "label": "Rozwin logi",
            "handler": show_logs
        },
        {
            "label": "Wyjscie",
            "handler": lambda screen: "EXIT_APP"
        }
    ]


def systemd_menu_items():
    return [
        {
            "label": "Restart service",
            "handler": lambda screen: run_systemctl_and_show(screen, "restart")
        },
        {
            "label": lambda: "Stop service" if is_service_running() else "Start service",
            "handler": toggle_service
        },
        {
            "label": "Status service",
            "handler": show_systemd_status
        },
        {
            "label": "Wstecz",
            "handler": lambda screen: "BACK"
        }
    ]


def cdr_db_menu_items():
    return [
        {
            "label": "Pokaz rekordy",
            "handler": show_cdr_records
        },
        {
            "label": "Wyzeruj baze polaczen",
            "handler": reset_cdr_db
        },
        {
            "label": lambda: f"Ile rekordow max: {db.get_cdr_max_records_label()}",
            "handler": set_cdr_limit
        },
        {
            "label": "Wstecz",
            "handler": lambda screen: "BACK"
        }
    ]


def glpi_users_menu_items():
    return [
        {
            "label": "Pokaz rekordy",
            "handler": show_glpi_user_records
        },
        {
            "label": "Updatuj baze userow z GLPI",
            "handler": refresh_glpi_users
        },
        {
            "label": "Wyzeruj baze userow GLPI",
            "handler": reset_glpi_users_db
        },
        {
            "label": "Wstecz",
            "handler": lambda screen: "BACK"
        }
    ]


def glpi_locations_menu_items():
    return [
        {
            "label": "Pokaz rekordy",
            "handler": show_glpi_location_records
        },
        {
            "label": "Updatuj baze lokalizacji z GLPI",
            "handler": refresh_glpi_locations
        },
        {
            "label": "Wyzeruj baze lokalizacji GLPI",
            "handler": reset_glpi_locations_db
        },
        {
            "label": "Wstecz",
            "handler": lambda screen: "BACK"
        }
    ]


def glpi_phones_menu_items():
    return [
        {
            "label": "Pokaz przypisania (cache)",
            "handler": show_glpi_phone_records
        },
        {
            "label": "Odswiez teraz z GLPI",
            "handler": refresh_glpi_phones
        },
        {
            "label": "Wyzeruj cache telefonow",
            "handler": reset_glpi_phones_db
        },
        {
            "label": "Wstecz",
            "handler": lambda screen: "BACK"
        }
    ]


def curses_main(screen):
    curses.curs_set(0)
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    screen.keypad(True)

    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(COLOR_GREEN, curses.COLOR_GREEN, -1)
    curses.init_pair(COLOR_RED, curses.COLOR_RED, -1)
    curses.init_pair(COLOR_YELLOW, curses.COLOR_YELLOW, -1)
    # xterm 256-color cube: r2 g0 b5 = 16 + 36*2 + 6*0 + 5 = 93.
    # Jezeli terminal nie zglasza 256 kolorow, curses spada do zwyklej magenty.
    primary_magenta = 93 if curses.COLORS > 93 else curses.COLOR_MAGENTA
    curses.init_pair(COLOR_MAGENTA, primary_magenta, -1)
    curses.init_pair(COLOR_REVERSE, curses.COLOR_WHITE, primary_magenta)

    db.init_db()

    try:
        menu_loop(screen, "Menu glowne", main_menu_items, live_feed=True)
    except ScreenExit:
        return


def main():
    try:
        curses.wrapper(curses_main)
    except KeyboardInterrupt:
        pass
    finally:
        clear_terminal_after_exit()


if __name__ == "__main__":
    main()
