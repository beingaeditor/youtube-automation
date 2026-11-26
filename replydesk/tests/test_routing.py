"""Trigger matching, question answering and reply composition (pure functions)."""
import unittest

from replydesk.demo import demo_config
from replydesk.router import pdf_instructions, route

LONG = demo_config("http://127.0.0.1:8765")
SHORT = demo_config("http://127.0.0.1:8765", "short")
URL = LONG.triggers[0].destination_url


class PdfIntent(unittest.TestCase):
    def assertPdf(self, text, kind, cfg=LONG):
        d = route(text, cfg)
        self.assertEqual(d.pdf, kind, f"{text!r}: {d.summary} {d.pdf_matches}")
        return d

    def test_bare_keyword_and_case_variants(self):
        for t in ["guide!", "GUIDE", "Guide", "gUiDe!!", "GUIDE please", "guide pls", "guide 🙏", "Guide sir",
                  "  guide.  ", "bhai guide bhejo", "guide link please"]:
            d = self.assertPdf(t, "request")
            self.assertIn(URL, d.reply_text)
            self.assertEqual(d.outcome, "auto_reply")

    def test_configured_phrases_and_request_verbs(self):
        for t in ["send me the worksheet", "Send me the worksheet please!", "please send the guide",
                  "can you share the worksheet?", "where can I get the guide?", "Could I get the chart worksheet?",
                  "I want the guide", "worksheet please"]:
            self.assertPdf(t, "request")

    def test_problem_is_not_a_request(self):
        for t in ["The guide link is broken", "the guide link isn't working", "I didn't get the guide",
                  "worksheet link gives 404", "can't open the pdf", "The guide link is broken, please send again"]:
            d = self.assertPdf(t, "problem")
            self.assertEqual(d.reply_text, "", "instructions must not be repeated on a reported problem")
            self.assertTrue(any(r.kind == "pdf_problem" for r in d.reviews))

    def test_declined_gets_nothing(self):
        for t in ["I don't need the guide", "I dont need the guide", "no need for the worksheet",
                  "I already have the guide", "don't want the guide"]:
            d = self.assertPdf(t, "declined")
            self.assertEqual(d.reply_text, "")
            self.assertEqual(d.outcome, "ignore")

    def test_mention_is_not_a_request(self):
        for t in ["great guide, thanks", "this guide helped a lot"]:
            d = self.assertPdf(t, "mention")
            self.assertEqual(d.outcome, "ignore")

    def test_unrelated(self):
        d = route("Great video!", LONG)
        self.assertEqual((d.pdf, d.question, d.outcome), ("none", "none", "ignore"))


class QuestionIntent(unittest.TestCase):
    def test_paraphrases_answer_from_faq(self):
        for t in ["Where does the worked example begin?", "When does the example start?",
                  "what time does the example start", "at what point does the demo begin?",
                  "Timestamp for the worked example?", "when does the walkthrough start"]:
            d = route(t, LONG)
            self.assertEqual(d.question, "answered", f"{t!r}: {d.questions}")
            self.assertEqual(d.reply_text, "The worked example starts at 02:10.")
            self.assertEqual(d.sources[0]["id"], "faq-example-start")

    def test_note_is_a_source(self):
        d = route("Is this a daily or weekly chart?", LONG)
        self.assertEqual(d.sources[0], {**d.sources[0], "type": "note", "id": "note-timeframe"})

    def test_unsupported_names_missing_information(self):
        d = route("Which broker do you recommend for options trading?", LONG)
        self.assertEqual(d.outcome, "review")
        self.assertEqual(d.reviews[0].kind, "question_unsupported")
        self.assertIn("broker", d.reviews[0].reason)

    def test_related_question_with_different_fact_is_not_answered(self):
        """Review finding: "end" must not be answered with the approved "start" time."""
        for t in ["When does the worked example end?", "When does the worked example finish?",
                  "How long is the worked example?", "Where does the worked example end?"]:
            d = route(t, LONG)
            self.assertEqual(d.reply_text, "", f"{t!r} was auto-answered: {d.reply_text!r}")
            self.assertEqual(d.reviews[0].kind, "question_ambiguous")
            self.assertIn("faq-example-start", d.reviews[0].reason)
        self.assertIn("end", route("When does the worked example end?", LONG).reviews[0].reason)

    def test_opposite_polarity_words_stay_distinct(self):
        d = route("Is the worksheet paid?", LONG)
        self.assertNotIn("Yes", d.reply_text)
        self.assertEqual(d.sources[0]["id"], "faq-worksheet-free")   # matched the approved "Is the PDF paid?"

    def test_combined_with_unsupported_fact_keeps_pdf_and_reviews_question(self):
        d = route("GUIDE please, and when does the example end?", LONG)
        self.assertEqual(d.outcome, "auto_reply+review")
        self.assertNotIn("02:10", d.reply_text)
        self.assertIn(URL, d.reply_text)

    def test_vague_question_goes_to_review(self):
        self.assertEqual(route("How?", LONG).reviews[0].kind, "question_ambiguous")

    def test_bare_pdf_question_is_not_answered_from_a_cost_faq(self):
        """Checklist case 2: "can i get the pdf??" was auto-answered "free to download" because the
        only content word, "pdf", is fully covered by the approved phrasing "Is the PDF paid?"."""
        for t in ["can i get the pdf??", "can I have the worksheet?", "where is the pdf?"]:
            d = route(t, LONG)
            self.assertEqual(d.pdf, "request", f"{t!r}: {d.summary}")
            self.assertEqual(d.reply_text, pdf_instructions(LONG.triggers[0], "long"))
            self.assertNotIn("free to download", d.reply_text)
        for t in ["what about the worksheet?", "the pdf?"]:
            d = route(t, LONG)
            self.assertNotIn("free to download", d.reply_text, f"{t!r} was auto-answered")
            self.assertEqual(d.reviews[0].kind, "question_ambiguous", f"{t!r}: {d.summary}")

    def test_generic_pdf_word_without_a_request_stays_a_question(self):
        for text in ["Where can I get the link to your camera?", "Can I get the PDF viewer you use?",
                     "Can I get the guide to your microphone?"]:
            d = route(text, LONG)
            self.assertEqual((d.outcome, d.reply_text), ("review", ""), text)
        d = route("Is the PDF paid?", LONG)
        self.assertEqual((d.pdf, d.question), ("none", "answered"))
        self.assertEqual(d.reply_text, "The Chart Worksheet is free to download.")
        self.assertEqual(route("don't send me the PDF", LONG).reply_text, "")

    def test_question_about_pdf_is_answered_not_delivered(self):
        d = route("Is the worksheet free?", LONG)
        self.assertEqual(d.question, "answered")
        self.assertEqual(d.reply_text, "The Chart Worksheet is free to download.")


class Combined(unittest.TestCase):
    def test_both_intents_one_reply(self):
        d = route("GUIDE please, and when does the example start?", LONG)
        self.assertEqual(d.outcome, "auto_reply")
        self.assertIn("02:10", d.reply_text)
        self.assertIn(URL, d.reply_text)
        self.assertTrue(d.reply_text.index("02:10") < d.reply_text.index(URL))
        self.assertEqual({s["type"] for s in d.sources}, {"faq", "trigger"})

    def test_unresolved_part_stays_visible(self):
        d = route("guide please and which broker do you use?", LONG)
        self.assertEqual(d.outcome, "auto_reply+review")
        self.assertIn(URL, d.reply_text)
        self.assertEqual(d.reviews[0].kind, "question_unsupported")
        self.assertIn("broker", d.reviews[0].clause)


class Shorts(unittest.TestCase):
    def test_short_points_to_profile_label_without_link(self):
        d = route("guide!", SHORT)
        self.assertIn("Chart Worksheet (free PDF)", d.reply_text)
        self.assertNotIn("http", d.reply_text)
        self.assertIn("profile", d.sources[0]["destination"])

    def test_short_combined(self):
        d = route("GUIDE please, and when does the example start?", SHORT)
        self.assertIn("02:10", d.reply_text)
        self.assertIn("Chart Worksheet (free PDF)", d.reply_text)


if __name__ == "__main__":
    unittest.main()
