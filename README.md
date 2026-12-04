# 3cxToGLPI v2.0

Usługa odbiera rekordy rozmów (CDR) z centrali 3CX i tworzy na ich podstawie tickety w GLPI.
Ticket dostaje realizatora wg tego, kto w GLPI (Zasoby → Telefony → pole „Użytkownik”) ma w tej chwili dany aparat IT.
Do obsługi służy panel TUI (`admin_panel.py`).

## Struktura projektu

| Plik | Za co odpowiada |
|---|---|
| `cdr_to_glpi.py` | **Usługa** (uruchamia ją systemd): odbiór CDR z 3CX, pętla główna |
| `tickets.py` | Logika ticketów: komu przypisać, jaka lokalizacja, co wpisać w treści |
| `call_groups.py` | Łączenie rekordów CDR jednego połączenia (nogi kolejki) w jeden ticket |
| `glpi_cache.py` | Lokalny cache użytkowników, lokalizacji i telefonów z GLPI + dopasowania |
| `glpi_client.py` | Cała komunikacja HTTP z GLPI (sesja API, paginacja, retry, tworzenie ticketu) |
| `db.py` | Baza SQLite: połączenie (WAL), tabele, ustawienia, rekordy CDR, statystyki |
| `logger.py` | Logi do konsoli i pliku z automatyczną rotacją |
| `utils.py` | Małe funkcje pomocnicze bez efektów ubocznych |
| `config.py` | Wszystkie ustawienia (wartości z `.env`, mapowania kolejek) |
| `admin_panel.py` | Panel administratora (curses) |
| `tests/` | Testy automatyczne z atrapą GLPI |

Zasada zależności (w jedną stronę, bez kółek):
`config` ← `utils`, `logger` ← `db` ← `glpi_cache` ← `tickets` ← `cdr_to_glpi`; `glpi_client` jest używany przez `glpi_cache` i `cdr_to_glpi`.

## Nieodebrane połączenia na kolejkę, czas oczekiwania i filtr krótkich

**Jeden ticket zamiast 4–5.** Kolejka 699 dzwoni do wszystkich techników naraz, a 3CX zapisuje dla jednego połączenia
kilka rekordów CDR (po jednym na każdy dzwoniący telefon). Aplikacja zbiera nieodebrane rekordy przez
`MISSED_CALL_GROUP_WINDOW_SECONDS` (domyślnie 10 s) i tworzy z nich **jeden** ticket. Jeśli w tym czasie któryś rekord
tego samego połączenia okaże się odebrany, nieodebranych ticketów nie powstaje wcale. Rekordy należą do jednego
połączenia, gdy mają wspólny `callid` albo wspólny numer dzwoniącego (`from-no`). Ticket z nieodebranego pojawia się więc
z opóźnieniem do ok. 10 s. `MISSED_CALL_GROUP_WINDOW_SECONDS=0` przywraca dawne zachowanie (osobny ticket na każdy rekord).

**`EndCall`.** Rekord, w którym `final-dn` to akcja końca kolejki (domyślnie `EndCall`, lista w `MISSED_CALL_END_ACTIONS`),
traktujemy jako nieodebrany, mimo że 3CX policzył mu kilka sekund „rozmowy”.

**Czas oczekiwania.** Jeśli CDR zawiera znaczniki czasu, ticket ma linię `Wait time: HH:MM:SS`:
dla odebranych to czas od początku połączenia do odebrania, dla nieodebranych do rozłączenia.
Obok jest `Duration` z pola `duration` (dla nieodebranych zwykle `00:00:00`).

**Filtr krótkich.** Nieodebrane, które dzwoniły krócej niż `MISSED_CALL_MIN_RING_SECONDS` (domyślnie 15 s), nie tworzą
ticketu (w logu `[POMINIETO GLPI] ... dzwonilo 9s (mniej niz 15s)`). `0` wyłącza filtr. Czas dzwonienia pochodzi ze
znaczników czasu, więc **bez poniższej zmiany w 3CX filtr nie działa**: ticket powstaje jak dotąd, a w logu jest ostrzeżenie.

### Włączenie czasu oczekiwania (zmiana w 3CX + `.env`)

1. W konsoli 3CX: ustawienia CDR → **Manage CDR output fields**. Dopisz pola **na końcu rekordu**, w tej kolejności,
   po `final-dispname`: `time-start`, `time-answered`, `time-end`.
2. W `.env` na serwerze ustaw (cały układ, nowe pola na końcu):
   ```
   CDR_FIELDS=callid,duration,from-no,from-dispname,to-no,final-dn,final-dispname,time-start,time-answered,time-end
   ```
3. `systemctl restart cdr_to_glpi.service`.

Kolejność kroków 1 i 2 nie ma znaczenia: nadmiarowe kolumny są ignorowane, a brakujące pola opcjonalne nie psują parsowania.
Układ pól w `.env` musi odpowiadać temu, co wysyła 3CX. Po zmianie sprawdź w logu `[CDR TYPE]` oraz czy w nowych ticketach jest
`Wait time`. Gdy pojawi się `Nie rozpoznano formatu czasu...`, format znaczników w Waszym 3CX jest inny (obsługiwany m.in. `2026/12/02 16:53:59`).

Uwagi: grupy czekające w chwili restartu usługi giną (okno trwa tylko kilka sekund); przy zerwaniu połączenia z 3CX
zebrane grupy są wysyłane od razu. Wpisy `[DEDUP]` w logu i w live feedzie pokazują, co zostało połączone lub pominięte.

## Testy

```bash
python3 -m unittest discover -s tests -b -v
```

Testy używają katalogu tymczasowego i atrapy GLPI na `localhost`. Nie dotykają produkcyjnej bazy ani prawdziwego GLPI,
więc można je bezpiecznie uruchomić także na serwerze. **Uruchamiaj je przed każdym wdrożeniem.**

## Aktualizacja na serwerze

```bash
cd /opt/3cx-glpi
git pull origin main
python3 -m unittest discover -s tests -b          # powinno zakończyć się "OK"
/usr/bin/python3 -m py_compile config.py utils.py logger.py db.py glpi_client.py glpi_cache.py tickets.py cdr_to_glpi.py admin_panel.py
sudo systemctl restart cdr_to_glpi.service
tail -n 30 logs/cdr_to_glpi.log
```

W logu powinno pojawić się `[GLPI PHONE] Zaktualizowano cache telefonow GLPI. Zapisano: N`.

Uwagi:
- Od v2.0 baza działa w trybie **WAL**: obok `cdrdatabase.db` pojawią się pliki `cdrdatabase.db-wal` i `-shm`. To normalne.
  Przy kopii zapasowej kopiuj wszystkie trzy albo użyj `sqlite3 cdrdatabase.db ".backup kopia.db"`.
- Usługa i panel powinny działać jako ten sam użytkownik systemowy (pliki WAL muszą być zapisywalne dla obu).
- Awaryjny powrót do klasycznego trybu bazy: `DB_JOURNAL_MODE=DELETE` w `.env` i restart usługi.

## Diagnostyka z linii poleceń

```bash
cd /opt/3cx-glpi
# kto ma teraz telefon 519 wg GLPI (odświeża cache, jeśli jest starszy niż TTL)
/usr/bin/python3 -c 'import db, glpi_cache; db.init_db(); print(glpi_cache.get_glpi_phone_by_dn("519")); print(glpi_cache.resolve_phone_display_label("519"))'
```

## Historia zmian

### Kolejki, czas oczekiwania, filtr krótkich
- Jeden ticket na nieodebrane połączenie z kolejki zamiast 4–5 (łączenie nóg), zero ticketów, gdy ktoś odebrał.
- `EndCall` liczone jako nieodebrane. Linia `Wait time` w ticketach (po dopisaniu `time-*` w 3CX).
- Nieodebrane krótsze niż 15 s nie tworzą ticketu (`MISSED_CALL_MIN_RING_SECONDS`).
- Układ pól CDR w `.env` (`CDR_FIELDS`) zamiast na sztywno 7 pól. Wpisy `[DEDUP]` w live feedzie.

### v2.0
- Podział monolitu `cdr_to_glpi.py` (~2150 linii) na moduły (patrz tabela wyżej). Zachowanie aplikacji bez zmian — wynik porównano
  na identycznych danych ze starą wersją (te same tickety, przypisania i lokalizacje).
- Przypisywanie ticketów wg użytkownika telefonu w GLPI (Zasoby → Telefony), cache z konfigurowalnym TTL (`GLPI_PHONES_CACHE_TTL`).
- Stabilność: błąd przy jednej linii CDR nie zrywa już połączenia z 3CX; poprawne dekodowanie polskich liter na granicy porcji danych;
  SQLite w trybie WAL z timeoutem; `db_session()` gwarantuje commit/rollback/zamknięcie połączenia; atomowa podmiana cache
  (pusta odpowiedź GLPI nie kasuje cache); ponawianie żądań GET do GLPI (tworzenie ticketu nie jest ponawiane po błędzie serwera,
  żeby nie dublować ticketów); rotacja logów; `systemctl --no-ask-password` w panelu.
- Wydajność panelu: cache statusu usługi i statystyk (2 s), odczyt logów od końca pliku, live feed nie czyta dysku, gdy log się nie zmienił.
- Poprawka dopasowania nazwisk: litera „ł” (np. „Łukasz” = „Lukasz”).
- Testy automatyczne (`tests/`), `.env.example`.

### v1.19
- Grupa IT_Helpdesk id=27 dodawana w payloadzie ticketa jako grupa zgłaszająca (`_groups_id_requester`) i przypisana (`_groups_id_assign`).
