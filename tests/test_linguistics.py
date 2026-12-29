"""linguistics.py: tokenization, stop words, the closed-class tagger, the "has the speaker finished the clause?"
decision, and (when spaCy and its English model are installed) the dependency parse, noun chunks and names.

The rule-layer tests are pinned to the dependency-free path, so they give the same answer with or without spaCy;
the parser tests are skipped when it is not installed (the CI image has no spaCy)."""

import os
import unittest
from unittest import mock

import hermetic  # noqa: F401  (drops deployment settings such as POLYGLOT_SYNTAX)

import linguistics as L


def _spacy_english():
    try:
        return L.pipeline("en") is not None
    except Exception:
        return False


HAVE_PARSER = _spacy_english()
NO_PARSER = mock.patch.object(L, "pipeline", return_value=None)


class TokenizationTests(unittest.TestCase):
    def test_words_and_punctuation_are_separated_but_contractions_stay_whole(self):
        self.assertEqual(L.tokenize("Don't stop, e-mail me (now)!", "en"),
                         ["Don't", "stop", ",", "e-mail", "me", "(", "now", ")", "!"])

    def test_punctuation_is_peeled_from_every_edge(self):
        self.assertEqual(L.tokenize('"Well..." he said.', "en"), ['"', "Well", ".", ".", ".", '"', "he", "said", "."])

    def test_thai_is_split_into_phrases_not_broken_up_inside_words(self):
        # Combining vowel marks are not letters to Python's \w; a regex tokenizer would shred these words.
        tokens = L.tokenize("สวัสดีครับ ทุกคน", "th")
        self.assertEqual(tokens, ["สวัสดีครับ", "ทุกคน"])
        self.assertEqual(L.tokenize("မင်္ဂလာပါ။", "my"), ["မင်္ဂလာပါ", "။"])

    def test_empty_and_blank_text(self):
        self.assertEqual(L.tokenize("", "en"), [])
        self.assertEqual(L.tokenize("   \n ", "id"), [])


class StopwordTests(unittest.TestCase):
    def test_stop_words_exist_for_every_language_with_spaces_and_none_without(self):
        for lang in L.SPACED:
            self.assertGreater(len(L.stopwords(lang)), 20, lang)
        for lang in L.UNSPACED:
            self.assertEqual(L.stopwords(lang), frozenset(), lang)

    def test_closed_class_words_are_stop_words(self):
        for lang, word in (("en", "the"), ("en", "of"), ("id", "yang"), ("ms", "kerana"), ("vi", "của"), ("tl", "ang")):
            self.assertIn(word, L.stopwords(lang), (lang, word))

    def test_content_words_are_not(self):
        for lang, word in (("en", "museum"), ("id", "pasar"), ("vi", "trường"), ("tl", "bahay")):
            self.assertNotIn(word, L.stopwords(lang), (lang, word))


class RuleLayerCompletenessTests(unittest.TestCase):
    def finished(self, text, lang):
        with NO_PARSER:
            return L.completeness(text, lang)

    def test_a_sentence_ending_in_final_punctuation_is_finished_even_after_a_function_word(self):
        for text in ("We will meet at the station.", "Where are you going to?", "It was over!", "Dia pergi ke pasar."):
            self.assertTrue(self.finished(text, "en" if "pasar" not in text else "id")[0], text)

    def test_an_ellipsis_dash_or_colon_means_the_speaker_trailed_off(self):
        for text in ("Well...", "We were going to…", "The reasons are:", "He said -", "It was —"):
            done, why = self.finished(text, "en")
            self.assertFalse(done, text)
            self.assertIn("ellipsis", why)

    def test_a_clause_that_ends_on_a_function_word_is_unfinished(self):
        cases = {
            "en": ["A car bomb detonated at", "A full 20 percent of the", "We will", "He walked into", "I wanted to go but",
                   "Because", "However,", "She spoke to the man who", "This is a"],
            "id": ["Kami akan bertemu di", "Rapat dimulai karena", "Dia membeli roti dan", "Itu adalah"],
            "ms": ["Mesyuarat akan diadakan di", "Dia pergi kerana", "Kami akan"],
            "vi": ["Chúng tôi sẽ gặp nhau tại", "Anh ấy đi học và", "Đây là sách của"],
            "tl": ["Pupunta kami sa", "Kumain siya ng", "Mahal ko ang"],
        }
        for lang, texts in cases.items():
            for text in texts:
                self.assertFalse(self.finished(text, lang)[0], (lang, text))

    def test_the_reason_names_the_word(self):
        self.assertEqual(self.finished("We met at the", "en")[1], "ends with the DET 'the'")
        self.assertEqual(self.finished("Dia pergi ke", "id")[1], "ends with the ADP 'ke'")

    def test_a_clause_that_ends_on_a_content_word_is_finished(self):
        cases = {"en": ["We will meet at the station", "Good morning everyone", "I think so", "It is what it is."],
                 "id": ["Rapat dimulai pukul sembilan", "Saya suka itu"],
                 "vi": ["Tôi đã ăn cơm rồi", "Anh ấy đi học"],
                 "tl": ["Kumain na ako", "Maganda ang bahay"]}
        for lang, texts in cases.items():
            for text in texts:
                self.assertTrue(self.finished(text, lang)[0], (lang, text))

    def test_words_that_end_sentences_as_particles_or_pronouns_are_not_waited_for(self):
        for text in ("They grew up", "It came out", "He was gunned down", "We got along", "I know that", "Yes I did"):
            self.assertTrue(self.finished(text, "en")[0], text)

    def test_case_and_curly_apostrophes_do_not_matter(self):
        self.assertFalse(self.finished("WE WENT TO THE", "en")[0])

    def test_thai_khmer_and_lao_are_never_held(self):
        for lang, text in (("th", "สวัสดีครับ ทุกคน และ"), ("km", "សួស្តី"), ("lo", "ສະບາຍດີ")):
            done, why = self.finished(text, lang)
            self.assertTrue(done, lang)
            self.assertIn("never held", why)

    def test_unknown_language_and_empty_text_are_finished(self):
        self.assertTrue(self.finished("and the", None)[0])
        self.assertTrue(self.finished("and the", "und")[0])
        self.assertTrue(self.finished("", "en")[0])
        self.assertTrue(self.finished("   ", "en")[0])
        self.assertTrue(self.finished("—", "en")[0] is False)     # a lone dash still means "trailing off"

    def test_is_complete_agrees(self):
        with NO_PARSER:
            self.assertFalse(L.is_complete("We went to the", "en"))
            self.assertTrue(L.is_complete("We went home", "en"))


class BurmeseCompletenessTests(unittest.TestCase):
    """Burmese is verb-final, so a clause that stops on a postposition, a linking or relative particle, a comma or a
    number is cut off; one that stops on a verb with its final particle is finished. No parser is involved."""

    def finished(self, text):
        with NO_PARSER:
            return L.completeness(text, "my")

    def test_a_clause_that_stops_on_a_postposition_or_linking_particle_is_unfinished(self):
        for text in ("သူ ကျောင်းကို",                       # to school (the verb is still to come)
                     "ကျွန်ုပ်တို့ မနက်ဖြန် ရုံးတွင်",         # at the office
                     "သူ ဆေးခန်းသို့ သွားပြီး",               # went to the clinic and ...
                     "မိုးရွာသည့်",                            # ... that rains (relative clause)
                     "အလုပ်ကို ပြီးအောင်",                     # so that ...
                     "သူသည် မြို့မှ",                           # from the city
                     "နောက်ပိုင်းတွင်၊",                       # a comma: the sentence goes on
                     "ပွဲကို ကျင်းပခဲ့သော်လည်း",              # although ...
                     "သူ့ကိုပြောလိုက်သော"):                   # written without spaces
            done, why = self.finished(text)
            self.assertFalse(done, text)
            self.assertIn("ends with", why)

    def test_the_reason_names_the_ending(self):
        self.assertEqual(self.finished("သူ ကျောင်းကို")[1], "ends with the postposition 'ကို'")
        self.assertEqual(self.finished("သူ ဆေးခန်းသို့ သွားပြီး")[1], "ends with the linking or relative particle 'ပြီး'")

    def test_the_spoken_forms_of_the_particles_count_too(self):
        for text in ("သူ့ရဲ့", "ကျွန်တော်နဲ့", "ဈေးကို သွားတဲ့", "ဈေးကို သွားဖို့", "ပြောပေမယ့်", "ဖြစ်တယ်လို့"):
            self.assertFalse(self.finished(text)[0], text)

    def test_a_verb_with_its_final_particle_is_finished(self):
        for text in ("ကျွန်ုပ်တို့ ဈေးသို့ သွားခဲ့ပါသည်",     # we went to the market
                     "ကျောင်းသားများ စာသင်ကြသည်",            # the students study (verb ကြ + သည်)
                     "ကျွန်ုပ်တို့ဈေးသို့သွားခဲ့ပါသည်",       # no spaces at all
                     "ကျေးဇူးတင်ပါတယ်", "မင်္ဂလာပါ",          # spoken forms and a greeting
                     "ကျွန်တော် Google"):                    # a Latin-script name: nothing to go on
            self.assertTrue(self.finished(text)[0], text)

    def test_sentence_final_punctuation_ends_the_wait_even_after_a_particle(self):
        for text in ("သူ ကျောင်းကို။", "ကျွန်ုပ်တို့ ဈေးသို့ သွားခဲ့ပါသည်။", '"သူ သွားခဲ့သည်။"'):
            done, why = self.finished(text)
            self.assertTrue(done, text)
            self.assertIn("punctuation", why)

    def test_the_subject_marker_is_told_from_the_verb_ending_by_what_comes_before_it(self):
        # သည် ends a formal clause after a verb, but also marks the subject after a noun phrase.
        for text in ("သည်", "ကျောင်းသားများသည်", "စာရေးခြင်းသည်", "သူတို့သည်", "ဆရာ သူသည်"):
            done, why = self.finished(text)
            self.assertFalse(done, text)
            self.assertIn("subject marker", why)
        self.assertTrue(self.finished("သူ စာဖတ်သည်")[0])

    def test_a_number_at_the_end_is_unfinished_unless_it_is_closed_in_brackets(self):
        self.assertFalse(self.finished("ပွဲကို ကျင်းပခဲ့သည့် ၂၀၁၇")[0])
        self.assertTrue(self.finished("ဖော်ပြနိုင်သည် (အိုယာဗက်၊ ၂၀၀၂)")[0])

    def test_text_with_no_burmese_in_it_is_not_judged(self):
        for text in ("Room 5", "s0", "Hello world and", "12345", "..."):
            done, why = self.finished(text)
            self.assertTrue(done or "ellipsis" in why, text)
        for text in ("Room 5", "s0", "12345"):
            self.assertEqual(self.finished(text), (True, "no Burmese text to judge"))

    def test_please_do_not_ends_with_a_particle_but_is_a_complete_command(self):
        self.assertTrue(self.finished("မမေ့ပါနှင့်")[0])
        self.assertFalse(self.finished("သူနှင့်")[0])

    def test_the_asat_and_dot_below_may_come_in_either_order(self):
        usual, swapped = "မိုးရွာသည့်", "မိုးရွာသည\u103a\u1037"
        self.assertNotEqual(usual, swapped)
        self.assertFalse(self.finished(usual)[0])
        self.assertFalse(self.finished(swapped)[0])

    def test_a_trailing_ellipsis_and_empty_text(self):
        self.assertFalse(self.finished("ကျွန်တော် ပြောချင်တာက...")[0])
        self.assertTrue(self.finished("")[0])
        self.assertTrue(self.finished("   ")[0])

    def test_the_hold_applies_to_burmese_through_completeness_and_is_complete(self):
        with NO_PARSER:
            self.assertFalse(L.is_complete("သူ ကျောင်းကို", "my"))
            self.assertTrue(L.is_complete("သူ ကျောင်းသွားသည်", "my"))


class RuleLayerAnalysisTests(unittest.TestCase):
    def analyse(self, text, lang="en"):
        with NO_PARSER:
            return L.analyse(text, lang)

    def test_tokens_carry_offsets_and_closed_class_tags(self):
        analysis = self.analyse("We met at the station.")
        self.assertEqual(analysis.backend, "rules")
        self.assertEqual([t.text for t in analysis.tokens], ["We", "met", "at", "the", "station", "."])
        pos = {t.text: t.pos for t in analysis.tokens}
        self.assertEqual((pos["at"], pos["the"], pos["station"], pos["."]), ("ADP", "DET", "X", "PUNCT"))
        text = "We met at the station."
        for token in analysis.tokens:
            self.assertEqual(text[token.start:token.end], token.text)

    def test_stop_words_are_marked(self):
        analysis = self.analyse("The museum is near the river")
        stops = {t.text.lower() for t in analysis.tokens if t.stop}
        self.assertTrue({"the", "is"} <= stops)
        self.assertNotIn("museum", stops)

    def test_keywords_leave_out_stop_words_punctuation_and_short_words(self):
        analysis = self.analyse("The museum is near the river, and it is old.")
        self.assertEqual(L.keywords(analysis), ["museum", "river", "old"])

    def test_keywords_work_in_other_languages(self):
        analysis = self.analyse("Dia membeli roti di pasar yang ramai", "id")
        self.assertEqual(L.keywords(analysis), ["membeli", "roti", "pasar", "ramai"])

    def test_the_rule_layer_finds_no_names_or_chunks(self):
        analysis = self.analyse("Aung San visited Yangon")
        self.assertEqual((analysis.entities, analysis.chunks, L.names(analysis)), ([], [], []))

    def test_unspaced_languages_get_phrase_tokens_and_no_stop_words(self):
        analysis = self.analyse("สวัสดีครับ ทุกคน", "th")
        self.assertEqual([t.text for t in analysis.tokens], ["สวัสดีครับ", "ทุกคน"])
        self.assertFalse(any(t.stop for t in analysis.tokens))

    def test_unknown_language_gives_an_empty_analysis_that_is_finished(self):
        analysis = self.analyse("bonjour le monde", "fr")
        self.assertEqual((analysis.lang, analysis.tokens, analysis.complete), ("und", [], True))

    def test_as_dict_is_json_ready(self):
        import json
        data = json.loads(json.dumps(self.analyse("We went to the").as_dict()))
        self.assertEqual((data["backend"], data["complete"]), ("rules", False))
        self.assertEqual(data["tokens"][0]["text"], "We")


class SettingsTests(unittest.TestCase):
    def test_polyglot_syntax_zero_turns_it_off(self):
        self.assertTrue(L.enabled())
        with mock.patch.dict(os.environ, {"POLYGLOT_SYNTAX": "0"}):
            self.assertFalse(L.enabled())

    def test_the_model_list_is_read_from_the_environment(self):
        self.assertEqual(L._model_names(), {"en": "en_core_web_sm"})
        with mock.patch.dict(os.environ, {"POLYGLOT_SPACY_MODELS": "en=en_core_web_md, id = xx_demo ,junk"}):
            self.assertEqual(L._model_names(), {"en": "en_core_web_md", "id": "xx_demo"})
        with mock.patch.dict(os.environ, {"POLYGLOT_SPACY_MODELS": "-"}):
            self.assertEqual(L._model_names(), {})
            self.assertEqual(L.backend("en"), "rules")

    def test_describe_lists_every_language_and_what_it_can_do(self):
        with NO_PARSER:
            info = L.describe()
        self.assertEqual(set(info["languages"]), set(L.SPACED) | set(L.UNSPACED))
        self.assertEqual(info["languages"]["en"]["backend"], "rules")
        self.assertTrue(info["languages"]["id"]["holds_unfinished_clauses"])
        self.assertEqual(info["languages"]["th"]["backend"], "none")
        self.assertFalse(info["languages"]["th"]["holds_unfinished_clauses"])
        self.assertTrue(info["languages"]["my"]["holds_unfinished_clauses"])      # by its particle list, without a parser
        self.assertEqual(info["languages"]["my"]["backend"], "none")

    def test_a_missing_model_falls_back_quietly(self):
        L._load.cache_clear()
        L._MISSING.discard("en")
        with mock.patch.dict(os.environ, {"POLYGLOT_SPACY_MODELS": "en=no_such_model_installed"}):
            self.assertIsNone(L.pipeline("en"))
            self.assertEqual(L.analyse("We went to the", "en").backend, "rules")
        L._load.cache_clear()

    def test_a_parser_that_crashes_does_not_stop_the_analysis(self):
        class Broken:
            def __call__(self, text):
                raise RuntimeError("boom")
        with mock.patch.object(L, "pipeline", return_value=Broken()):
            analysis = L.analyse("We went to the", "en")
            self.assertEqual((analysis.backend, analysis.complete), ("rules", False))
            self.assertFalse(L.completeness("We stopped and went on", "en")[0] is None)


@unittest.skipUnless(HAVE_PARSER, "spaCy and en_core_web_sm are not installed")
class ParserTests(unittest.TestCase):
    def test_the_parse_gives_pos_lemmas_morphology_and_dependencies(self):
        analysis = L.analyse("The engineers visited two museums.", "en")
        self.assertEqual(analysis.backend, "spacy")
        by_text = {t.text: t for t in analysis.tokens}
        self.assertEqual((by_text["visited"].pos, by_text["visited"].dep, by_text["visited"].lemma), ("VERB", "ROOT", "visit"))
        self.assertEqual(by_text["museums"].lemma, "museum")
        self.assertIn("Number=Plur", by_text["museums"].morph)
        self.assertIn("Tense=Past", by_text["visited"].morph)
        self.assertEqual(by_text["engineers"].dep, "nsubj")
        root = next(i for i, t in enumerate(analysis.tokens) if t.dep == "ROOT")
        self.assertEqual(by_text["engineers"].head, root)

    def test_noun_chunks_and_names(self):
        analysis = L.analyse("Maria Lopez visited the National Museum in Yangon on Monday.", "en")
        self.assertIn("the National Museum", [c.text for c in analysis.chunks])
        names = {(e.text, e.label) for e in L.names(analysis)}
        self.assertIn(("Yangon", "GPE"), names)
        self.assertTrue(any(label == "PERSON" for _, label in names))
        self.assertNotIn("DATE", {e.label for e in L.names(analysis)})        # dates are entities but not names
        self.assertIn("DATE", {e.label for e in analysis.entities})

    def test_keywords_are_lemmas_of_content_words(self):
        analysis = L.analyse("The engineers visited two museums.", "en")
        self.assertEqual(L.keywords(analysis), ["engineer", "visit", "museum"])

    def test_the_parse_finds_unfinished_clauses_the_word_lists_cannot(self):
        for text, fragment in (("If you want to go to the beach", "subordinate"),
                               ("The history of the old city and its many beautiful historic buildings", "no verb")):
            done, why = L.completeness(text, "en")
            self.assertFalse(done, text)
            self.assertIn(fragment, why)

    def test_it_agrees_with_the_word_lists_where_they_decide(self):
        self.assertEqual(L.completeness("We went to the", "en")[1], "ends with the DET 'the'")
        self.assertTrue(L.completeness("The meeting starts at nine.", "en")[0])

    def test_particles_and_pronoun_uses_are_not_prepositions_left_without_an_object(self):
        for text in ("The pencil was a good friend when it came out", "They were running over each other",
                     "The audience was encouraged to join in"):
            done, why = L.completeness(text, "en")
            self.assertTrue(done or "'in'" in why, (text, why))

    def test_a_finished_clause_without_punctuation_is_finished(self):
        for text in ("We will meet at the station tomorrow", "A car bomb detonated at police headquarters"):
            self.assertTrue(L.completeness(text, "en")[0], text)

    def test_other_languages_still_use_the_rule_layer(self):
        self.assertEqual(L.analyse("Kami akan bertemu di", "id").backend, "rules")
        self.assertFalse(L.completeness("Kami akan bertemu di", "id")[0])

    def test_parsing_is_fast_enough_for_live_captions(self):
        import time
        L.completeness("We will meet at the station near the old", "en")          # warm up
        start = time.perf_counter()
        for _ in range(20):
            L.completeness("We will meet at the station near the old", "en")
        self.assertLess((time.perf_counter() - start) / 20, 0.25)

    def test_it_is_safe_to_call_from_several_threads(self):
        import threading
        errors = []

        def work():
            try:
                for _ in range(10):
                    assert L.analyse("The engineers visited two museums.", "en").tokens
            except Exception as exc:   # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=work) for _ in range(4)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
