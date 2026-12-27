import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import checker  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))


class ExamAlertTests(unittest.TestCase):
    def setUp(self):
        self.fake_html = (ROOT / "tests" / "fake_open_page.html").read_text(encoding="utf-8")
        self.demo_exam = {
            "id": "demo_exam_2027",
            "name": "Demo Exam 2027",
            "year": 2027,
            "parser": "generic",
            "primary_url": "https://example.org/demo-2027",
            "urls": ["https://example.org/demo-2027"],
            "include_keywords": ["demo exam"],
            "apply_url_hints": ["apply", "register"],
            "pdf_enabled": False,
            "js_fallback": False,
        }

    def test_fake_open_page_detected_accurately(self):
        parsed = checker.strip_comments_and_extract(self.fake_html, self.demo_exam["primary_url"])
        result = checker.analyze_generic_html(parsed, self.demo_exam)
        self.assertEqual(result["status"], "Open")
        self.assertEqual(result["apply_url"], "https://example.org/demo-2027/apply")
        self.assertEqual(result["deadline_iso"], "2027-02-25")
        self.assertEqual(result["fee"], "₹1,500")
        ev_types = {e["type"] for e in result["events"]}
        self.assertIn("registration_open", ev_types)
        self.assertIn("admit_card", ev_types)
        # Commented-out 2026 link must NOT leak in
        self.assertNotIn("2026", " ".join(link["href"] for link in parsed["links"]))

    def test_commented_out_link_does_not_trigger_open(self):
        html = """
        <html><body>
          <h1>BITSAT-2027 Admissions</h1>
          <p>Notice:- Application form will be live by 28-DEC-2026 (tentative).</p>
          <!-- <a href="https://bitspilaniedu.com/FD2026/Bits/Default.aspx">Click here to Apply BITSAT-2026</a> -->
        </body></html>
        """
        bits_exam = {
            "id": "bitsat_2027",
            "name": "BITSAT 2027",
            "year": 2027,
            "parser": "bitsat",
            "primary_url": "https://admissions.bits-pilani.ac.in/",
        }
        parsed = checker.strip_comments_and_extract(html, bits_exam["primary_url"])
        result = checker.analyze_bitsat_html(parsed, bits_exam)
        self.assertEqual(result["status"], "Announced")
        self.assertIsNone(result["apply_url"])

    def test_bitsat_onclick_only_2027_link_detected(self):
        html = """
        <html><body>
          <a id="BITSAT-2027_message" onclick="fn_BITSAT_2027_message()">Click here to apply for BITSAT-2027</a>
          <script>
            function fn_BITSAT_2027_message() {
              window.open("https://bitspilaniedu.com/FD2027/Bits/Default.aspx", "_blank");
            }
          </script>
        </body></html>
        """
        bits_exam = {
            "id": "bitsat_2027",
            "name": "BITSAT 2027",
            "year": 2027,
            "parser": "bitsat",
            "primary_url": "https://admissions.bits-pilani.ac.in/",
        }
        parsed = checker.strip_comments_and_extract(html, bits_exam["primary_url"])
        result = checker.analyze_bitsat_html(parsed, bits_exam)
        self.assertEqual(result["status"], "Open")
        self.assertEqual(result["apply_url"], "https://bitspilaniedu.com/FD2027/Bits/Default.aspx")

    def test_ambiguous_open_text_requests_manual_check(self):
        html = """
        <html><body>
          <p>Demo Exam 2027 registration is open now.</p>
        </body></html>
        """
        parsed = checker.strip_comments_and_extract(html, self.demo_exam["primary_url"])
        result = checker.analyze_generic_html(parsed, self.demo_exam)
        self.assertNotEqual(result["status"], "Open")
        self.assertTrue(result["manual_check"])

    def test_mht_cet_pcm_only_filter_ignores_pcb(self):
        cet_exam = {
            "id": "mht_cet_2027_pcm",
            "name": "MHT CET 2027 PCM (Both Attempts)",
            "year": 2027,
            "parser": "generic",
            "primary_url": "https://cetcell.mahacet.org/",
            "include_keywords": ["mht-cet", "mht cet", "pcm"],
            "exclude_if_only_keywords": ["pcb"],
            "require_any_if_group_mentioned": ["pcm"],
            "apply_url_hints": ["mahacet.org", "apply"],
        }
        pcb_only_html = """
        <html><body>
          <a href="https://cetcell.mahacet.org/apply-pcb-2027">MHT-CET PCB Group 2027 Registration Open - Apply Now</a>
        </body></html>
        """
        parsed_pcb = checker.strip_comments_and_extract(pcb_only_html, cet_exam["primary_url"])
        self.assertEqual(checker.analyze_generic_html(parsed_pcb, cet_exam)["status"], "Not announced")

        pcm_html = """
        <html><body>
          <a href="https://cetcell.mahacet.org/apply-pcm-2027">MHT-CET PCM Group 2027 Registration Open - Apply Now</a>
        </body></html>
        """
        parsed_pcm = checker.strip_comments_and_extract(pcm_html, cet_exam["primary_url"])
        self.assertEqual(checker.analyze_generic_html(parsed_pcm, cet_exam)["status"], "Open")

    def test_pdf_notice_with_registration_word_is_not_open(self):
        cet_exam = {
            "id": "mht_cet_2027_pcm",
            "name": "MHT CET 2027 PCM (Both Attempts)",
            "year": 2027,
            "parser": "generic",
            "primary_url": "https://cetcell.mahacet.org/",
            "include_keywords": ["mht-cet", "mht cet", "pcm"],
            "exclude_if_only_keywords": ["pcb"],
            "require_any_if_group_mentioned": ["pcm"],
            "apply_url_hints": ["mahacet.org", "apply"],
        }
        pdf_notice_html = """
        <html><body>
          <a href="https://cetcell.mahacet.org/wp-content/uploads/2026/11/MHT-CET-2027-registration-schedule.pdf">
            Public Notice: MHT-CET PCM 2027 Registration Schedule
          </a>
        </body></html>
        """
        parsed = checker.strip_comments_and_extract(pdf_notice_html, cet_exam["primary_url"])
        res = checker.analyze_generic_html(parsed, cet_exam)
        self.assertEqual(res["status"], "Announced")
        self.assertIsNone(res["apply_url"])

    def test_rubee_not_dropped_when_phd_also_mentioned(self):
        rbu_exam = {
            "id": "rubee_2027",
            "name": "RUBEE 2027 (Ramdeobaba University, Nagpur)",
            "year": 2027,
            "parser": "generic",
            "primary_url": "https://rbunagpur.in/",
            "include_keywords": ["rubee", "ramdeobaba", "admission", "undergraduate", "b.tech", "btech"],
            "exclude_keywords": ["rupee"],
            "exclude_if_only_keywords": ["ph.d", "m.tech"],
            "require_any_if_group_mentioned": ["rubee", "b.tech", "btech", "undergraduate"],
            "apply_url_hints": ["admissions.rbunagpur.in", "apply", "register"],
        }
        html = """
        <html><body>
          <p>Admissions for Ph.D, M.Tech and B.Tech via RUBEE 2027 are open now.</p>
          <a href="https://admissions.rbunagpur.in/">Apply Online for RUBEE 2027 (B.Tech / M.Tech)</a>
        </body></html>
        """
        parsed = checker.strip_comments_and_extract(html, rbu_exam["primary_url"])
        res = checker.analyze_generic_html(parsed, rbu_exam)
        self.assertEqual(res["status"], "Open")

    def test_jee_main_navbar_2022_session2_does_not_match_2027(self):
        jee_exam = {
            "id": "jee_main_2027_s2",
            "name": "JEE Main 2027 Session 2",
            "year": 2027,
            "parser": "generic",
            "primary_url": "https://jeemain.nta.nic.in/",
            "include_keywords": ["session 2", "session-2", "session ii", "session-ii"],
            "exclude_if_only_keywords": ["session 1", "session-1", "session i", "session-i"],
            "apply_url_hints": ["examinationservices.nic.in", "online-application-form", "apply", "register"],
        }
        html = """
        <html><body>
          <ul>
            <li><a href="https://jeemain.nta.nic.in/old-2022">Score Card of JEE(Main) 2022 Session-2 Paper 1</a></li>
            <li><a href="https://jeemain.nta.nic.in/s1-2027">Online Application Form for JEE (Main) 2027 Session 1</a></li>
          </ul>
        </body></html>
        """
        parsed = checker.strip_comments_and_extract(html, jee_exam["primary_url"])
        res = checker.analyze_generic_html(parsed, jee_exam)
        self.assertEqual(res["status"], "Not announced")
        self.assertFalse(res["manual_check"])

    def test_scaler_nset_round_detection(self):
        intake = {
            "header": "January Intake",
            "start_date": "20th August 2026, 12:01 AM",
            "deadline": "9th January 2027, 11:59 PM",
            "status": "active",
            "test_date": "10th January 2027",
            "result_date": "12th January 2027",
            "interview_date": "13th January 2027 onwards",
            "offer_release_date": "2027-01-16",
            "test_id": "1327445",
        }
        escaped = json.dumps(intake).replace('"', "&quot;")
        html = f'<html><body><div data-next-intake-details="{escaped}">Application fee Rs. 1,000</div></body></html>'
        scaler_exam = {
            "id": "scaler_nset_2027",
            "name": "Scaler SST NSET",
            "year": 2027,
            "parser": "scaler_nset",
            "primary_url": "https://www.scaler.com/school-of-technology/admission/",
        }
        parsed = checker.strip_comments_and_extract(html, scaler_exam["primary_url"])
        res = checker.analyze_scaler_intake(parsed, scaler_exam)
        self.assertEqual(res["status"], "Open")
        self.assertEqual(res["deadline_iso"], "2027-01-09")
        self.assertEqual(res["fee"], "₹1,000")
        self.assertEqual(res["events"][0]["type"], "new_round_1327445")

    def test_no_duplicate_alerts_sent(self):
        state = checker.default_state()
        sent = []
        sender = lambda msg: (sent.append(msg) or True)

        with patch.object(checker, "fetch_url_static", return_value=(200, self.demo_exam["primary_url"], self.fake_html)):
            checker.process_exam(self.demo_exam, state, sender)
            first_count = len(sent)
            self.assertGreaterEqual(first_count, 1)
            # Second identical run must send ZERO duplicate alerts
            checker.process_exam(self.demo_exam, state, sender)
            self.assertEqual(len(sent), first_count)

    def test_deadline_reminders_14_7_3_1(self):
        for days in (14, 7, 3, 1):
            today = datetime(2027, 2, 25 - days, 9, 0, tzinfo=IST)
            rems = checker.compute_reminders("demo", "Demo Exam", "2027-02-25", "https://example.org", today=today)
            self.assertEqual(len(rems), 1)
            self.assertIn(f"{days}d", rems[0][0])

        for days in (15, 10, 5, 2, 0, -1):
            today = datetime(2027, 2, 25 - days, 9, 0, tzinfo=IST)
            rems = checker.compute_reminders("demo", "Demo Exam", "2027-02-25", "https://example.org", today=today)
            self.assertEqual(len(rems), 0)

    def test_three_consecutive_failures_alert_once(self):
        state = checker.default_state()
        sent = []
        sender = lambda msg: (sent.append(msg) or True)

        with patch.object(checker, "fetch_url_static", side_effect=RuntimeError("timeout")):
            checker.process_exam(self.demo_exam, state, sender)
            checker.process_exam(self.demo_exam, state, sender)
            self.assertEqual(len(sent), 0)
            checker.process_exam(self.demo_exam, state, sender)
            self.assertEqual(len(sent), 1)
            self.assertIn("3 times in a row", sent[0])
            # 4th failure should not spam
            checker.process_exam(self.demo_exam, state, sender)
            self.assertEqual(len(sent), 1)

    def test_weekly_heartbeat(self):
        state = checker.default_state()
        sent = []
        sender = lambda msg: (sent.append(msg) or True)
        t0 = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)
        results = [{"name": "BITSAT 2027", "status": "Announced", "deadline_iso": None}]

        self.assertTrue(checker.maybe_send_heartbeat(state, results, sender, now=t0))
        self.assertEqual(len(sent), 1)
        # 3 days later -> skip
        self.assertFalse(checker.maybe_send_heartbeat(state, results, sender, now=t0 + timedelta(days=3)))
        # 7 days later -> send again
        self.assertTrue(checker.maybe_send_heartbeat(state, results, sender, now=t0 + timedelta(days=7)))
        self.assertEqual(len(sent), 2)


if __name__ == "__main__":
    unittest.main()
