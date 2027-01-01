import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, call

from unittest.mock import patch

import ingest
import job_tracker


class FullTimeIngestTests(unittest.TestCase):
    def job(self, title, markup="", **options):
        return ingest.make_job(title, "Example", "Boston, MA",
                               "https://example.com/jobs/123", markup, **options)

    def test_dry_lab_and_healthtech_roles(self):
        for title in ("Junior Bioinformatician", "Associate Computational Biologist", "Biostatistician I",
                      "Clinical Data Scientist I", "Statistical Programmer I", "Junior Pharmacometrician"):
            with self.subTest(title=title):
                job = self.job(title, employment="FullTime")
                self.assertEqual(job.role, "Life sciences / healthtech")
                self.assertTrue(job.full_time_stated)
        healthtech = self.job("Backend Engineer I", domain="healthtech", employment="FullTime")
        self.assertEqual(healthtech.role, "Life sciences / healthtech")
        dry_lab = self.job("Scientist I", "Biopharma role focused on statistical modeling.", employment="FullTime")
        self.assertEqual(dry_lab.role, "Life sciences / healthtech")
        self.assertIsNone(self.job("Research Associate", "Biotech role. Perform assays and cell culture."))

    def test_rejects_unrelated_and_non_permanent_roles(self):
        for title in ("Quant Researcher", "Bioinformatics Intern", "Software Engineering Co-op",
                      "Part-time Data Engineer", "Computational Biology Postdoctoral Fellow"):
            with self.subTest(title=title):
                self.assertIsNone(self.job(title))
        for kind in ("Intern", "PartTime", "Contract", "Temporary"):
            with self.subTest(employment=kind):
                self.assertIsNone(self.job("Bioinformatics Engineer", employment=kind))
        self.assertIsNone(self.job("Bioinformatics Engineer", "<p>Employment type: Contract</p>"))

    def test_start_cohort_and_employment_evidence(self):
        official = self.job("Software Engineer I", "<p>Start date: July 2027</p>", employment="FullTime")
        self.assertTrue(official.target_year_stated)
        self.assertTrue(official.full_time_stated)
        self.assertIsNone(self.job("Software Engineer — New Grad 2028"))
        self.assertIsNone(self.job("Bioinformatics Scientist", "<p>Class of 2026 only</p>"))
        rolling = self.job("Associate Bioinformatics Scientist", "Established in 2026.", employment="FullTime")
        self.assertFalse(rolling.target_year_stated)
        self.assertTrue(rolling.full_time_stated)
        range_job = self.job("Associate Bioinformatics Scientist", "<p>Class of 2026 or 2027</p>", employment="FullTime")
        self.assertTrue(range_job.target_year_stated)

    def test_entry_level_full_time_requires_positive_evidence(self):
        for title in ("Staff Software Engineer", "Senior Computational Biologist",
                      "Research Associate II", "Software Engineer IV", "Lead Bioinformatician",
                      "Founding Software Engineer", "Software Engineer"):
            with self.subTest(title=title):
                self.assertIsNone(self.job(title, employment="FullTime"))
        self.assertIsNone(self.job("Software Engineer I"))
        self.assertIsNone(self.job("Junior Software Engineer", "5+ years of experience", employment="FullTime"))
        self.assertIsNotNone(self.job("Bioinformatics Scientist", "0–2 years of experience", employment="FullTime"))
        self.assertIsNotNone(self.job("Software Engineer", employment="FullTime", source_entry_level=True))
        self.assertIsNotNone(self.job("Associate Research Scientist", "Biopharma role: machine learning. This is a full-time role."))
        self.assertIsNotNone(self.job("Software Engineer I", "<p>Full time</p>"))

    def test_followed_board_wins_duplicate_and_reports_unknowns(self):
        feeds = [
            {"type": "curated", "url": "https://example.com/feed"},
            {"type": "curated", "url": "https://example.com/followed", "followed": True},
        ]
        records = [("Software Engineer I", "Example", "Boston, MA",
                    "https://example.com/jobs/123", "", None, "Full-time")]
        with patch.object(ingest, "records", return_value=records):
            jobs, errors = ingest.ingest(feeds, {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0].followed)
        self.assertEqual(job_tracker.select_untracked(jobs, "", None), jobs)
        self.assertEqual(job_tracker.select_untracked(jobs, "", "2026-12-01"), [])

    def test_fetch_backs_off_and_respects_long_retry_after(self):
        unavailable = Mock(status_code=503, headers={})
        limited = Mock(status_code=429, headers={"Retry-After": "3"})
        ready = Mock(status_code=200, headers={})
        with patch.object(ingest.requests, "get", side_effect=[unavailable, limited, ready]), \
                patch.object(ingest, "sleep") as sleep:
            self.assertIs(ingest.fetch("https://example.com", 4), ready)
            self.assertEqual(sleep.call_args_list, [call(1), call(3)])
        limited.headers["Retry-After"] = "120"
        with patch.object(ingest.requests, "get", return_value=limited) as get, \
                patch.object(ingest, "sleep") as sleep:
            self.assertIs(ingest.fetch("https://example.com", 4), limited)
            get.assert_called_once()
            sleep.assert_not_called()

    def test_ingest_rejects_stale_undated_future_and_blank_descriptions(self):
        now = datetime.now(timezone.utc)
        url = "https://example.com/"
        fixture = [
            ("Software Engineer I", name, "Boston, MA", url + name, description, date, "FullTime")
            for name, description, date in [
                ("recent", "Zero years of experience required", now.date().isoformat()),
                ("stale", "Entry-level role", (now - timedelta(days=31)).isoformat()),
                ("undated", "Entry-level role", None),
                ("future", "Entry-level role", (now + timedelta(days=1)).isoformat()),
                ("blank", "", now.date().isoformat()),
            ]
        ]
        with patch.object(ingest, "records", return_value=fixture):
            jobs, errors = ingest.ingest([{}], {}, None, posting_days=30)
        self.assertEqual(errors, 0)
        self.assertEqual([job.company for job in jobs], ["recent"])

    def test_curated_employer_description_can_override_the_feed(self):
        now = datetime.now(timezone.utc)
        date = now.date().isoformat()
        board = "https://job-boards.greenhouse.io/example/jobs/"
        feed = {"type": "fulltime_new_grad", "url": "https://example.com/feed"}
        candidates = [{"title": "2027 Software Engineer, New Grad", "company": f"Firm {i}",
                       "location": "Boston, MA", "listingUrl": board + str(i),
                       "posted": date, "matchKind": "entry_level"} for i in range(1, 5)]

        def get(url, timeout, **options):
            if url == feed["url"]:
                return Mock(status_code=200, json=lambda: {"jobs": candidates})
            self.assertTrue(url.startswith("https://boards-api.greenhouse.io/"))
            self.assertFalse(options["allow_redirects"])
            record = {
                "1": {"content": "<h2>Requirements</h2><p>0 to 2 years of experience</p>"},
                "2": {"content": "<h2>Requirements</h2><p>4+ years of experience</p>"},
                "3": {"content": "", "first_published": date},
                "4": {"content": "This is a full-time role.",
                      "first_published": (now - timedelta(days=40)).isoformat()},
            }[url.rsplit("/", 1)[1]]
            return Mock(status_code=200, json=lambda: record)

        with patch.object(ingest, "fetch", side_effect=get):
            jobs, errors = ingest.ingest([feed], {}, None, posting_days=30)
        self.assertEqual(errors, 0)
        self.assertEqual([job.company for job in jobs], ["Firm 1"])
        self.assertIn("0 to 2 years", jobs[0].description)

    def test_board_diagnostics_distinguish_success_failure_and_skips(self):
        import requests

        directory = Mock(text="ats,slug,company_name\n" + "\n".join(
            f"greenhouse,firm{i:02d},Firm {i}" for i in range(13)
        ))

        def records(source, **options):
            if source["board"] == "firm12":
                raise ingest.GreenhouseDeferred
            status = {"firm00": 404, "firm08": 429}.get(source["board"])
            if status:
                response = requests.Response()
                response.status_code = status
                raise requests.HTTPError(response=response)
            return []

        data = {}
        with patch.object(ingest, "fetch", return_value=directory), \
                patch.object(ingest, "records", side_effect=records) as read_board, \
                patch.dict(ingest.os.environ, {"GITHUB_RUN_NUMBER": "1"}):
            jobs, errors = ingest.ingest(
                [{"type": "greenhouse_directory", "url": "https://example.com/boards.csv"}],
                {}, None, diagnostics=data,
            )
        self.assertEqual((jobs, errors, read_board.call_count), ([], 1, 4))
        batch = data.pop("greenhouse_batch")
        self.assertEqual((batch["scheduled"], batch["deferred"]), (4, 1))
        self.assertEqual(data, {"boards_checked": 3, "boards_succeeded": 1, "boards_failed": 1,
                               "boards_unavailable": 1, "boards_skipped": 1, "invalid_records": 0,
                               "failed_sources": [{"source": "greenhouse/firm08", "reason": "HTTP 429"}]})

    def test_four_greenhouse_batches_cover_every_board_once(self):
        directory = "ats,slug,company_name\n" + "\n".join(
            f"greenhouse,firm{i:04d},Firm {i}" for i in range(5591)
        )
        batches = [list(ingest.greenhouse_boards(directory, index)) for index in range(1, 6)]
        self.assertEqual([len(batch) for batch in batches[:4]], [1398, 1398, 1398, 1397])
        self.assertEqual(len({board["board"] for batch in batches[:4] for board in batch}), 5591)
        self.assertEqual(batches[0], batches[4])

    def test_greenhouse_pacer_backs_off_after_rate_limit(self):
        with patch.object(ingest, "monotonic", return_value=100), \
                patch.dict(ingest.os.environ, {"GREENHOUSE_REQUESTS_PER_SECOND": "15"}):
            pace = ingest.GreenhousePacer(deadline=300)
            pace.reserve()
            self.assertAlmostEqual(pace.next_request, 100 + 1 / 15)
            pace.backoff(25)
            self.assertEqual((pace.next_request, pace.requests_per_second), (125, 6))
            pace.backoff(120)
            with self.assertRaises(ingest.GreenhouseDeferred):
                pace.reserve()

    def test_ashby_secondary_us_location_and_employment(self):
        feed = {"type": "ashby", "board": "example", "company": "Example", "followed": True}
        posting = {
            "title": "Bioinformatics Scientist I", "location": "Toronto, Canada",
            "secondaryLocations": [{"location": "Cambridge", "address": {
                "postalAddress": {"addressCountry": "US"}
            }}],
            "employmentType": "FullTime", "applyUrl": "https://example.com/apply",
        }
        with patch.object(ingest.requests, "get") as get:
            get.return_value.json.return_value = {"jobs": [posting, {**posting, "isListed": False}]}
            jobs, errors = ingest.ingest([feed], {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0].full_time_stated)
        self.assertIn("Cambridge, US", jobs[0].location)

    def test_greenhouse_missing_location_is_skipped_without_error(self):
        now = datetime.now(timezone.utc).isoformat()
        feed = {"type": "greenhouse", "board": "example", "company": "Example"}
        payload = {"jobs": [
            {
                "title": "Software Engineer I",
                "location": {"name": None},
                "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1",
                "content": "<p>Full-time role</p>",
                "first_published": now,
            },
            {
                "title": "Software Engineer I",
                "location": None,
                "absolute_url": "https://job-boards.greenhouse.io/example/jobs/2",
                "content": "<p>Full-time role</p>",
                "first_published": now,
            },
        ]}
        data = {}
        with patch.object(ingest.requests, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = payload
            jobs, errors = ingest.ingest([feed], {}, None, posting_days=30, diagnostics=data)
        self.assertEqual((jobs, errors, data["invalid_records"]), ([], 0, 0))

    def test_ml_data_science_may_june_2027_and_us_only_locations(self):
        for title in (
            "Applied Scientist I",
            "Machine Learning Scientist I",
            "Deep Learning Engineer I",
            "NLP Engineer I",
            "MLOps Engineer I",
            "Data Scientist I",
            "Computer Vision Engineer I",
        ):
            with self.subTest(title=title):
                job = self.job(title, "<p>Starting May/June 2027. Full-time.</p>", employment="FullTime")
                self.assertIsNotNone(job)
                self.assertTrue(job.target_year_stated)
        self.assertTrue(self.job("Software Engineer I", "<p>May/June 2027 start date</p>", employment="FullTime").target_year_stated)
        self.assertIsNone(self.job("Software Engineer I", "<p>May/June 2026 start date</p>", employment="FullTime"))

        for loc in ("Austin", "Mountain View", "Palo Alto", "San Jose", "Minneapolis",
                    "Denver", "Ontario, CA", "Berlin, NH", "Toronto, Canada; New York, NY"):
            with self.subTest(loc=loc):
                self.assertTrue(ingest.is_us_location(loc))
        for loc in ("Toronto, CA", "Berlin, DE", "Bangalore, IN", "Jakarta, ID", "London, UK"):
            with self.subTest(loc=loc):
                self.assertFalse(ingest.is_us_location(loc))

    def test_url_only_dedup_and_null_safe_adapters(self):
        base = {
            "title": "Software Engineer I",
            "company": "Acme",
            "location": "Austin, TX",
            "posted_at": "2027-01-01",
            "entry_level_full_time": True,
            "full_time_stated": True,
        }
        listings = [
            {**base, "url": "https://example.com/jobs/1"},
            {**base, "url": "https://example.com/jobs/2"},
        ]
        tracker, added = job_tracker.merge("", listings)
        self.assertEqual(added, 2)
        self.assertEqual(tracker.count("[Apply]("), 2)

        lv = {"type": "lever", "board": "ex", "company": "Ex"}
        lv_payload = [
            {"text": "Software Engineer I", "description": None, "lists": None,
             "categories": {"location": "Toronto, Canada", "allLocations": ["Austin, TX"], "commitment": "Full-time"},
             "applyUrl": "https://jobs.lever.co/ex/1"},
            {"text": "Software Engineer I", "description": None,
             "lists": [{"text": "Info", "content": None}], "categories": None,
             "applyUrl": "https://jobs.lever.co/ex/2"},
        ]
        with patch.object(ingest, "fetch", return_value=Mock(status_code=200, json=lambda: lv_payload)):
            jobs, errors = ingest.ingest([lv], {}, None)
        self.assertEqual((errors, [job.url for job in jobs]), (0, ["https://jobs.lever.co/ex/1"]))

    def test_2027_new_grad_and_salaried_roles_are_not_dropped(self):
        databricks = ingest.make_job(
            "AI FDE (Forward Deployed Engineer) - New Grad (2027)",
            "Databricks",
            "New York City, New York; San Francisco, California",
            "https://databricks.com/company/careers/open-positions/job?gh_jid=8975456002",
            "<p>You will graduate by Spring 2027 with a degree in CS.</p>",
            "2026-12-23T13:42:43-05:00",
            "",
        )
        self.assertIsNotNone(databricks)
        self.assertTrue(databricks.target_year_stated)
        self.assertFalse(databricks.full_time_stated)

        roblox = ingest.make_job(
            "[2027] Machine Learning Engineer, Early Career",
            "Roblox",
            "San Mateo, CA, United States",
            "https://careers.roblox.com/jobs/1",
            "<p>Build ML systems.</p>",
            "2026-12-15T00:00:00+00:00",
            "Salaried Employee",
        )
        self.assertIsNotNone(roblox)
        self.assertTrue(roblox.full_time_stated)
        self.assertTrue(roblox.target_year_stated)

        # Contract/intern/2026 roles must still be rejected even with New Grad in title.
        self.assertIsNone(ingest.make_job(
            "AI FDE - New Grad (2027)", "Databricks", "San Francisco, CA",
            "https://example.com/jobs/c", "<p>Employment type: Contract</p>", employment="",
        ))
        self.assertIsNone(ingest.make_job(
            "AI FDE - New Grad (2026)", "Databricks", "San Francisco, CA",
            "https://example.com/jobs/old", "", employment="",
        ))


if __name__ == "__main__":
    unittest.main()
