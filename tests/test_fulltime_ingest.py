import unittest
from unittest.mock import patch

import ingest
import job_tracker


class FullTimeIngestTests(unittest.TestCase):
    def job(self, title, markup="", **options):
        return ingest.make_job(title, "Example", "Boston, MA",
                               "https://example.com/jobs/123", markup, **options)

    def test_dry_lab_and_healthtech_roles(self):
        for title in ("Bioinformatician", "Computational Biologist", "Biostatistician",
                      "Clinical Data Scientist", "Statistical Programmer", "Pharmacometrician"):
            with self.subTest(title=title):
                job = self.job(title, employment="FullTime")
                self.assertEqual(job.role, "Life sciences / healthtech")
                self.assertTrue(job.full_time_stated)
        healthtech = self.job("Backend Engineer", domain="healthtech")
        self.assertEqual(healthtech.role, "Life sciences / healthtech")
        dry_lab = self.job("Scientist I", "Biopharma role focused on statistical modeling.")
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
        official = self.job("Software Engineer", "<p>Start date: July 2027</p>", employment="FullTime")
        self.assertTrue(official.target_year_stated)
        self.assertTrue(official.full_time_stated)
        self.assertIsNone(self.job("Software Engineer — New Grad 2028"))
        self.assertIsNone(self.job("Bioinformatics Scientist", "<p>Class of 2026 only</p>"))
        rolling = self.job("Bioinformatics Scientist", "Established in 2026.")
        self.assertFalse(rolling.target_year_stated)
        self.assertFalse(rolling.full_time_stated)
        range_job = self.job("Bioinformatics Scientist", "<p>Class of 2026 or 2027</p>")
        self.assertTrue(range_job.target_year_stated)

    def test_followed_board_wins_duplicate_and_reports_unknowns(self):
        feeds = [
            {"type": "curated", "url": "https://example.com/feed"},
            {"type": "curated", "url": "https://example.com/followed", "followed": True},
        ]
        records = [("Software Engineer", "Example", "Boston, MA",
                    "https://example.com/jobs/123", "", None)]
        with patch.object(ingest, "records", return_value=records):
            jobs, errors = ingest.ingest(feeds, {}, None)
        self.assertEqual(errors, 0)
        self.assertEqual(len(jobs), 1)
        self.assertTrue(jobs[0].followed)
        self.assertEqual(job_tracker.select_untracked(jobs, "", None), jobs)
        self.assertEqual(job_tracker.select_untracked(jobs, "", "2026-12-01"), [])

    def test_ashby_secondary_us_location_and_employment(self):
        feed = {"type": "ashby", "board": "example", "company": "Example", "followed": True}
        posting = {
            "title": "Bioinformatics Scientist", "location": "Toronto, Canada",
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


if __name__ == "__main__":
    unittest.main()
