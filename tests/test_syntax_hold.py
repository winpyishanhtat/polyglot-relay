"""The dashboard's use of linguistics.py: a live slice that stops mid-clause is held and joined to the next slice
before translation; names and key terms are counted per room; /api/syntax and /api/entities.

The texts are chosen so the word lists alone decide them, so the answers are the same with or without spaCy."""

import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import hermetic  # noqa: F401  (drops deployment settings and API keys)

import metrics
import web_ui
from web_ui import DashboardHandler, DashboardRuntime, DashboardServer


def holds(room="main", outcome="held"):
    return metrics.REGISTRY.value("polyglot_syntax_holds_total", room=room, outcome=outcome)


class HoldTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"POLYGLOT_HISTORY_FILE": "", "POLYGLOT_SYNTAX_HOLD_SECONDS": "6"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runtime = DashboardRuntime()
        self.addCleanup(self.runtime.stop)
        self.sent: list[tuple] = []
        patch = mock.patch.object(self.runtime, "submit", side_effect=lambda text, lang=None, room="main": self.sent.append((room, text, lang)))
        patch.start()
        self.addCleanup(patch.stop)
        self.seq = 0

    def slice(self, *results, room="main", received_ago=0.0):
        """Finish the next live slice with these (text, language) results, as the transcriber would.
        `received_ago`: how many seconds before now the audio of this slice reached the server."""
        with self.runtime._live_lock:
            self.runtime._live_rooms[self.seq] = room
            self.runtime._live_received[self.seq] = time.monotonic() - received_ago
            self.runtime._live_started[self.seq] = time.monotonic()
            self.runtime._live_finish(self.seq, list(results))
            self.seq += 1

    def tick(self):
        with self.runtime._live_lock:
            self.runtime._live_release()


class HoldTests(HoldTestCase):
    def test_an_unfinished_slice_waits_and_is_joined_to_the_next(self):
        before = (holds(), holds(outcome="merged"))
        self.slice(("We will meet at the", "en"))
        self.assertEqual(self.sent, [])                                  # held, not sent
        self.slice(("station tomorrow.", "en"))
        self.assertEqual(self.sent, [("main", "We will meet at the station tomorrow.", "en")])
        self.assertEqual((holds() - before[0], holds(outcome="merged") - before[1]), (1, 1))

    def test_a_burmese_slice_that_stops_on_a_postposition_is_held_and_joined(self):
        self.slice(("ကျွန်ုပ်တို့ မနက်ဖြန် ရုံးတွင်", "my"))                  # "we ... at the office"
        self.assertEqual(self.sent, [])
        self.slice(("အစည်းအဝေး ကျင်းပမည်", "my"))                          # "will hold a meeting"
        self.assertEqual(self.sent, [("main", "ကျွန်ုပ်တို့ မနက်ဖြန် ရုံးတွင် အစည်းအဝေး ကျင်းပမည်", "my")])

    def test_a_finished_burmese_slice_and_a_thai_slice_are_not_held(self):
        self.slice(("ကျွန်ုပ်တို့ ဈေးသို့ သွားခဲ့ပါသည်", "my"))
        self.slice(("สวัสดีครับ ทุกคน และ", "th"))
        self.assertEqual([lang for _, _, lang in self.sent], ["my", "th"])

    def test_a_finished_slice_goes_straight_through(self):
        self.slice(("We will meet at the station.", "en"))
        self.assertEqual(self.sent, [("main", "We will meet at the station.", "en")])
        self.assertEqual(self.runtime._held, {})

    def test_only_the_last_part_of_a_slice_is_held(self):
        self.slice(("Good morning everyone.", "en"), ("Today we will talk about the", "en"))
        self.assertEqual(self.sent, [("main", "Good morning everyone.", "en")])
        self.slice(("history of the city.", "en"))
        self.assertEqual(self.sent[1], ("main", "Today we will talk about the history of the city.", "en"))

    def test_the_joined_text_is_the_first_part_of_the_next_slice_and_the_rest_follow(self):
        self.slice(("We went to the", "en"))
        self.slice(("market. Then we", "en"), ("came home.", "en"))
        self.assertEqual(self.sent, [("main", "We went to the market. Then we", "en"), ("main", "came home.", "en")])

    def test_a_held_fragment_is_sent_alone_when_the_wait_is_over(self):
        before = holds(outcome="flushed")
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": "0.05"}):
            self.slice(("and then we went to the", "en"))
            self.tick()
            self.assertEqual(self.sent, [])                              # not yet... or very nearly
            time.sleep(0.12)
            self.tick()                                                  # the idle tick the live loop makes every 0.5 s
        self.assertEqual(self.sent, [("main", "and then we went to the", "en")])
        self.assertEqual(self.runtime._held, {})
        self.assertEqual(holds(outcome="flushed") - before, 1)

    def test_the_wait_counts_from_when_the_audio_arrived_not_from_when_it_was_transcribed(self):
        # A slow transcriber: the audio reached the server 100 s ago, the transcript is only back now. The wait
        # was over long ago, so nothing more is waited for.
        self.slice(("We will meet at the", "en"), received_ago=100)
        self.tick()
        self.assertEqual(self.sent, [("main", "We will meet at the", "en")])

    def test_a_fragment_is_not_sent_while_a_later_slice_of_the_room_is_still_being_transcribed(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": "0.01"}):
            self.slice(("We will meet at the", "en"))
            with self.runtime._live_lock:
                self.runtime._live_rooms[99] = "main"                    # the next slice: received, not yet transcribed
            time.sleep(0.05)
            self.tick()
            self.assertEqual(self.sent, [])                              # it may be the continuation
            with self.runtime._live_lock:
                self.runtime._live_rooms.pop(99)                         # ...it turned out to be nothing
            self.tick()
        self.assertEqual(self.sent, [("main", "We will meet at the", "en")])

    def test_a_slice_in_flight_in_another_room_does_not_keep_a_fragment_waiting(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": "0.01"}):
            self.slice(("We will meet at the", "en"), room="hall-a")
            with self.runtime._live_lock:
                self.runtime._live_rooms[99] = "hall-b"
            time.sleep(0.05)
            self.tick()
        self.assertEqual(self.sent, [("hall-a", "We will meet at the", "en")])

    def test_the_default_wait_is_one_maximum_slice_plus_two_seconds(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": ""}):
            self.assertEqual(web_ui.syntax_hold_seconds(), web_ui.live_slicing_settings()["max_ms"] / 1000 + 2)
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": "", "POLYGLOT_LIVE_MAX_SLICE_SECONDS": "12"}):
            self.assertEqual(web_ui.syntax_hold_seconds(), 14.0)
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": "3"}):
            self.assertEqual(web_ui.syntax_hold_seconds(), 3.0)

    def test_a_silent_slice_keeps_the_wait_going(self):
        self.slice(("We will meet at the", "en"))
        self.slice()                                                     # nothing recognised in this slice
        self.assertEqual(self.sent, [])
        self.assertIn("main", self.runtime._held)
        self.slice(("station.", "en"))
        self.assertEqual(self.sent, [("main", "We will meet at the station.", "en")])

    def test_a_change_of_language_sends_the_old_part_alone(self):
        self.slice(("We will meet at the", "en"))
        self.slice(("Selamat pagi semuanya.", "id"))
        self.assertEqual(self.sent, [("main", "We will meet at the", "en"), ("main", "Selamat pagi semuanya.", "id")])

    def test_at_most_a_few_slices_are_joined(self):
        self.slice(("We went to the", "en"))
        self.slice(("old market and", "en"))
        self.assertEqual(self.sent, [])                                  # joined once, still unfinished: held again
        self.slice(("bought some", "en"))                                # joined twice: the limit, so it goes
        self.assertEqual(self.sent, [("main", "We went to the old market and bought some", "en")])

    def test_the_limit_can_be_set(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_MAX_MERGES": "0"}):
            self.slice(("We went to the", "en"))
        self.assertEqual(self.sent, [("main", "We went to the", "en")])

    def test_rooms_are_held_separately(self):
        self.slice(("We will meet at the", "en"), room="hall-a")
        self.slice(("Good morning.", "en"), room="hall-b")
        self.assertEqual(self.sent, [("hall-b", "Good morning.", "en")])
        self.slice(("station.", "en"), room="hall-a")
        self.assertEqual(self.sent[-1], ("hall-a", "We will meet at the station.", "en"))

    def test_languages_without_word_spaces_are_never_held(self):
        self.slice(("สวัสดีครับ และ", "th"))
        self.slice(("မင်္ဂလာပါ", "my"))
        self.assertEqual(len(self.sent), 2)

    def test_it_can_be_switched_off(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX": "0"}):
            self.slice(("We will meet at the", "en"))
        self.assertEqual(self.sent, [("main", "We will meet at the", "en")])

    def test_held_text_is_not_lost_when_submitting_it_fails(self):
        self.runtime.submit.side_effect = ValueError("100 chunks are still processing")
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX_HOLD_SECONDS": "0"}):
            self.slice(("We went to the", "en"))
            self.tick()                                                  # the flush hits the error: reported, not raised
        self.assertEqual(self.runtime._held, {})
        self.assertTrue(any("not sent" in a["message"] for a in self.runtime.state.activity))

    def test_the_activity_feed_says_why_a_caption_is_waiting(self):
        self.slice(("We went to the", "en"))
        self.assertTrue(any("Waiting for the rest of the sentence" in a["message"] and "the" in a["message"]
                            for a in self.runtime.state.activity))

    def test_clearing_a_room_drops_its_held_fragment(self):
        self.slice(("We will meet at the", "en"), room="hall-a")
        self.slice(("We went to the", "en"), room="hall-b")
        self.runtime.forget_held("hall-a")
        self.assertEqual(list(self.runtime._held), ["hall-b"])
        self.slice(("station.", "en"), room="hall-a")
        self.assertEqual(self.sent, [("hall-a", "station.", "en")])         # nothing stale in front of it

    def test_the_live_counters_still_count_slices_and_chunks(self):
        self.slice(("We went to the", "en"))
        self.slice(("market.", "en"))
        self.assertEqual((self.runtime.state.live["slices"], self.runtime.state.live["chunks"]), (2, 1))


class NamesAndTermsTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"POLYGLOT_HISTORY_FILE": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runtime = DashboardRuntime()
        self.addCleanup(self.runtime.stop)

    def test_key_terms_are_counted_per_room(self):
        hall = self.runtime.room("hall-a")
        self.runtime._note_language(hall, "The museum is near the river", "en")
        self.runtime._note_language(hall, "The museum is closed", "en")
        report = hall.entities_report()
        terms = {t["term"]: t["count"] for t in report["terms"]}
        self.assertEqual(terms.get("museum"), 2)
        self.assertEqual(self.runtime.state.entities_report()["terms"], [])
        self.assertEqual(report["room"], "hall-a")

    def test_names_are_counted_from_the_parse_when_there_is_one(self):
        class Fake:
            def __init__(self, text, label):
                self.text, self.label, self.start, self.end = text, label, 0, 0
        analysis = mock.Mock(entities=[Fake("Yangon", "GPE"), Fake("Monday", "DATE")], tokens=[], backend="spacy")
        with mock.patch("linguistics.analyse", return_value=analysis):
            self.runtime._note_language(self.runtime.state, "x", "en")
            self.runtime._note_language(self.runtime.state, "x", "en")
        self.assertEqual(self.runtime.state.entities_report()["names"], [{"text": "Yangon", "label": "GPE", "count": 2}])

    def test_clearing_a_room_forgets_them(self):
        self.runtime._note_language(self.runtime.state, "The museum is near the river", "en")
        self.runtime.state.clear()
        self.assertEqual(self.runtime.state.entities_report()["terms"], [])

    def test_the_lists_stay_bounded(self):
        state = self.runtime.state
        for n in range(500):
            state.note_language([(f"Name{n}", "PERSON")], [f"term{n}"])
        self.assertLessEqual(len(state.names), 400)
        self.assertLessEqual(len(state.terms), 400)

    def test_other_languages_and_off_switch_do_nothing(self):
        self.runtime._note_language(self.runtime.state, "สวัสดีครับ", "th")
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX": "0"}):
            self.runtime._note_language(self.runtime.state, "The museum is near the river", "en")
        self.assertEqual(self.runtime.state.entities_report()["terms"], [])

    def test_a_parser_error_never_stops_a_caption(self):
        with mock.patch("linguistics.analyse", side_effect=RuntimeError("boom")):
            self.runtime._note_language(self.runtime.state, "The museum", "en")         # must not raise

    def test_the_send_loop_notes_what_was_said(self):
        self.runtime.producer = mock.Mock()
        self.runtime.submit("The museum is near the river", "en")
        thread = threading.Thread(target=self.runtime._send_loop, daemon=True)
        thread.start()
        deadline = time.monotonic() + 3
        while self.runtime.outbox.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        self.runtime.stop_event.set()
        thread.join(2)
        self.assertIn("museum", {t["term"] for t in self.runtime.state.entities_report()["terms"]})


class SyntaxRouteTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"POLYGLOT_HISTORY_FILE": "", "POLYGLOT_ACCESS_TOKEN": "", "POLYGLOT_VIEW_TOKEN": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runtime = DashboardRuntime()
        self.runtime.producer = mock.Mock()
        DashboardHandler.runtime = self.runtime
        DashboardHandler.limiter = web_ui.RequestRateLimiter()
        self.server = DashboardServer(("127.0.0.1", 0), DashboardHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.runtime.stop)

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method="POST" if data is not None else "GET",
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def test_get_syntax_says_what_is_available(self):
        status, body = self.call("/api/syntax")
        self.assertEqual(status, 200)
        self.assertTrue(body["enabled"])
        self.assertEqual(set(body["languages"]), {"en", "id", "ms", "vi", "tl", "th", "my", "km", "lo"})

    def test_post_syntax_analyses_text(self):
        status, body = self.call("/api/syntax", {"text": "We went to the", "lang": "en"})
        self.assertEqual(status, 200)
        self.assertFalse(body["complete"])
        self.assertIn("DET", body["reason"])
        self.assertEqual([t["text"] for t in body["tokens"]][:2], ["We", "went"])
        self.assertIn("keywords", body)

    def test_post_syntax_with_an_unknown_language_is_still_an_answer(self):
        status, body = self.call("/api/syntax", {"text": "bonjour le monde", "lang": "fr"})
        self.assertEqual((status, body["lang"], body["tokens"]), (200, "und", []))

    def test_post_syntax_rejects_a_body_that_is_not_an_object(self):
        request = urllib.request.Request(self.base + "/api/syntax", data=b"[1]", method="POST",
                                         headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(caught.exception.code, 400)

    def test_post_syntax_cuts_very_long_text(self):
        status, body = self.call("/api/syntax", {"text": "word " * 1000, "lang": "en"})
        self.assertEqual(status, 200)
        self.assertLessEqual(len(body["tokens"]), 100)

    def test_get_entities_reports_the_room(self):
        self.runtime.room("hall-a").note_language([("Yangon", "GPE")], ["museum"])
        status, body = self.call("/api/entities?room=hall-a")
        self.assertEqual(status, 200)
        self.assertEqual(body["names"], [{"text": "Yangon", "label": "GPE", "count": 1}])
        self.assertEqual(body["terms"], [{"term": "museum", "count": 1}])
        self.assertEqual(self.call("/api/entities?room=BAD%20ROOM%21")[0], 400)

    def test_the_clear_route_forgets_a_held_fragment(self):
        with self.runtime._live_lock:
            self.runtime._held["main"] = ("We went to the", "en", time.monotonic() + 60, 0)
        self.assertEqual(self.call("/api/clear", {})[0], 200)
        self.assertEqual(self.runtime._held, {})

    def test_syntax_changes_need_the_access_token_like_every_other_post(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_ACCESS_TOKEN": "s3cret"}):
            self.assertEqual(self.call("/api/syntax", {"text": "x", "lang": "en"})[0], 401)


if __name__ == "__main__":
    unittest.main()
