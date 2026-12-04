"""
Testy obsługi połączeń do kolejek: układ pól CDR, czas oczekiwania, łączenie nóg kolejki
(1 ticket zamiast 4-5), klasyfikacja EndCall i filtr krótko dzwoniących nieodebranych.

Uruchomienie: python3 -m unittest discover -s tests -b -v
"""

import os
import socket
import sys
import threading
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_app import AppTestCase, FAKE, cdr_line  # noqa: E402  (ustawia env i startuje atrape GLPI)

import admin_panel  # noqa: E402
import call_groups  # noqa: E402
import cdr_to_glpi  # noqa: E402
import config as cfg  # noqa: E402
import db  # noqa: E402
import utils  # noqa: E402
from call_groups import MissedCallCollector, merge_missed_legs  # noqa: E402

LAYOUT_10 = ["callid", "duration", "from-no", "from-dispname", "to-no", "final-dn", "final-dispname",
             "time-start", "time-answered", "time-end"]


def line10(callid, duration, from_no, from_name, to_no, final_dn, final_name, start="", answered="", end=""):
    return cdr_line(callid, duration, from_no, from_name, to_no, final_dn, final_name) + f",{start},{answered},{end}"


def ts(second):
    """Znacznik czasu w formacie 3CX; second = sekunda od 10:00:00."""
    return f"2026/12/02 10:{second // 60:02d}:{second % 60:02d}"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestLiveFeed(unittest.TestCase):
    def test_dedup_lines_are_visible_in_the_panel_live_feed(self):
        self.assertTrue(admin_panel.is_basic_log_line("26-12-02 10:00:10 [DEDUP] Polaczenie odebrane. Pominieto 3 nieodebranych"))
        self.assertTrue(admin_panel.is_basic_log_line("26-12-02 10:00:10 [POMINIETO GLPI] dzwonilo 9s"))


# =====================================================================
# POMOCNIKI CZASU
# =====================================================================

class TestTimeHelpers(unittest.TestCase):
    def test_time_formats_and_empty_values(self):
        expected = datetime(2026, 12, 2, 16, 53, 59)

        for text in ("2026/12/02 16:53:59", "2026-12-02 16:53:59", "2026-12-02T16:53:59", "2026-12-02T16:53:59Z",
                     "2026.12.02 16:53:59"):  # format z naszego 3CX
            self.assertEqual(utils.parse_cdr_time(text), expected, text)

        for text in ("", "0", "-", None, "nie-data", "1970/01/01 00:00:00", "0001/01/01 00:00:00"):
            self.assertIsNone(utils.parse_cdr_time(text), repr(text))

    def test_wait_for_answered_and_missed_calls(self):
        cdr = {"time_start": datetime(2026, 12, 2, 10, 0, 0),
               "time_answered": datetime(2026, 12, 2, 10, 0, 7),
               "time_end": datetime(2026, 12, 2, 10, 0, 41)}

        self.assertEqual(utils.compute_wait_seconds(cdr, answered=True), 7)    # do odebrania
        self.assertEqual(utils.compute_wait_seconds(cdr, answered=False), 41)  # do rozlaczenia

    def test_queue_call_with_answered_equal_to_start_uses_duration(self):
        """Kolejka/IVR: 3CX daje time-answered = time-start. Czekanie = (koniec - poczatek) - duration."""
        cdr = {"time_start": datetime(2026, 12, 4, 8, 10, 0),
               "time_answered": datetime(2026, 12, 4, 8, 10, 0),
               "time_end": datetime(2026, 12, 4, 8, 15, 30),
               "duration": "00:05:03"}

        self.assertEqual(utils.compute_wait_seconds(cdr, answered=True), 27)

        # Odebrane od razu (cale polaczenie = rozmowa): zostaje 0.
        cdr["duration"] = "00:05:30"
        self.assertEqual(utils.compute_wait_seconds(cdr, answered=True), 0)

    def test_wait_is_none_without_times_or_when_negative(self):
        self.assertIsNone(utils.compute_wait_seconds({}, answered=False))
        self.assertIsNone(utils.compute_wait_seconds(
            {"time_start": datetime(2026, 1, 1, 10, 0, 5), "time_end": datetime(2026, 1, 1, 10, 0, 0)}, False))

    def test_format_seconds(self):
        self.assertEqual(utils.format_seconds(0), "00:00:00")
        self.assertEqual(utils.format_seconds(90.7), "00:01:30")
        self.assertEqual(utils.format_seconds(3725), "01:02:05")
        self.assertIsNone(utils.format_seconds(None))
        self.assertIsNone(utils.format_seconds(-1))


# =====================================================================
# PARSER CDR I UKŁAD POL
# =====================================================================

class TestCdrLayout(AppTestCase):
    def setUp(self):
        super().setUp()
        cdr_to_glpi._unparsed_time_fields.clear()

    def test_default_layout_is_the_current_seven_fields(self):
        cdr = cdr_to_glpi.parse_cdr_line(cdr_line("00000000-01dd-8275", "00:00:35", "792989406", "792989406", "517", "520", "Michal"))

        self.assertEqual((cdr["callid"], cdr["duration"], cdr["from_no"], cdr["to_no"], cdr["final_dn"]),
                         ("00000000-01dd-8275", "00:00:35", "792989406", "517", "520"))
        self.assertIsNone(cdr["time_start"])
        self.assertIsNone(cdr["time_end"])

    def test_extra_columns_are_ignored_so_3cx_can_be_changed_first(self):
        """Najpierw mozna dopisac pola w 3CX, a .env zmienic pozniej - nic sie nie psuje."""
        # Uklad 7 pol ustawiony jawnie: inaczej test zalezy od CDR_FIELDS w .env na danej maszynie.
        with mock.patch.object(cfg, "CDR_FIELDS", LAYOUT_10[:7]):
            cdr = cdr_to_glpi.parse_cdr_line(line10("c1", "00:00:00", "1", "a", "699", "519", "x", ts(0), "", ts(20)))
        self.assertEqual(cdr["final_dn"], "519")
        self.assertIsNone(cdr["time_start"])

    def test_longer_layout_than_record_is_safe_so_env_can_be_changed_first(self):
        """Odwrotna kolejnosc: .env juz opisuje 10 pol, a 3CX jeszcze wysyla 7 - brak czasu, ale zadnego bledu."""
        with mock.patch.object(cfg, "CDR_FIELDS", LAYOUT_10):
            cdr = cdr_to_glpi.parse_cdr_line(cdr_line("c1", "00:00:10", "1", "a", "517", "520", "x"))

        self.assertEqual(cdr["final_dn"], "520")
        self.assertIsNone(cdr["time_start"])

    def test_times_are_parsed_with_extended_layout(self):
        with mock.patch.object(cfg, "CDR_FIELDS", LAYOUT_10):
            cdr = cdr_to_glpi.parse_cdr_line(line10("c1", "00:00:34", "Ext.603", "sala 11", "699", "528", "Karol",
                                                    ts(0), ts(7), ts(41)))

        self.assertEqual(cdr["time_start"], datetime(2026, 12, 2, 10, 0, 0))
        self.assertEqual(cdr["time_answered"], datetime(2026, 12, 2, 10, 0, 7))
        self.assertEqual(utils.compute_wait_seconds(cdr, answered=True), 7)

    def test_too_short_record_names_the_missing_fields(self):
        with self.assertRaises(ValueError) as ctx:
            cdr_to_glpi.parse_cdr_line("Call 1,00:00:10,1,a")

        self.assertIn("Brakuje pol", str(ctx.exception))
        self.assertIn("to-no", str(ctx.exception))

    def test_historyid_is_accepted_as_call_identifier(self):
        layout = ["historyid"] + LAYOUT_10[1:7]

        with mock.patch.object(cfg, "CDR_FIELDS", layout):
            cdr = cdr_to_glpi.parse_cdr_line(cdr_line("h42", "00:00:10", "1", "a", "517", "520", "x"))

        self.assertEqual(cdr["callid"], "h42")

    def test_unrecognised_time_format_is_reported_only_once(self):
        with mock.patch.object(cfg, "CDR_FIELDS", LAYOUT_10):
            for _ in range(3):
                cdr_to_glpi.parse_cdr_line(line10("c", "0", "1", "a", "699", "519", "x", "dziwny-czas", "", ""))

        self.assertEqual(self.read_log().count("Nie rozpoznano formatu czasu w polu time-start"), 1)

    def test_layout_validation(self):
        self.assertEqual(cdr_to_glpi.validate_cdr_layout(), [])

        with mock.patch.object(cfg, "CDR_FIELDS", ["callid", "duration", "duration"]):
            problems = " ".join(cdr_to_glpi.validate_cdr_layout())

        self.assertIn("brakuje wymaganych pol", problems)
        self.assertIn("powtarzaja sie", problems)


# =====================================================================
# KLASYFIKACJA: EndCall
# =====================================================================

class TestEndCall(AppTestCase):
    def test_endcall_is_a_missed_call_even_with_a_few_seconds_of_duration(self):
        """Wiersze 2202/2190 ze zrzutu: sala -> 699 -> EndCall, 2-4 s. Byly zapisywane jako odebrane."""
        for final in ("EndCall", "endcall", "ENDCALL"):
            cdr = {"to_no": "699", "final_dn": final, "duration": "00:00:04"}
            self.assertTrue(cdr_to_glpi.is_missed_call_cdr(cdr), final)

    def test_endcall_on_a_non_it_number_is_not_ours(self):
        self.assertFalse(cdr_to_glpi.is_missed_call_cdr({"to_no": "200", "final_dn": "EndCall", "duration": "00:00:04"}))

    def test_normal_answered_and_zero_duration_calls_are_classified_as_before(self):
        self.assertFalse(cdr_to_glpi.is_missed_call_cdr({"to_no": "699", "final_dn": "528", "duration": "00:00:34"}))
        self.assertTrue(cdr_to_glpi.is_missed_call_cdr({"to_no": "699", "final_dn": "528", "duration": "00:00:00"}))
        self.assertTrue(cdr_to_glpi.is_missed_call_cdr({"to_no": "699", "final_dn": "699", "duration": "00:00:09"}))

    def test_endcall_record_is_not_stored_as_answered_call(self):
        with mock.patch.object(cdr_to_glpi, "is_missed_call_ticket_time", return_value=True):
            cdr_to_glpi.handle_cdr_line(cdr_line("e1", "00:00:04", "Ext.464", "sala 464", "699", "EndCall", "EndCall"))

        self.assertEqual(self.cdr_rows(), [])
        self.assertEqual(len(FAKE.tickets), 1)
        self.assertTrue(FAKE.tickets[0]["input"]["name"].startswith("Nieodebrane"))
        self.assertNotIn("EndCall", FAKE.tickets[0]["input"]["content"])


# =====================================================================
# ZBIERACZ NOG KOLEJKI (czysta logika, zegar podmieniony)
# =====================================================================

def leg(final_dn, from_no="Ext.603", callid=None, **extra):
    data = {"callid": callid or f"id-{final_dn}", "from_no": from_no, "from_dispname": "sala 11",
            "to_no": "699", "final_dn": final_dn, "final_dispname": "", "duration": "00:00:00"}
    data.update(extra)
    return data


class TestCollector(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.collector = MissedCallCollector(10, clock=self.clock)

    def test_four_legs_become_one_group_after_the_window(self):
        outcomes = [self.collector.add_missed(leg(dn)) for dn in ("519", "520", "521", "528")]

        self.assertEqual(outcomes, ["new", "joined", "joined", "joined"])
        self.assertEqual(self.collector.pop_due(), [])           # okno jeszcze trwa

        self.clock.advance(10)
        groups = self.collector.pop_due()

        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]), 4)
        self.assertEqual(self.collector.pop_due(), [])           # nic nie zostaje

    def test_answered_record_cancels_the_waiting_legs(self):
        for dn in ("519", "520", "521"):
            self.collector.add_missed(leg(dn))

        self.assertEqual(self.collector.note_answered(leg("528", duration="00:00:34")), 3)

        self.clock.advance(60)
        self.assertEqual(self.collector.pop_due(), [])

    def test_legs_arriving_after_the_answered_record_are_suppressed(self):
        self.collector.note_answered(leg("528", duration="00:00:34"))

        self.assertEqual(self.collector.add_missed(leg("519")), "suppressed")
        self.assertEqual(self.collector.add_missed(leg("520")), "suppressed")

        self.clock.advance(60)
        self.assertEqual(self.collector.pop_due(), [])

    def test_late_legs_after_the_ticket_was_created_are_suppressed_for_one_more_window(self):
        self.collector.add_missed(leg("519"))
        self.clock.advance(10)
        self.assertEqual(len(self.collector.pop_due()), 1)

        self.clock.advance(5)
        self.assertEqual(self.collector.add_missed(leg("520")), "suppressed")

        self.clock.advance(10)  # okno rozstrzygniecia minelo: to juz nowe polaczenie
        self.assertEqual(self.collector.add_missed(leg("521")), "new")

    def test_different_callers_are_separate_groups(self):
        self.collector.add_missed(leg("519", from_no="Ext.603", callid="call-A"))
        self.collector.add_missed(leg("519", from_no="Ext.605", callid="call-B"))

        self.clock.advance(10)
        self.assertEqual(sorted(len(g) for g in self.collector.pop_due()), [1, 1])

    def test_shared_callid_groups_legs_even_with_different_caller_numbers(self):
        """Gdyby nogi mialy rozne from-no, ale wspolny callid (tak opisuje to dokumentacja 3CX)."""
        self.collector.add_missed(leg("519", from_no="699", callid="CALL-1"))
        self.collector.add_missed(leg("520", from_no="520", callid="CALL-1"))

        self.clock.advance(10)
        self.assertEqual([len(g) for g in self.collector.pop_due()], [2])

    def test_a_record_that_bridges_two_groups_merges_them(self):
        self.collector.add_missed(leg("519", from_no="A", callid="1"))
        self.collector.add_missed(leg("520", from_no="B", callid="2"))
        self.assertEqual(self.collector.add_missed(leg("521", from_no="A", callid="2")), "joined")

        self.clock.advance(10)
        self.assertEqual([len(g) for g in self.collector.pop_due()], [3])

    def test_window_zero_means_no_grouping(self):
        collector = MissedCallCollector(0, clock=self.clock)

        self.assertEqual(collector.add_missed(leg("519")), "immediate")
        self.assertEqual(collector.note_answered(leg("528")), 0)

    def test_force_pops_everything_immediately(self):
        self.collector.add_missed(leg("519"))
        self.assertEqual(len(self.collector.pop_due(force=True)), 1)

    def test_settled_memory_expires(self):
        self.collector.note_answered(leg("528"))
        self.clock.advance(11)
        self.assertEqual(self.collector.add_missed(leg("519")), "new")


class TestMerge(unittest.TestCase):
    def test_four_legs_show_the_queue_and_the_longest_wait(self):
        legs = [leg(dn, time_start=datetime(2026, 12, 2, 10, 0, 0), time_end=datetime(2026, 12, 2, 10, 0, 20), time_answered=None)
                for dn in ("519", "520", "521", "528")]

        merged = merge_missed_legs(legs)

        self.assertEqual(merged["final_dn"], "699")        # kolejka, a nie przypadkowy technik
        self.assertEqual(merged["to_no"], "699")
        self.assertEqual(merged["wait_seconds"], 20)
        self.assertEqual(merged["legs"], 4)

    def test_single_ordinary_leg_is_left_untouched(self):
        merged = merge_missed_legs([leg("521")])

        self.assertEqual(merged["final_dn"], "521")
        self.assertEqual(merged["legs"], 1)

    def test_endcall_final_is_replaced_by_the_dialed_queue(self):
        merged = merge_missed_legs([leg("EndCall", duration="00:00:04")])

        self.assertEqual(merged["final_dn"], "699")
        self.assertEqual(merged["duration"], "00:00:04")

    def test_wait_spans_from_earliest_start_to_latest_end(self):
        a = leg("519", time_start=datetime(2026, 12, 2, 10, 0, 2), time_end=datetime(2026, 12, 2, 10, 0, 12), time_answered=None)
        b = leg("520", time_start=datetime(2026, 12, 2, 10, 0, 0), time_end=datetime(2026, 12, 2, 10, 0, 18), time_answered=None)

        self.assertEqual(merge_missed_legs([a, b])["wait_seconds"], 18)

    def test_caller_name_comes_from_the_leg_that_knows_it(self):
        nameless = leg("519", from_dispname="")
        named = leg("520")

        self.assertEqual(merge_missed_legs([nameless, named])["from_dispname"], "sala 11")

    def test_queue_number_wins_as_target_when_legs_disagree(self):
        direct = leg("519", to_no="519")
        queue = leg("520", to_no="699")

        self.assertEqual(call_groups.pick_target_number([direct, queue]), "699")


# =====================================================================
# CALY PRZEPLYW: REKORDY CDR -> TICKET
# =====================================================================

class CallFlowCase(AppTestCase):
    def setUp(self):
        super().setUp()
        self.clock = FakeClock()

        for name, value in {
            "CDR_FIELDS": LAYOUT_10,
            "MISSED_CALL_GROUP_WINDOW_SECONDS": 10,
            "MISSED_CALL_MIN_RING_SECONDS": 15,
        }.items():
            patcher = mock.patch.object(cfg, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        patcher = mock.patch.object(cdr_to_glpi, "is_missed_call_ticket_time", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        cdr_to_glpi._missed_collector = MissedCallCollector(10, clock=self.clock)
        cdr_to_glpi._warned_no_ring_time = False
        cdr_to_glpi._unparsed_time_fields.clear()
        self.addCleanup(cdr_to_glpi.reset_missed_collector)

    def room_call_legs(self, ring_seconds=20, agents=("519", "520", "521", "528"), start=0):
        """Nieodebrane z sali na 699: po jednym rekordzie na kazdy dzwoniacy telefon (rozne callid)."""
        return [line10(f"leg-{dn}", "00:00:00", "Ext.603", "sala 11", "699", dn, "", ts(start), "", ts(start + ring_seconds))
                for dn in agents]

    def feed(self, *lines):
        for line in lines:
            cdr_to_glpi.handle_cdr_line(line)

    def finish_window(self, seconds=10):
        self.clock.advance(seconds)
        cdr_to_glpi.flush_pending_missed_calls()

    def missed_tickets(self):
        return [t["input"] for t in FAKE.tickets if t["input"]["name"].startswith("Nieodebrane")]


class TestQueueCalls(CallFlowCase):
    def test_nobody_answers_four_legs_make_exactly_one_ticket(self):
        self.feed(*self.room_call_legs(ring_seconds=20))

        self.assertEqual(FAKE.tickets, [])                    # nic natychmiast - czekamy na ewentualne odebranie
        self.finish_window()

        tickets = self.missed_tickets()
        self.assertEqual(len(tickets), 1)
        content = tickets[0]["content"]
        self.assertEqual(tickets[0]["name"], "Nieodebrane Polaczenie od sala 11")
        self.assertIn("From: Ext.603", content)
        self.assertIn("Final: 699", content)
        self.assertIn("Target: 699", content)
        self.assertIn("Wait time: 00:00:20", content)
        self.assertIn("Duration: 00:00:00", content)          # Duration jest teraz takze w nieodebranych
        self.assertIn("Rekordow CDR w polaczeniu: 4", self.read_log())

    def test_answered_call_leaves_no_missed_tickets_when_legs_come_first(self):
        answered = line10("leg-528", "00:00:34", "Ext.603", "sala 11", "699", "528", "Karol Nowakowski", ts(0), ts(7), ts(41))

        self.feed(*self.room_call_legs(agents=("519", "520", "521")), answered)
        self.finish_window()

        self.assertEqual(self.missed_tickets(), [])
        self.assertEqual(len(FAKE.tickets), 1)                # tylko ticket z odebranego
        self.assertIn("Pominieto 3 nieodebranych rekordow", self.read_log())

    def test_answered_call_leaves_no_missed_tickets_when_legs_come_after(self):
        answered = line10("leg-528", "00:00:34", "Ext.603", "sala 11", "699", "528", "Karol Nowakowski", ts(0), ts(7), ts(41))

        self.feed(answered, *self.room_call_legs(agents=("519", "520", "521")))
        self.finish_window()

        self.assertEqual(self.missed_tickets(), [])
        self.assertEqual(len(FAKE.tickets), 1)

    def test_answered_ticket_shows_both_wait_time_and_duration(self):
        answered = line10("c1", "00:00:34", "Ext.603", "sala 11", "699", "528", "Karol Nowakowski", ts(0), ts(7), ts(41))

        self.feed(answered)

        content = FAKE.tickets[0]["input"]["content"]
        self.assertIn("Wait time: 00:00:07", content)
        self.assertIn("Duration: 00:00:34", content)

    def test_endcall_group_gives_one_missed_ticket_with_the_queue_as_final(self):
        endcall = line10("leg-e", "00:00:04", "Ext.608", "sala 18", "699", "EndCall", "EndCall", ts(0), ts(0), ts(20))
        legs = [line10(f"leg-{dn}", "00:00:00", "Ext.608", "sala 18", "699", dn, "", ts(0), "", ts(20)) for dn in ("519", "520")]

        self.feed(endcall, *legs)
        self.finish_window()

        tickets = self.missed_tickets()
        self.assertEqual(len(tickets), 1)
        self.assertNotIn("EndCall", tickets[0]["content"])
        self.assertIn("Duration: 00:00:04", tickets[0]["content"])
        self.assertEqual(self.cdr_rows(), [])

    def test_late_leg_after_ticket_creation_does_not_make_a_second_ticket(self):
        self.feed(*self.room_call_legs(agents=("519", "520")))
        self.finish_window()
        self.clock.advance(3)

        self.feed(*self.room_call_legs(agents=("521",)))
        self.finish_window(5)

        self.assertEqual(len(self.missed_tickets()), 1)

    def test_two_separate_calls_from_the_same_room_make_two_tickets(self):
        self.feed(*self.room_call_legs(agents=("519", "520")))
        self.finish_window()
        self.clock.advance(30)

        self.feed(*self.room_call_legs(agents=("519", "520"), start=60))
        self.finish_window()

        self.assertEqual(len(self.missed_tickets()), 2)

    def test_two_different_rooms_make_two_tickets(self):
        other = [line10("x1", "00:00:00", "Ext.605", "sala 13", "699", "519", "", ts(0), "", ts(30))]

        self.feed(*self.room_call_legs(), *other)
        self.finish_window()

        self.assertEqual(sorted(t["name"] for t in self.missed_tickets()),
                         ["Nieodebrane Polaczenie od sala 11", "Nieodebrane Polaczenie od sala 13"])

    def test_missed_call_outside_working_hours_is_not_collected(self):
        with mock.patch.object(cdr_to_glpi, "is_missed_call_ticket_time", return_value=False):
            self.feed(*self.room_call_legs())

        self.assertEqual(cdr_to_glpi.get_missed_collector().pending, [])
        self.finish_window()
        self.assertEqual(FAKE.tickets, [])

    def test_window_zero_restores_the_old_one_ticket_per_record_behavior(self):
        cdr_to_glpi._missed_collector = MissedCallCollector(0, clock=self.clock)

        self.feed(*self.room_call_legs(ring_seconds=20))

        self.assertEqual(len(self.missed_tickets()), 4)

    def test_glpi_error_while_creating_the_group_ticket_is_contained(self):
        FAKE.always[("POST", "/Ticket")] = (500, {"error": "boom"})

        self.feed(*self.room_call_legs())
        self.finish_window()                                  # nie rzuca wyjatku

        self.assertIn("GLPI ERROR", self.read_log())
        self.assertEqual(FAKE.count("POST", "/Ticket"), 1)    # jeden ticket = jedna proba, bez duplikatow


class TestShortRingFilter(CallFlowCase):
    def ticket_count_for(self, ring_seconds):
        FAKE.reset()
        cdr_to_glpi._missed_collector = MissedCallCollector(10, clock=self.clock)
        self.clock.advance(100)
        self.feed(*self.room_call_legs(ring_seconds=ring_seconds, agents=("519", "520")))
        self.finish_window()
        return len(self.missed_tickets())

    def test_threshold_is_exactly_fifteen_seconds(self):
        self.assertEqual(self.ticket_count_for(14), 0)        # mniej niz 15 s: bez ticketu
        self.assertEqual(self.ticket_count_for(15), 1)        # 15 s: ticket
        self.assertEqual(self.ticket_count_for(40), 1)

    def test_skipped_call_is_logged_with_its_ring_time(self):
        self.ticket_count_for(9)

        self.assertIn("dzwonilo 9s (mniej niz 15s). Nie tworze ticketa.", self.read_log())

    def test_filter_can_be_disabled(self):
        with mock.patch.object(cfg, "MISSED_CALL_MIN_RING_SECONDS", 0):
            self.assertEqual(self.ticket_count_for(2), 1)

    def test_threshold_is_configurable(self):
        with mock.patch.object(cfg, "MISSED_CALL_MIN_RING_SECONDS", 30):
            self.assertEqual(self.ticket_count_for(25), 0)
            self.assertEqual(self.ticket_count_for(30), 1)

    def test_without_time_fields_the_filter_cannot_work_and_tickets_are_created_with_one_warning(self):
        with mock.patch.object(cfg, "CDR_FIELDS", LAYOUT_10[:7]):
            for caller in ("Ext.603", "Ext.605"):
                self.feed(cdr_line(f"c-{caller}", "00:00:00", caller, "sala", "699", "519", ""))
                self.finish_window(20)

        self.assertEqual(len(self.missed_tickets()), 2)
        self.assertEqual(self.read_log().count("nie ma time-start/time-end"), 1)

    def test_a_group_filtered_out_still_suppresses_its_late_legs(self):
        self.feed(*self.room_call_legs(ring_seconds=5, agents=("519", "520")))
        self.finish_window()
        self.feed(*self.room_call_legs(ring_seconds=5, agents=("521",)))
        self.finish_window(5)

        self.assertEqual(FAKE.tickets, [])


# =====================================================================
# PETLA ODBIORU Z 3CX (prawdziwe gniazdo)
# =====================================================================

class StopLoop(Exception):
    pass


class TestListenerLoop(CallFlowCase):
    def run_listener(self, send_then_close, window):
        """Uruchamia connect_to_3cx na prawdziwym gniezdzie. Zwraca (watek, liczba_polaczen)."""
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        self.addCleanup(server.close)
        connections = []

        def serve():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                connections.append(conn)
                threading.Thread(target=send_then_close, args=(conn,), daemon=True).start()

        threading.Thread(target=serve, daemon=True).start()

        patches = [
            mock.patch.object(cfg, "HOST", "127.0.0.1"),
            mock.patch.object(cfg, "PORT", server.getsockname()[1]),
            mock.patch.object(cfg, "MISSED_CALL_GROUP_WINDOW_SECONDS", window),
            mock.patch.object(cdr_to_glpi, "LOOP_TICK_SECONDS", 0.05),
            mock.patch.object(cdr_to_glpi.time, "sleep", side_effect=StopLoop),  # kolejny "reconnect" konczy watek
        ]

        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        cdr_to_glpi.reset_missed_collector()

        def target():
            try:
                cdr_to_glpi.connect_to_3cx()
            except StopLoop:
                pass

        thread = threading.Thread(target=target, daemon=True)
        thread.start()

        return thread, connections

    def wait_until(self, condition, seconds=8):
        done = threading.Event()
        deadline = seconds / 0.05

        for _ in range(int(deadline)):
            if condition():
                return True
            done.wait(0.05)

        return condition()

    def test_idle_connection_still_flushes_the_group_after_the_window(self):
        """Dane przychodza raz, potem cisza: ticket musi powstac sam po oknie, na tym samym polaczeniu."""
        release = threading.Event()

        def send_then_wait(conn):
            conn.sendall(("\n".join(self.room_call_legs(ring_seconds=30)) + "\n").encode("utf-8"))
            release.wait(10)
            conn.close()

        thread, connections = self.run_listener(send_then_wait, window=0.3)

        self.assertTrue(self.wait_until(lambda: len(self.missed_tickets()) >= 1), "ticket nie powstal po oknie")
        threading.Event().wait(0.5)

        self.assertEqual(len(self.missed_tickets()), 1)       # dokladnie jeden z czterech rekordow
        self.assertEqual(len(connections), 1)                 # bez zrywania polaczenia

        release.set()
        thread.join(8)
        self.assertFalse(thread.is_alive())

    def test_disconnect_flushes_waiting_groups_immediately(self):
        def send_and_close(conn):
            conn.sendall(("\n".join(self.room_call_legs(ring_seconds=30)) + "\n").encode("utf-8"))
            threading.Event().wait(0.2)
            conn.close()

        thread, _ = self.run_listener(send_and_close, window=3600)   # okno "na zawsze": tylko zerwanie moze wyslac

        self.assertTrue(self.wait_until(lambda: len(self.missed_tickets()) >= 1), "po zerwaniu ticket nie zostal wyslany")
        thread.join(8)
        self.assertEqual(len(self.missed_tickets()), 1)


if __name__ == "__main__":
    unittest.main()
