import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

import form_fill
import ingest
import job_tracker
import notify
import orchestrator
import sync_docs
import sync_sheets
from tailor import Tailor, apply_patch, render_pdf
from verify import check_inputs, verify

BASE = "# Sample Candidate\n- Built a Python tool\n- Analyzed a dataset\n"
FACTS = {"resume_bullets": [{"id": "python", "replaces": "Built a Python tool",
                            "text": "Built a command-line tool in Python"}]}
VALID_PATCH = {"operations": [
    {"op": "replace", "line": 2, "fact_id": "python", "text": "Built a command-line tool in Python"},
    {"op": "reorder", "start": 2, "order": [3, 2]},
]}
PROFILE = {"fields": {"first_name": "Sample"}, "portals": {"example.test": {
    "form": "form", "resume": "#resume", "fields": {"first_name": "#first"},
}}}
JD = "<nav>Menu</nav><p>Employment type: Full-time</p><h2>Requirements</h2><p>Python</p><h2>Benefits</h2><p>Extras</p>"
URL = "https://example.test/apply"


def sample():
    return ingest.make_job("2027 Software Engineer, New Grad", "Example",
                           "Boston, MA", URL, JD)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        browser_env = {key: os.environ[key] for key in ("PLAYWRIGHT_BROWSERS_PATH", "PATH", "HOME")
                       if key in os.environ}
        env = patch.dict(os.environ, {**browser_env, "DRY_RUN_SUBMIT": "true",
                                     "OPENAI_API_KEY": "test"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_filter_clean_and_dedup(self):
        job = sample()
        self.assertEqual(job.description, "Python")
        self.assertEqual(ingest.canonical_url(URL + "/?utm_term=ad"), URL)
        self.assertIsNone(ingest.make_job(job.title, job.company, "London, UK", URL, JD))
        self.assertIsNone(ingest.make_job("2026 Software Engineer, New Grad", job.company,
                                         job.location, URL, JD))
        self.assertIsNone(ingest.make_job("Summer 2027 Software Engineer Intern", job.company,
                                         job.location, URL, JD))
        self.assertIsNone(ingest.make_job("Quant Researcher", job.company, job.location, URL, JD))
        records = [(job.title, job.company, job.location, URL + "?utm_source=a", JD)] * 3
        with patch.object(ingest, "records", return_value=records):
            selected, errors = ingest.ingest([{}], {}, 5)
            self.assertEqual((selected, errors), ([job], 0))
            selected, errors = ingest.ingest(
                [{}], {job.job_hash: {"url_hash": job.url_hash, "status": "draft_ready"}}, 5
            )
            self.assertEqual((selected, errors), ([], 0))

    def test_feed_adapters(self):
        fixtures = [
            ({"type": "greenhouse", "board": "example", "company": "Example"},
             {"jobs": [{"title": "Intern", "location": {"name": "NYC"},
                        "absolute_url": URL, "content": JD}]}),
            ({"type": "lever", "board": "example", "company": "Example"},
             [{"text": "Intern", "categories": {"location": "NYC"}, "applyUrl": URL}]),
            ({"type": "ashby", "board": "example", "company": "Example"},
             {"jobs": [{"title": "Intern", "location": "NYC", "applyUrl": URL}]}),
            ({"type": "curated", "url": URL},
             [{"title": "Intern", "location": "NYC", "company": "Example", "apply_url": URL}]),
        ]
        for feed, payload in fixtures:
            with self.subTest(feed=feed["type"]), patch.object(ingest.requests, "get") as get:
                get.return_value.json.return_value = payload
                self.assertEqual(list(ingest.records(feed))[0][:4], ("Intern", "Example", "NYC", URL))
        with patch.object(ingest.requests, "get") as get:
            get.return_value.content = (
                b"<rss><channel><item><title>Intern</title><link>https://example.test/apply</link>"
                b"</item></channel></rss>"
            )
            feed = {"type": "rss", "url": URL, "company": "Example", "location": "NYC"}
            self.assertEqual(list(ingest.records(feed))[0][:4], ("Intern", "Example", "NYC", URL))

    def test_board_directory_rotates_and_deduplicates(self):
        csv_data = "ats,slug,company_name\n" + "\n".join(
            f"greenhouse,board{i:02},Company {i}" for i in range(66)
        )
        csv_data += "\ngreenhouse,board00,Company 0\nlever,other,Other\n"
        batches = [list(ingest.greenhouse_boards(csv_data, index)) for index in range(1, 5)]
        self.assertEqual([len(batch) for batch in batches], [17, 17, 16, 16])
        self.assertEqual([item["board"] for item in batches[1][:3]], ["board01", "board05", "board09"])
        self.assertEqual(len({item["board"] for batch in batches for item in batch}), 66)

    def test_fulltime_new_grad_uses_employer_link(self):
        item = {"title": "New College Grad 2027 Software Engineer", "company": "Example",
                "location": "NYC", "listingUrl": URL, "url": "https://aggregator.test/redirect"}
        with patch.object(ingest.requests, "get") as get:
            get.return_value.json.return_value = {"jobs": [
                item, {**item, "listingUrl": ""},
                {**item, "title": "New College Grad 2026 Software Engineer"},
            ]}
            jobs, errors = ingest.ingest([{"type": "fulltime_new_grad", "url": URL}], {}, None)
        self.assertEqual((len(jobs), errors), (1, 0))
        self.assertEqual(jobs[0].url, URL)
        self.assertTrue(jobs[0].target_year_stated)
        self.assertTrue(jobs[0].full_time_stated)

    def test_links_only_reports_all_matches_and_remembers_them(self):
        from datetime import datetime, timezone

        posted = datetime.now(timezone.utc).date().isoformat()
        fixture = [(f"2027 Software Engineer, New Grad {i}", f"Example {i}",
                    "Boston, MA", URL + f"/{i}", JD, posted) for i in range(7)]
        summary_file = self.directory / "summary.md"
        state = self.directory / "state.json"
        args = argparse.Namespace(ingest_only=False, no_sync=True, links_only=True)
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "input_json", return_value=[{}]), \
                patch.object(ingest, "records", return_value=fixture), \
                patch.object(orchestrator, "Tailor") as factory, \
                patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}):
            result = orchestrator.run(args, state)
            repeat = orchestrator.run(args, state)
        factory.assert_not_called()
        self.assertEqual((result["matched"], result["llm_calls"], repeat["matched"]), (7, 0, 0))
        self.assertEqual(summary_file.read_text().count("[Open application]"), 7)
        report = json.loads((self.directory / "artifacts/matched-jobs.json").read_text())
        self.assertEqual(len(report), 7)

    def test_tracker_keeps_applied_links_and_imports_actions_zip(self):
        from zipfile import ZipFile

        path = self.directory / "matched-jobs.zip"
        listing = {"company": "Example", "title": "Software Engineer Intern",
                   "location": "Boston, MA", "url": URL + "?utm_source=one"}
        with ZipFile(path, "w") as archive:
            archive.writestr("matched-jobs.json", json.dumps([listing]))
        first, added = job_tracker.merge("", job_tracker.load_listings(path))
        self.assertEqual(added, 1)
        applied = first.replace("- [ ] ", "- [x] ", 1)
        same = {**listing, "url": URL + "?utm_source=two"}
        different = {**listing, "title": "Quant Intern", "url": URL + "/quant"}
        refreshed, added = job_tracker.merge(applied, [same, different, different])
        self.assertEqual(added, 1)
        self.assertEqual(refreshed.count("- [x] "), 1)
        self.assertEqual(refreshed.count("- [ ] "), 1)
        self.assertIn("[Apply](" + URL + ")", refreshed)

    def test_listing_order_uses_posted_date_with_undated_last(self):
        records = [
            ("Software Engineer I", "Aardvark", "Boston, MA", URL + "/a", JD, "2026-04-01"),
            ("Software Engineer I", "Zebra", "Boston, MA", URL + "/z", JD, "2026-05-01"),
            ("Computational Biologist I", "Beta", "Boston, MA", URL + "/b", JD, None),
        ]
        with patch.object(ingest, "records", return_value=records):
            jobs, errors = ingest.ingest([{}], {}, None)
        self.assertEqual([job.company for job in jobs], ["Zebra", "Aardvark", "Beta"])
        self.assertEqual(errors, 0)
        rows = [{"company": job.company, "title": job.title, "location": job.location,
                 "url": job.url, "posted_at": job.posted_at, "entry_level_full_time": True} for job in reversed(jobs)]
        tracker, _ = job_tracker.merge("", rows[:2])
        tracker, _ = job_tracker.merge(tracker.replace("- [ ] ", "- [x] ", 1), rows[2:])
        self.assertLess(tracker.index("Zebra"), tracker.index("Aardvark"))
        self.assertLess(tracker.index("Aardvark"), tracker.index("Beta"))
        self.assertIn("- [x] 2026-04-01", tracker)

    def test_incremental_tracker_excludes_known_undated_and_pre_cutoff_jobs(self):
        def job(company, date):
            return ingest.make_job("Software Engineer I", company,
                                   "Boston, MA", URL + "/" + company, JD, date)

        known = job("Known", "2027-01-12")
        recent = job("New", "2027-01-11")
        listing = {"company": known.company, "title": known.title,
                   "location": known.location, "url": known.url, "entry_level_full_time": True}
        tracker, _ = job_tracker.merge("", [listing])
        snapshot = self.directory / "JOB_TRACKER.md"
        snapshot.write_text(tracker)
        args = argparse.Namespace(ingest_only=False, no_sync=True, links_only=True)
        candidates = [known, recent, job("Equal", "2027-01-10"),
                      job("Old", "2027-01-09"), job("Undated", None)]
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "input_json", return_value=[]), \
                patch.object(orchestrator, "ingest", return_value=(candidates, 0)), \
                patch.dict(os.environ, {"JOB_TRACKER_ENABLED": "true",
                                        "JOB_TRACKER_PATH": str(snapshot),
                                        "JOB_TRACKER_SINCE": "2027-01-10"}):
            output = orchestrator.run(args, self.directory / "state.json")
        self.assertEqual(output["matched"], 1)
        self.assertEqual(output["listings"][0]["url"], recent.url)
        inbox = json.loads((self.directory / "artifacts/tracker-input.json").read_text())
        self.assertEqual([row["url"] for row in inbox], [recent.url])

    def test_tracker_archives_old_rows_and_restores_checked_matches(self):
        eligible = {"company": "Example", "title": "Software Engineer I", "location": "Boston, MA",
                    "url": URL, "full_time_stated": True}
        old = {**eligible, "title": "Software Engineer Intern", "url": URL + "/intern"}
        ambiguous = {**eligible, "title": "Software Engineer", "url": URL + "/general"}
        tracker, _ = job_tracker.merge("", [eligible, old, ambiguous])
        tracker = tracker.replace("- [ ] ", "- [x] ")
        _, active, archived = job_tracker.tracker_sections(tracker)
        self.assertEqual(len(active), 1)
        self.assertEqual(len(archived), 2)
        self.assertTrue(all(row.startswith("- [x]") for row in archived))
        promoted = {**ambiguous, "entry_level_full_time": True}
        updated, _ = job_tracker.merge(tracker, [promoted])
        _, active, archived = job_tracker.tracker_sections(updated)
        self.assertEqual(len(active), 2)
        self.assertEqual(len(archived), 1)
        self.assertTrue(all(row.startswith("- [x]") for row in active + archived))
        self.assertEqual(job_tracker.merge(updated, [promoted])[0], updated)

    def test_sheet_layout_marks_old_records_without_overwriting_notes(self):
        existing = [sync_sheets.HEADERS,
                    ["2026-12-23", "Example", "Software Engineer I", "NYC", URL, "Applied", "Keep me"],
                    ["2026-12-22", "Example", "Staff Engineer", "NYC", URL + "/staff", "Saved", "Keep this too"]]
        sheet = {"properties": {"sheetId": 17, "gridProperties": {"rowCount": 1000, "columnCount": 26}}}
        requests = sync_sheets.sheet_layout_requests(sheet, existing, {URL})
        cells = next(req["updateCells"] for req in requests if "updateCells" in req
                     and req["updateCells"]["start"]["columnIndex"] == 7)
        self.assertEqual(cells["start"]["columnIndex"], 7)
        self.assertEqual([row["values"][0]["userEnteredValue"]["stringValue"] for row in cells["rows"]],
                         ["Eligibility", "Entry-level", "Archived"])
        basic_filter = requests[-1]["setBasicFilter"]["filter"]
        self.assertEqual(basic_filter["criteria"]["7"]["hiddenValues"], ["Archived"])
        self.assertTrue(any("sortRange" in req for req in requests))
        links = next(req["updateCells"] for req in requests if "updateCells" in req
                     and req["updateCells"]["start"]["columnIndex"] == 4)
        formula = links["rows"][0]["values"][0]["userEnteredValue"]["formulaValue"]
        self.assertEqual(formula, '=HYPERLINK("https://example.test/apply","Apply ↗")')
        self.assertEqual(sync_sheets.sheet_url(formula), URL)

    def test_sheets_reads_literal_separators_in_current_and_legacy_tracker_rows(self):
        listing = {
            "company": "Example · Research & Development",
            "title": "Software Engineer · Health [Data]",
            "location": "Remote · United States",
            "url": URL,
            "posted_at": "2026-12-23",
            "target_year_stated": False,
            "full_time_stated": True,
        }
        markdown, _ = job_tracker.merge("", [listing])
        markdown = markdown.replace("- [ ] ", "- [x] ", 1)
        self.assertIn(" &#183; ", markdown)
        legacy = markdown.replace(" &#183; ", " · ")
        expected = [[
            "2026-12-23", listing["company"], listing["title"], listing["location"],
            URL, "Applied", "",
        ]]
        self.assertEqual(sync_sheets.tracker_rows(markdown), expected)
        self.assertEqual(sync_sheets.tracker_rows(legacy), expected)

    def test_sheets_inserts_new_jobs_at_the_top_and_preserves_edits(self):
        from unittest.mock import Mock

        listing = {"company": "Example", "title": "Software Engineer Intern",
                   "location": "Boston, MA", "url": URL, "posted_at": "2027-01-01"}
        second = {**listing, "url": URL + "/quant", "title": "Quant Research Intern"}
        markdown, _ = job_tracker.merge("", [listing, second])
        markdown = markdown.replace("- [ ] ", "- [x] ", 1)
        rows = sync_sheets.tracker_rows(markdown)
        self.assertEqual(rows[0][5], "Applied")
        existing = [*rows[0][:5], "Interviewing", "Keep this note"]
        session = Mock()
        current = Mock()
        current.json.return_value = {"values": [sync_sheets.HEADERS, existing]}
        metadata = Mock()
        metadata.json.return_value = {"sheets": [{"properties": {"sheetId": 17, "title": "Jobs"}}]}
        session.get.side_effect = [current, metadata]
        self.assertEqual(sync_sheets.sync_missing(session, "sheet_test", rows), 1)
        insert, update = session.post.call_args.kwargs["json"]["requests"]
        self.assertEqual(insert["insertDimension"]["range"],
                         {"sheetId": 17, "dimension": "ROWS", "startIndex": 1, "endIndex": 2})
        self.assertEqual(update["updateCells"]["start"]["rowIndex"], 1)
        values = update["updateCells"]["rows"][0]["values"]
        self.assertEqual([cell["userEnteredValue"]["stringValue"] for cell in values], rows[1])

        session.reset_mock(side_effect=True)
        linked = [*rows[1][:4], f'=HYPERLINK("{rows[1][4]}","Apply ↗")', *rows[1][5:]]
        session.get.return_value.json.return_value = {"values": [sync_sheets.HEADERS, existing, linked]}
        self.assertEqual(sync_sheets.sync_missing(session, "sheet_test", rows), 0)
        session.post.assert_not_called()

    def test_grounding_and_pdf(self):
        markdown = apply_patch(BASE, VALID_PATCH, FACTS)
        self.assertTrue(markdown.endswith("- Analyzed a dataset\n- Built a command-line tool in Python\n"))
        invented = {"operations": [
            {"op": "replace", "line": 2, "fact_id": "python", "text": "Led a team of 100"},
        ]}
        with self.assertRaises(ValueError):
            apply_patch(BASE, invented, FACTS)
        render_pdf(markdown, self.directory / "resume.pdf")
        self.assertTrue((self.directory / "resume.pdf").read_bytes().startswith(b"%PDF-"))

    def test_zero_new_jobs_and_call_cap(self):
        args = argparse.Namespace(ingest_only=False, no_sync=True)
        with patch.object(orchestrator, "ingest", return_value=([], 0)), \
                patch.object(orchestrator, "Tailor") as factory:
            summary = orchestrator.run(args, self.directory / "state.json")
            factory.assert_not_called()
            self.assertEqual(summary["llm_calls"], 0)
        client = Mock()
        client.chat.completions.create.return_value.choices = [
            SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=json.dumps(VALID_PATCH)))
        ]
        with patch("openai.OpenAI", return_value=client) as factory:
            worker = Tailor(BASE, FACTS, "sample skill", 1)
            self.assertEqual(worker.run(sample()), VALID_PATCH)
            self.assertEqual(worker.run(sample()), {"operations": []})
            factory.assert_called_once_with(max_retries=0, timeout=30)
            client.chat.completions.create.assert_called_once()
            messages = client.chat.completions.create.call_args.kwargs["messages"]
            self.assertIn("sample skill", messages[0]["content"])
            self.assertEqual(json.loads(messages[1]["content"])["job_description"], "Python")

    def test_sync_oauth_service_account_and_fallback(self):
        target = self.directory / "resume.md"
        for credential in ("GOOGLE_OAUTH_TOKEN_JSON", "GOOGLE_SERVICE_ACCOUNT_JSON"):
            with self.subTest(credential=credential), patch.dict(os.environ, {
                "GOOGLE_DOC_ID": "sample", credential: "{}",
            }), patch("google.oauth2.credentials.Credentials.from_authorized_user_info"), \
                    patch("google.oauth2.service_account.Credentials.from_service_account_info"), \
                    patch("google.auth.transport.requests.AuthorizedSession") as session:
                response = session.return_value.__enter__.return_value.get.return_value
                response.content = BASE.encode()
                self.assertEqual(sync_docs.sync_docs(target), target)
                self.assertEqual(target.read_text(), BASE)
        with patch.dict(os.environ, {"GOOGLE_DOC_ID": "sample"}):
            self.assertEqual(sync_docs.sync_docs(target), target)
            self.assertEqual(target.read_text(), BASE)

    def test_guard_and_profile_checks(self):
        check_inputs(BASE, FACTS, PROFILE)
        for fields in ({"start_date": "2027-02-30"},
                       {"work_authorized_us": "No", "requires_sponsorship_now": "No"}):
            with self.assertRaises(ValueError):
                check_inputs(BASE, FACTS, {**PROFILE, "fields": fields})
        with patch.dict(os.environ, {"DRY_RUN_SUBMIT": "false"}):
            with self.assertRaises(ValueError):
                form_fill.form_fill(sample(), PROFILE, self.directory)

    def test_invalid_json_names_secret_without_exposing_value(self):
        for key in ("MASTER_FACTS_JSON", "JOB_PROFILE_JSON"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "private-value"}):
                with self.assertRaisesRegex(orchestrator.ConfigurationError, key) as caught:
                    orchestrator.input_json(key, "unused.json")
                self.assertNotIn("private-value", str(caught.exception))

    def test_role_templates_share_call_budget(self):
        science_job = ingest.make_job("Computational Biologist I", "Example",
                                      "Boston, MA", URL + "/biotech", JD)
        self.assertEqual(science_job.role, "Life sciences / healthtech")
        self.assertEqual(sample().role, "Software engineering")
        args = argparse.Namespace(ingest_only=False, no_sync=True)
        resume_dir = self.directory / "resume"
        resume_dir.mkdir()
        software = resume_dir / "base_resume.md"
        science = resume_dir / "life_sciences_resume.local.md"
        software.write_text(BASE)
        science.write_text(BASE.replace("Analyzed a dataset", "Analyzed clinical data"))
        used = []

        def model_run(worker, job):
            used.append((worker.base, worker.remaining))
            if worker.remaining:
                worker.remaining -= 1
            return {"operations": []}

        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "private_path", return_value=software), \
                patch.object(orchestrator, "input_json", side_effect=[[{}], FACTS, {"fields": {}, "portals": {}}]), \
                patch.object(orchestrator, "ingest", return_value=([sample(), science_job], 0)), \
                patch.dict(os.environ, {"MAX_LLM_CALLS_PER_RUN": "1", "RESUME_TAILOR_SKILL": "test"}), \
                patch.object(Tailor, "run", model_run):
            summary = orchestrator.run(args, self.directory / "state.json")
        self.assertEqual(used, [(software.read_text(), 1), (science.read_text(), 0)])
        self.assertEqual(summary["llm_calls"], 1)

    def test_browser_pipeline_and_notification(self):
        html = """<script>document.body.replaceChildren()</script>
        <form action="https://example.test/submit" method="post">
          <label>First name <input id="first" required></label>
          <label>Resume <input type="file" id="resume" required></label>
          <button type="submit">Submit</button>
        </form>"""
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "text/html"
        response._content = html.encode()
        job = sample()
        state = self.directory / "seen_jobs.json"
        args = argparse.Namespace(ingest_only=False, no_sync=True)
        base = self.directory / "base.md"
        base.write_text(BASE)
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "private_path", return_value=base), \
                patch.object(orchestrator, "input_json", side_effect=[[{}], FACTS, PROFILE]), \
                patch.object(orchestrator, "ingest", return_value=([job], 0)), \
                patch.object(Tailor, "run", return_value=VALID_PATCH), \
                patch.object(form_fill.requests, "get", return_value=response) as get:
            summary = orchestrator.run(args, state)
        get.assert_called_once_with(URL, timeout=15, allow_redirects=False)
        self.assertTrue(summary["jobs"][0].get("draft_ready"), summary)
        self.assertFalse(summary["jobs"][0]["submitted"])
        output = self.directory / "artifacts" / job.job_hash
        self.assertTrue((output / "draft.png").read_bytes().startswith(b"\x89PNG"))
        self.assertEqual(json.loads(state.read_text())[job.job_hash]["status"], "draft_ready")
        with patch.dict(os.environ, {"NOTIFY_WEBHOOK_URL": "https://example.test/hook"}), \
                patch.object(notify.requests, "post") as post:
            post.return_value.status_code = 204
            notify.notify(summary)
            post.assert_called_once_with("https://example.test/hook", json=summary,
                                         timeout=10, allow_redirects=False)
        result = {"draft_ready": True, "submitted": True, "portal_url": URL,
                  "screenshot": "draft.png", "reason": "review_required"}
        with self.assertRaises(Exception):
            verify(job, BASE, FACTS, VALID_PATCH, apply_patch(BASE, VALID_PATCH, FACTS), result, output)

    def test_run_failed_tolerates_minor_partial_board_errors(self):
        # 2 transient timeouts out of 1406 boards should not mark draft failed
        self.assertFalse(orchestrator.run_failed({
            "feed_errors": 2,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 1406,
                "boards_succeeded": 1365,
                "boards_failed": 2,
                "invalid_records": 0,
                "failed_sources": [
                    {"source": "greenhouse/one", "reason": "ReadTimeout"},
                    {"source": "greenhouse/two", "reason": "ReadTimeout"},
                ],
            },
        }))
        # A few invalid records should not mark draft failed
        self.assertFalse(orchestrator.run_failed({
            "feed_errors": 1,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 1406,
                "boards_succeeded": 1377,
                "boards_failed": 0,
                "invalid_records": 1,
                "failed_sources": [
                    {"source": "greenhouse/cityvetinc", "reason": "Invalid posting (TypeError)"},
                ],
            },
        }))
        # All checked boards failing should fail
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 2,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 2,
                "boards_succeeded": 0,
                "boards_failed": 2,
                "invalid_records": 0,
                "failed_sources": [
                    {"source": "greenhouse/one", "reason": "ReadTimeout"},
                    {"source": "greenhouse/two", "reason": "ReadTimeout"},
                ],
            },
        }))
        # Top-level feed failure should fail
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 1,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 8,
                "boards_succeeded": 8,
                "boards_failed": 0,
                "invalid_records": 0,
                "failed_sources": [
                    {"source": "greenhouse_directory/raw.githubusercontent.com", "reason": "HTTP 503"},
                ],
            },
        }))
        # High failure rate (>2 and >=10%) should fail
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 3,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 20,
                "boards_succeeded": 17,
                "boards_failed": 3,
                "invalid_records": 0,
                "failed_sources": [
                    {"source": f"greenhouse/b{i}", "reason": "ReadTimeout"} for i in range(3)
                ],
            },
        }))
        # 2 invalid records out of 1406 boards should still be tolerated
        self.assertFalse(orchestrator.run_failed({
            "feed_errors": 2,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 1406,
                "boards_succeeded": 1377,
                "boards_failed": 0,
                "invalid_records": 2,
                "failed_sources": [
                    {"source": f"greenhouse/b{i}", "reason": "Invalid posting (TypeError)"}
                    for i in range(2)
                ],
            },
        }))
        # 3+ invalid records on a non-board feed should fail
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 3,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 0,
                "boards_succeeded": 0,
                "boards_failed": 0,
                "invalid_records": 3,
                "failed_sources": [
                    {"source": "curated/feed", "reason": "Invalid posting (TypeError)"}
                    for i in range(3)
                ],
            },
        }))
        # Systemic invalid records (>=5% of checked boards and >2) should fail
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 75,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 1406,
                "boards_succeeded": 1377,
                "boards_failed": 0,
                "invalid_records": 75,
                "failed_sources": [
                    {"source": f"greenhouse/b{i}", "reason": "Invalid posting (TypeError)"}
                    for i in range(75)
                ],
            },
        }))
        # Any job error should still fail
        self.assertTrue(orchestrator.run_failed({
            "feed_errors": 0,
            "jobs": [{"error": "RuntimeError"}],
            "feed_scan": {},
        }))

    def test_main_warning_and_notify_behavior(self):
        import io
        import sys
        from contextlib import redirect_stdout

        summary_file = self.directory / "summary.md"
        partial = {
            "matched": 0,
            "feed_errors": 1,
            "llm_calls": 0,
            "jobs": [],
            "feed_scan": {
                "boards_checked": 1406,
                "boards_succeeded": 1365,
                "boards_failed": 1,
                "invalid_records": 0,
                "failed_sources": [{"source": "greenhouse/one", "reason": "ReadTimeout"}],
            },
        }
        buf = io.StringIO()
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "run", return_value=partial), \
                patch.object(orchestrator, "notify") as mock_notify, \
                patch.object(sys, "argv", ["orchestrator.py"]), \
                patch.dict(os.environ, {
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_STEP_SUMMARY": str(summary_file),
                }), \
                redirect_stdout(buf):
            self.assertEqual(orchestrator.main(), 0)
        mock_notify.assert_not_called()
        self.assertIn("::warning::Completed with 1 partial feed/record error(s);", buf.getvalue())
        self.assertIn(
            "> Warning: Completed with 1 partial feed/record error(s); see failed sources above.",
            summary_file.read_text(encoding="utf-8"),
        )

        failed = {
            **partial,
            "feed_errors": 3,
            "feed_scan": {
                "boards_checked": 0,
                "boards_succeeded": 0,
                "boards_failed": 0,
                "invalid_records": 3,
                "failed_sources": [
                    {"source": "curated/feed", "reason": "Invalid posting (TypeError)"}
                    for _ in range(3)
                ],
            },
        }
        with patch.object(orchestrator, "ROOT", self.directory), \
                patch.object(orchestrator, "run", return_value=failed), \
                patch.object(orchestrator, "notify") as mock_notify, \
                patch.object(sys, "argv", ["orchestrator.py"]), \
                patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(orchestrator.main(), 1)
        mock_notify.assert_called_once_with(failed)
