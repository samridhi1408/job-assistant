# 2027 full-time job assistant

Requires Python 3.11+ on Linux or macOS. Install with `python -m pip install -r requirements.txt` and `python -m playwright install chromium`.

1. The tracker looks for U.S. entry-level full-time software engineering, biotech, biopharma, healthtech, bioinformatics, computational biology, biostatistics, and related dry-lab roles. It requires an entry-level title, curated early-career signal, or an experience requirement of up to two years, plus evidence of full-time employment. It rejects internships, staff, senior and mid-level titles, other non-permanent roles, and postings explicitly limited to a different cohort. Listings without a stated start year are marked for review.
2. The default sources include the [2027 new-grad software feed](https://github.com/ApplyGuy/2027-New-Grad-Jobs), direct life sciences and healthtech boards, and four rotating batches of [Greenhouse boards](https://github.com/storesignalhq/ats-job-boards). The new-grad feed uses the employer's listing link. Tamarind Bio and Valthos are prioritized as followed employers. LinkedIn is used to seed employer selection; the workflow reads public employer boards and does not access LinkedIn. Add a verified board to `config/feeds.json` or the `JOB_ASSISTANT_FEEDS_JSON` repository variable. ATS entries use `type` (`greenhouse`, `lever`, or `ashby`), `board`, and `company`. Optional `domain` identifies a biotech, biopharma, or healthtech board, and `followed: true` prioritizes a board. RSS entries use `type: rss` and `url`, with optional company and location defaults. Curated JSON entries use `type: curated` and a URL serving an array of title, company, location, apply_url, and optional description, employment_type, and posted_at fields. Set `us_remote: true` only when the source restricts unspecified remote locations to the U.S.
3. Put your resume in `resume/base_resume.local.md` or set `GOOGLE_DOC_ID` and supply either `GOOGLE_SERVICE_ACCOUNT_JSON` / `GOOGLE_APPLICATION_CREDENTIALS` or `GOOGLE_OAUTH_TOKEN_JSON` / `GOOGLE_OAUTH_TOKEN_FILE`. Grant the credential access to the document and enable the Drive API. Run `python src/sync_docs.py` for a standalone Markdown pull. Its default destination is `resume/base_resume.md`, so review changes before committing. Actions can use the `LOCAL_BASE_RESUME` secret as a fallback. An optional `resume/life_sciences_resume.local.md` (or the `LIFE_SCIENCES_BASE_RESUME` secret) supplies the base for life sciences and healthtech roles.
4. Add reviewed replacements in `data/master_facts.local.json` or `MASTER_FACTS_JSON`. Each item in `resume_bullets` has an `id`, a verbatim original bullet body under `replaces`, and a verbatim approved alternative for the same entry under `text`. Put the exported skill in `skills/resume_tailor_skill.local.md` or `RESUME_TAILOR_SKILL`. Without an OpenAI key or usable JD sections, the base resume is used as-is.
5. Add `config/profile.local.json` or `JOB_PROFILE_JSON` with `fields` mapping profile keys to strings and `portals` keyed by HTTPS hostname. Each portal entry has a `form` CSS selector, a `resume` file-input selector, and `fields` mapping profile keys to form-relative selectors. Use ISO dates for keys ending in `_date` and yes/no for `work_authorized_us`, `requires_sponsorship_now`, and `requires_sponsorship_future`. Unknown questions are left for manual review.

Run `DRY_RUN_SUBMIT=true python src/orchestrator.py`. Use `--ingest-only` for an eligibility count, `--links-only` to save all new matching application links without loading a resume, or `--no-sync` for a local resume. Set `NOTIFY_WEBHOOK_URL` to an HTTPS endpoint that accepts the JSON summary. No posting is submitted. Playwright fills the offline copy of a mapped HTML form and saves a screenshot with the application URL in draft metadata. Portals requiring JavaScript, login, redirects, or intermediate steps are handled manually. Review the generated PDF and re-enter or upload the draft in the live portal.

Actions runs on the default branch every 15 minutes and supports manual dispatch. Open the run summary for clickable application URLs and download `matched-jobs` for the full list. The workflow uses links-only mode when no resume secrets or Google Doc are configured. Resume and screenshot artifacts are uploaded on private repositories only. Configure repository variables and secrets using the names in the workflow. Deduplication uses local JSON or the Actions cache. If the cache is evicted, listings can reappear. To retry a manually skipped listing after configuring its portal, remove its hash entry from local state or reset the Actions cache.

Run the fixture suite with `PYTHONPATH=src python -m unittest discover -s tests -v` after installing Chromium.

On the private repository, the workflow updates the [GitHub job tracker](https://github.com/samridhi1408/job-assistant/blob/job-tracker/JOB_TRACKER.md). Edit that file on the `job-tracker` branch and change a job’s checkbox from `[ ]` to `[x]` when you apply. Keep the row in place for future deduplication.

For a local record of manual applications, download the `matched-jobs`
artifact from an Actions run and import it locally:

```sh
python src/job_tracker.py ~/Downloads/matched-jobs.zip
```

The importer also accepts extracted `matched-jobs.json` files and multiple
reports in one command. In `JOB_TRACKER.local.md`, change a job's checkbox from
`[ ]` to `[x]` after applying. Keep checked rows in the file so future imports
retain their status. The checklist is excluded from Git.

The Actions summary, matched-jobs download, and checklist sort by posting date, newest first. New listings need a known posting date from the previous 30 days. Change the window with the `JOB_MAX_AGE_DAYS` Actions variable (1–365). Past listings that no longer qualify move into Archived listings with their application history. The checklist retains existing checkboxes. The optional Actions repository variable `JOB_TRACKER_SINCE` accepts an ISO timestamp or date. When set, the tracker admits only listings with a known posting date after that cutoff. The cutoff supplements the rolling posting window. Existing application history stays in the tracker.

Transient feed failures retry with exponential backoff. If a server requests a longer wait, the current scan defers that request. ATS descriptions are checked for role, employment type, experience, and 2027 cohort signals. The curated feed also checks available first-party Greenhouse descriptions and structured details from supported public ATS pages. Up to 12 detail requests are attempted per scan; records without a readable description are skipped.

## Always-on fallback scheduler

Deploy `samridhi-job-assistant-2027-cron` as a separate Worker after the 2027 workflow is on `main`. It checks GitHub at :12, :27, :42, and :57 UTC.
It dispatches the same workflow when no run has been recorded for that
15-minute slot. Dispatches appear as `workflow_dispatch` in GitHub Actions.

The Worker targets `samridhi1408/job-assistant` via `GITHUB_REPOSITORY` in `scheduler/wrangler.toml`. Create a fine-grained GitHub token limited to this repository with **Actions:
Read and write**. Use a terminal signed in to Cloudflare and, from the project
root, run:

```sh
cd scheduler
npx wrangler login
npx wrangler deploy
npx wrangler secret put GITHUB_WORKFLOW_TOKEN
```

Paste the token only when Wrangler prompts for the secret. Check the Worker's
Cron Events or Logs and GitHub Actions after the next slot.

## Google Sheets

To mirror jobs into Google Sheets, enable the Google Sheets API for a Google
Cloud service account and share your spreadsheet with the service account's
email as an Editor. Use a tab named `Jobs` with the header
`Posted, Company, Role, Location, Apply URL, Status, Notes` in cells A1:G1,
or leave that tab blank for the sync to add the header. In the private GitHub
repository's Actions settings, add `JOB_SHEET_ID` as a repository variable
and the service-account JSON as the `GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON`
repository secret. The spreadsheet ID is between `/d/` and `/edit` in the URL.

Each workflow run syncs eligible jobs, orders the sheet by posting date and applies table formatting. Column H is reserved for Eligibility. Archived records are hidden by its filter and can be viewed by clearing that filter. Existing URLs are skipped, including on retries. Edit Status and Notes directly in the sheet; their values are preserved. The sync uses the GitHub checkbox only for a newly imported row.

Four consecutive 15-minute runs cover the Greenhouse directory when boards respond within the scan budget. The batch starts at up to 15 Greenhouse requests per second. It honors the server's retry delay and drops to six per second after HTTP 429. Set the Actions variable `GREENHOUSE_REQUESTS_PER_SECOND` to a lower starting cap if needed. The run summary shows each batch's results and names failed sources.
