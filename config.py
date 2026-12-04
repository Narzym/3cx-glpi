import os
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

# =========================
# KONFIGURACJA APLIKACJI
# =========================

APP_NAME = "3cxToGLPI"
APP_VERSION = "2.1"
SERVICE_NAME = os.getenv("SERVICE_NAME", "cdr_to_glpi.service")
DB_PATH = os.getenv("DB_PATH", "cdrdatabase.db")
LOG_PATH = os.getenv("LOG_PATH", "logs/cdr_to_glpi.log")

# Rotacja pliku logow: po przekroczeniu LOG_MAX_BYTES plik jest przesuwany na .log.1,
# starsze kopie na .2, .3 ... Zostaje maksymalnie LOG_BACKUP_COUNT kopii (0 = bez kopii).
# Maksymalne zuzycie dysku to w przyblizeniu LOG_MAX_BYTES * (LOG_BACKUP_COUNT + 1).
# LOG_MAX_BYTES=0 wylacza rotacje.
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "5"))

# Baza SQLite: tryb WAL pozwala panelowi czytac baze w trakcie zapisu przez usluge.
# Awaryjnie mozna wrocic do klasycznego trybu przez DB_JOURNAL_MODE=DELETE w .env.
DB_JOURNAL_MODE = os.getenv("DB_JOURNAL_MODE", "WAL")
# Ile sekund czekac, gdy baza jest chwilowo zajeta, zamiast od razu bledu "database is locked".
DB_BUSY_TIMEOUT_SECONDS = float(os.getenv("DB_BUSY_TIMEOUT_SECONDS", "10"))

# Wartosc moze byc liczba >= 10 albo "unlimited".
CDR_MAX_RECORDS_DEFAULT = os.getenv("CDR_MAX_RECORDS_DEFAULT", "500")

# Domyslne ustawienia verbose logow. Panel zapisuje prawdziwy stan w SQLite/settings.
# Domyslnie payloady sa wylaczone, zeby log nie rosl jak mutant po kawie.
LOG_CDR_PAYLOAD_DEFAULT = os.getenv("LOG_CDR_PAYLOAD_DEFAULT", "0") == "1"
LOG_GLPI_USER_SAMPLE_PAYLOAD_DEFAULT = os.getenv("LOG_GLPI_USER_SAMPLE_PAYLOAD_DEFAULT", "0") == "1"
LOG_GLPI_LOCATION_SAMPLE_PAYLOAD_DEFAULT = os.getenv("LOG_GLPI_LOCATION_SAMPLE_PAYLOAD_DEFAULT", "0") == "1"
# Stara zmienna zostaje jako alias awaryjny, ale nie wlacza juz nic sama z siebie.
CDR_DEBUG_FULL_PAYLOAD = LOG_CDR_PAYLOAD_DEFAULT

# =========================
# KONFIGURACJA 3CX
# =========================

HOST = os.getenv("THREECX_HOST", "212.180.155.28")
PORT = int(os.getenv("THREECX_PORT", "5001"))
RECONNECT_DELAY = int(os.getenv("RECONNECT_DELAY", "5"))

IT_NUMBER_PREFIX = os.getenv("IT_NUMBER_PREFIX", "225435")

IT_NUMBERS_BASE = {"517", "519", "520", "521", "524", "526", "528", "529", "699", "717"}


def expand_with_prefix(numbers, prefix=IT_NUMBER_PREFIX):
    expanded = set()

    for number in numbers:
        number = str(number).strip()

        if not number:
            continue

        expanded.add(number)

        if prefix and not number.startswith(prefix):
            expanded.add(prefix + number)

    return expanded


# Np. 517 oraz 225435517.
IT_NUMBERS = expand_with_prefix(IT_NUMBERS_BASE)

# =========================
# KONFIGURACJA TCP KEEPALIVE
# =========================

TCP_KEEPALIVE_IDLE = int(os.getenv("TCP_KEEPALIVE_IDLE", "60"))
TCP_KEEPALIVE_COUNT = int(os.getenv("TCP_KEEPALIVE_COUNT", "3"))
TCP_USER_TIMEOUT_MS = int(os.getenv("TCP_USER_TIMEOUT_MS", "30000"))
TCP_KEEPALIVE_INTERVAL = int(os.getenv("TCP_KEEPALIVE_INTERVAL", "10"))

# =========================
# KONFIGURACJA CZASU
# =========================

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/Warsaw"))
MISSED_CALL_START_HOUR = int(os.getenv("MISSED_CALL_START_HOUR", "8"))
MISSED_CALL_END_HOUR = int(os.getenv("MISSED_CALL_END_HOUR", "20"))

# =========================
# KONFIGURACJA GLPI REST API V1
# =========================

GLPI_API_URL = os.getenv("GLPI_API_URL")
GLPI_APP_TOKEN = os.getenv("GLPI_APP_TOKEN")
GLPI_USER_TOKEN = os.getenv("GLPI_USER_TOKEN")
GLPI_HTTP_TIMEOUT = int(os.getenv("GLPI_HTTP_TIMEOUT", "15"))
# Limit na samo nawiazanie polaczenia z GLPI (krotszy, bo zdrowy serwer odpowiada od razu).
GLPI_HTTP_CONNECT_TIMEOUT = int(os.getenv("GLPI_HTTP_CONNECT_TIMEOUT", "5"))
# Ile razy ponowic zapytanie po chwilowym bledzie (502/503/504, zerwane polaczenie).
# Dotyczy GET. Tworzenie ticketu (POST) jest ponawiane tylko gdy nie udalo sie nawiazac polaczenia.
GLPI_HTTP_RETRIES = int(os.getenv("GLPI_HTTP_RETRIES", "2"))
GLPI_HTTP_BACKOFF = float(os.getenv("GLPI_HTTP_BACKOFF", "0.5"))
GLPI_USER_PAGE_SIZE = int(os.getenv("GLPI_USER_PAGE_SIZE", "200"))
GLPI_LOCATION_PAGE_SIZE = int(os.getenv("GLPI_LOCATION_PAGE_SIZE", "200"))
GLPI_PHONE_PAGE_SIZE = int(os.getenv("GLPI_PHONE_PAGE_SIZE", "200"))

# Jak dlugo (s) trzymamy przypisania telefonow z GLPI (Zasoby -> Telefony) w cache SQLite.
# Zmiana uzytkownika przy telefonie w GLPI zadziala najpozniej po tylu sekundach.
# 0 = pytaj GLPI przy kazdym polaczeniu.
GLPI_PHONES_CACHE_TTL = int(os.getenv("GLPI_PHONES_CACHE_TTL", "30"))


GLPI_SET_ROOM_AS_LOCATION = os.getenv("GLPI_SET_ROOM_AS_LOCATION", "1") == "1"

# Przy polaczeniu z sali najpierw szukamy lokalizacji w cache.
# Domyslnie NIE odpalamy fetch z GLPI przy kazdym cache miss, zeby brak uprawnien 403
# nie spamowal logow i nie spowalnial ticketow. Lokalizacje odswiezaj z panelu.
GLPI_AUTO_FETCH_LOCATIONS_ON_MISS = os.getenv("GLPI_AUTO_FETCH_LOCATIONS_ON_MISS", "0") == "1"

# =========================
# MAPOWANIE GLPI
# =========================

GLPI_HELPDESK_GROUP_ID = int(os.getenv("GLPI_HELPDESK_GROUP_ID", "27"))
GLPI_CATEGORY_ID = int(os.getenv("GLPI_CATEGORY_ID", "16"))
GLPI_STATUS_NEW = int(os.getenv("GLPI_STATUS_NEW", "1"))
GLPI_STATUS_CLOSED = int(os.getenv("GLPI_STATUS_CLOSED", "6"))

# Nieodebrane rozpoznajemy po final-dn + duration=0.
# Awaryjnie kod moze sprawdzic to-no, jesli final-dn bedzie puste.
MISSED_CALL_FINAL_DNS = expand_with_prefix(IT_NUMBERS_BASE)
MISSED_CALL_TO_NUMBERS = MISSED_CALL_FINAL_DNS

# =========================
# Jeśli FINAL-DN: None -> ticket bez realizatora (lub numer kolejkowy)

#Ustawienie Tygodniowe
OWNER_BY_FINAL_DN_BASE = {
    "517": None,    # Kolejka IT
    "519": None,    # SAMSUNG
    "520": None,    # NOKIA
    "521": None,    # SONY ERICSSON
    "524": None,    # Mati
    "526": None,    # XIAOMI
    "528": None,    # IPHONE
    "529": None,    # HUAWEI
    "699": None,    # Kolejka z sal wykładowych
}

PHONE_NAME_BY_FINAL_DN_BASE = {
    "519": "SAMSUNG",
    "520": "NOKIA",
    "521": "SONY ERICSSON",
    "524": "BLACKBERRY",
    "526": "XIAOMI",
    "528": "IPHONE 18 PRO MAX 10TB",
    "529": "HUAWEI",
    
    "517": "Kolejka IT",
    "699": "Kolejka z sal wykładowych"
}

''' GLPI USER ID '''
# Michal ID: 928
# Grzegorz ID: 940
# Mateusz ID: 32
# Alexander ID: 1043
# Borys ID: 1040
# Janek ID: 17
# Dominik ID: 959
# Julian ID: 1037


# Jeśli FINAL-DN: None -> ticket bez realizatora (lub numer kolejkowy)

# Stare przypisanie do techników, używane jako fallback, gdy telefon nie jest w GLPI (np. SAMSUNG/NOKIA) albo cache pusty i GLPI niedostępne.
OWNER_BY_FINAL_DN_BASE = {
    "519": None,    # SAMSUNG
    "520": None,    # NOKIA
    "521": 1043,    # Alexander SONY ERICSSON
    "524": None,    # BLACKBERRY
    "526": 32,      # Mateusz XIAOMI
    "528": 1040,    # Borys IPHONE
    "529": None,    # HUAWEI
# ========= Kolejki zostawić w spokoju ========= #
    "517": None,    # Kolejka IT
    "699": None,    # Kolejka z sal wykładowych
}



# Automatyczne rozszerzenie o pełne numery z prefiksem (np. 225435521)
PHONE_NAME_BY_FINAL_DN = {}
for number, phone_name in PHONE_NAME_BY_FINAL_DN_BASE.items():
    PHONE_NAME_BY_FINAL_DN[number] = phone_name
    if IT_NUMBER_PREFIX and not number.startswith(IT_NUMBER_PREFIX):
        PHONE_NAME_BY_FINAL_DN[IT_NUMBER_PREFIX + number] = phone_name


OWNER_BY_FINAL_DN = {}
for number, user_id in OWNER_BY_FINAL_DN_BASE.items():
    OWNER_BY_FINAL_DN[number] = user_id
    if IT_NUMBER_PREFIX and not number.startswith(IT_NUMBER_PREFIX):
        OWNER_BY_FINAL_DN[IT_NUMBER_PREFIX + number] = user_id

# Fallback dla sytuacji, gdy final-dn bedzie puste albo 3CX dziwnie poda numer tylko w to-no.
OWNER_BY_TO_NO_BASE = OWNER_BY_FINAL_DN_BASE
OWNER_BY_TO_NO = dict(OWNER_BY_FINAL_DN)

# =========================
# FORMAT REKORDU CDR
# =========================
# Kolejnosc pol w rekordzie CDR wysylanym przez 3CX
# (3CX: Settings -> CDR -> Manage CDR output fields). MUSI byc zgodna z ustawieniami w 3CX.
# Wymagane: callid, duration, from-no, from-dispname, to-no, final-dn, final-dispname
# Opcjonalne (dzieki nim ticket pokaze czas oczekiwania): time-start, time-answered, time-end
# Pola dopisane w 3CX na koncu rekordu, a nieobecne tutaj, sa ignorowane.
# Opcjonalnego pola, ktorego 3CX jeszcze nie wysyla, brak nie psuje parsowania.
CDR_FIELDS = [
    name.strip().lower()
    for name in os.getenv("CDR_FIELDS", "callid,duration,from-no,from-dispname,to-no,final-dn,final-dispname").split(",")
    if name.strip()
]

# =========================
# NIEODEBRANE POLACZENIA NA KOLEJKE
# =========================
# Nieodebrane polaczenie na kolejke (np. 699, dzwonienie do wszystkich) 3CX zapisuje jako KILKA rekordow
# (po jednym na kazdy dzwoniacy telefon). Zbieramy je przez tyle sekund i tworzymy z nich JEDEN ticket,
# a gdy ktos odebral, zaden. Rozmowe odebrana poznajemy takze po rekordach, ktore przyjda zaraz po niej.
# 0 = bez grupowania (kazdy rekord to osobny ticket, tak jak dawniej).
MISSED_CALL_GROUP_WINDOW_SECONDS = float(os.getenv("MISSED_CALL_GROUP_WINDOW_SECONDS", "10"))

# Wartosci final-dn oznaczajace zakonczenie polaczenia akcja kolejki (nikt nie odebral), a nie rozmowe
# z czlowiekiem. 3CX potrafi policzyc im kilka sekund "rozmowy", wiec samo duration > 0 nie wystarcza.
MISSED_CALL_END_ACTIONS = {
    name.strip().lower()
    for name in os.getenv("MISSED_CALL_END_ACTIONS", "EndCall").split(",")
    if name.strip()
}

# Numery kolejek (z ich numeru wyswietlamy cel nieodebranego polaczenia, gdy dzwonily telefony wielu techników).
QUEUE_NUMBERS_BASE = {"517", "699"}
QUEUE_NUMBERS = expand_with_prefix(QUEUE_NUMBERS_BASE)

# Nieodebrane, ktore dzwonily krocej niz tyle sekund, NIE tworza ticketa (zwykle pomylka albo odlozona sluchawka).
# Czas dzwonienia liczymy ze znacznikow czasu w CDR (time-start, time-end), wiec wymaga to dopisania tych pol
# w 3CX i w CDR_FIELDS. Gdy rekord ich nie ma, filtr nie dziala (ticket powstaje jak dawniej).
# 0 = filtr wylaczony.
MISSED_CALL_MIN_RING_SECONDS = float(os.getenv("MISSED_CALL_MIN_RING_SECONDS", "15"))
