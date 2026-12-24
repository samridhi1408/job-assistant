# AGENTS.md — 2027 full-time Job Assistant

## Mission
Discover new U.S. entry-level full-time software engineering, biotech, biopharma, healthtech, bioinformatics, and other dry-lab roles for 2027, tailor a base resume using the exported skill, **pre-fill application forms without submitting**, verify outputs, and notify the user for manual review and submission.

## Non-Negotiable Safety Rules
- **NEVER click Submit, Apply Now (final step), or e-sign.** Stop at the pre-submit review state and capture a screenshot + application URL.
- **Zero fabricated facts.** Every claim, metric, tech stack item, or coursework entry in a tailored resume must exist in `data/master_facts.json` or `resume/base_resume.*`.
- **Secrets hygiene.** Never log tokens, cookies, personal phone/SSN, or raw auth headers.

## Architecture & Roles
1. **Ingestor (Deterministic, 0 LLM tokens)**
   - Fetch ATS/board feeds (Greenhouse, Lever, Ashby, curated full-time new-grad feeds and RSS).
   - Filter: U.S. locations, entry-level seniority, verified full-time employment and targeted role families. Reject internships, other temporary work, and senior or mid-level roles.
   - Deduplicate by canonical `apply_url` + `job_hash` against `state/seen_jobs.sqlite` (or JSON).
2. **Orchestrator**
   - Enforce per-run caps: `MAX_NEW_JOBS_PER_RUN=5`, `MAX_LLM_CALLS_PER_RUN=15`, `RUN_TIMEOUT_SEC=420`.
   - Route jobs in priority order (followed employers, explicit 2027 signals, then verified full-time status).
3. **Tailor Worker**
   - Load `skills/resume_tailor_skill.md` (exported from ChatGPT) + `resume/base_resume.md`.
   - Output **patch operations only** (JSON diff of bullet replacements/reordering), never full-file rewrites when avoidable.
4. **Form-Filler Worker**
   - Use deterministic field mapping (`config/profile.json`) first.
   - Upload generated resume artifact (`artifacts/<job_id>/resume.pdf`).
   - Only invoke LLM for novel open-ended questions (max 250 chars per answer unless specified).
5. **Verifier (Deterministic + Lightweight Audit)**
   - Validate JSON schema, dates, sponsorship/work-auth consistency, and fact-grounding against `data/master_facts.json`.
   - Confirm draft state (`draft_ready: true`, `submitted: false`).
   - Emit notification payload (job title, company, portal URL, diff summary, artifact path, screenshot).

## Token & Cost Controls
- **Prompt caching:** Keep system instructions, `skills/resume_tailor_skill.md`, and `data/master_facts.json` static at the prefix.
- **Pre-filtering:** Run keyword/eligibility/dedup checks *before* any LLM call.
- **Model routing:** Use a fast/cheap model for classification & screening answers; reserve stronger reasoning only for resume bullet diffs if needed.
- **Compact context:** Pass only the extracted `requirements` and `responsibilities` sections of the JD (strip nav/footer/boilerplate).
- **Idempotency:** Skip any `job_id` already in `status in {draft_ready, skipped, reviewed, submitted}`.

## Repo Layout
- `AGENTS.md`
- `skills/resume_tailor_skill.md`
- `resume/base_resume.md` (synced from Google Docs via export script/artifact)
- `data/master_facts.json`
- `config/profile.json`
- `src/ingest.py`, `src/tailor.py`, `src/form_fill.py`, `src/verify.py`, `src/notify.py`
- `state/seen_jobs.json` (committed by workflow or stored in Actions cache/artifact)
- `.github/workflows/job-assistant.yml`
