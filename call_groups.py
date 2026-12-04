"""
call_groups.py - łączenie rekordów CDR tego samego połączenia.

PROBLEM, KTÓRY TO ROZWIĄZUJE
Kolejka 699 (sale) dzwoni do wszystkich techników naraz. Dla jednego połączenia 3CX zapisuje kilka
rekordów CDR (po jednym na każdy dzwoniący telefon). Gdy aplikacja traktowała każdy rekord osobno,
jedno nieodebrane połączenie dawało 4-5 ticketów, a nawet odebrane potrafiło zostawić po sobie kilka
"nieodebranych" (niedobrane nogi kolejki).

JAK TO DZIAŁA
  - Rekord NIEODEBRANY nie tworzy ticketu od razu. Trafia do grupy i czeka MISSED_CALL_GROUP_WINDOW_SECONDS.
  - Jeśli w tym czasie (albo chwilę wcześniej/później) przyjdzie rekord ODEBRANY tego samego połączenia,
    grupa jest wyrzucana: połączenie zostało odebrane, więc nieodebranych ticketów być nie powinno.
  - Jeśli nikt nie odebrał, z całej grupy powstaje JEDEN ticket.
  - Rekordy spóźnione (te same połączenie, już rozstrzygnięte) są pomijane przez kolejne okno czasowe.

KTÓRE REKORDY TO TO SAMO POŁĄCZENIE
Gdy mają wspólny callid LUB wspólny numer dzwoniącego (from-no). Dwa warunki naraz, bo nie zakładamy
z góry, jak 3CX numeruje nogi: jeśli dzielą callid, złapie je pierwszy warunek, a jeśli nie, drugi.
Cena: ten sam numer, który zadzwoni dwa razy w ciągu kilkunastu sekund, zostanie potraktowany jako jedno połączenie.

Moduł nie zna sieci, bazy ani GLPI. Zegar da się podmienić, więc jest w pełni testowalny.
"""

import time

import config as cfg
from utils import compute_wait_seconds, duration_to_seconds


class MissedCallCollector:
    def __init__(self, window_seconds, clock=time.monotonic):
        self.window = float(window_seconds)
        self.clock = clock
        self.pending = []   # grupy czekające: {"ids": set, "legs": [cdr, ...], "due": czas}
        self.settled = []   # rozstrzygnięte połączenia: [(ids, wygasa_o), ...]

    # ---------- pomocnicze ----------

    @staticmethod
    def identities(cdr):
        """Cechy, po których rozpoznajemy, że rekordy należą do jednego połączenia."""

        ids = set()
        callid = str(cdr.get("callid") or "").strip()
        caller = str(cdr.get("from_no") or "").strip()

        if callid:
            ids.add(("callid", callid))

        if caller:
            ids.add(("from", caller))

        return ids

    def _expire(self, now):
        self.settled = [item for item in self.settled if item[1] > now]

    def _is_settled(self, ids):
        return any(ids & settled_ids for settled_ids, _ in self.settled)

    def _matching_groups(self, ids):
        return [group for group in self.pending if group["ids"] & ids]

    def _settle(self, ids, now):
        self.settled.append((set(ids), now + self.window))

    # ---------- API ----------

    def add_missed(self, cdr):
        """
        Zgłasza rekord nieodebrany. Zwraca:
          "immediate"  - grupowanie wyłączone, utwórz ticket od razu,
          "suppressed" - to połączenie jest już rozstrzygnięte (ma ticket albo zostało odebrane),
          "new"        - założono nową grupę (ticket powstanie po oknie czasowym),
          "joined"     - dołączono do istniejącej grupy.
        """

        if self.window <= 0:
            return "immediate"

        now = self.clock()
        self._expire(now)
        ids = self.identities(cdr)

        if self._is_settled(ids):
            return "suppressed"

        matches = self._matching_groups(ids)

        if not matches:
            self.pending.append({"ids": set(ids), "legs": [cdr], "due": now + self.window})
            return "new"

        # Rekord łączy się z jedną lub kilkoma grupami (mógł je "zszyć"): scalamy w pierwszą.
        target = matches[0]

        for other in matches[1:]:
            target["ids"] |= other["ids"]
            target["legs"].extend(other["legs"])
            target["due"] = min(target["due"], other["due"])
            self.pending.remove(other)

        target["legs"].append(cdr)
        target["ids"] |= ids

        return "joined"

    def note_answered(self, cdr):
        """
        Zgłasza rekord ODEBRANY. Wyrzuca czekające nieodebrane rekordy tego połączenia i zapamiętuje
        je, żeby spóźnione nogi też zostały pominięte. Zwraca liczbę wyrzuconych rekordów.
        """

        if self.window <= 0:
            return 0

        now = self.clock()
        self._expire(now)
        ids = self.identities(cdr)
        dropped = 0

        for group in self._matching_groups(ids):
            dropped += len(group["legs"])
            ids |= group["ids"]
            self.pending.remove(group)

        self._settle(ids, now)

        return dropped

    def pop_due(self, force=False):
        """Zwraca listy rekordów (po jednej na grupę), których czas oczekiwania minął. force=True: wszystkie."""

        if not self.pending:
            return []

        now = self.clock()
        self._expire(now)

        due = [group for group in self.pending if force or group["due"] <= now]
        due.sort(key=lambda group: group["due"])

        for group in due:
            self.pending.remove(group)
            self._settle(group["ids"], now)

        return [group["legs"] for group in due]


def pick_target_number(legs):
    """Numer, na który dzwonił użytkownik: numer kolejki, jeśli któryś rekord go ma, inaczej z pierwszego rekordu."""

    for leg in legs:
        to_no = str(leg.get("to_no") or "").strip()

        if to_no in cfg.QUEUE_NUMBERS:
            return to_no

    return str(legs[0].get("to_no") or "").strip()


def merge_missed_legs(legs):
    """
    Skleja rekordy jednego nieodebranego połączenia w jeden rekord do ticketu.

    - dzwoniący i numer docelowy: z rekordu, który zna nazwę dzwoniącego (a cel to numer kolejki),
    - Final: gdy dzwoniło kilka telefonów albo połączenie zakończyło się akcją kolejki (np. EndCall),
      pokazujemy numer kolejki zamiast przypadkowego technika,
    - Duration: największa z wartości w rekordach,
    - czas oczekiwania: od najwcześniejszego startu do najpóźniejszego końca.
    """

    caller_leg = next((leg for leg in legs if str(leg.get("from_dispname") or "").strip()), legs[0])
    merged = dict(caller_leg)

    finals = {str(leg.get("final_dn") or "").strip().lower() for leg in legs}
    ends_with_action = str(merged.get("final_dn") or "").strip().lower() in cfg.MISSED_CALL_END_ACTIONS

    merged["to_no"] = pick_target_number(legs)

    if len(finals) > 1 or ends_with_action:
        merged["final_dn"] = merged["to_no"]
        merged["final_dispname"] = ""

    longest = max(legs, key=lambda leg: duration_to_seconds(leg.get("duration")) or 0)
    merged["duration"] = longest.get("duration") or "00:00:00"

    starts = [leg["time_start"] for leg in legs if leg.get("time_start")]
    ends = [leg["time_end"] for leg in legs if leg.get("time_end")]
    merged["time_start"] = min(starts) if starts else None
    merged["time_end"] = max(ends) if ends else None
    merged["time_answered"] = None
    merged["wait_seconds"] = compute_wait_seconds(merged, answered=False)
    merged["legs"] = len(legs)

    return merged
