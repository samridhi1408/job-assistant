import argparse
import json
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

from common import ROOT, read, write
from ingest import canonical_url, digest, posting_date

TRACKER = ROOT / "JOB_TRACKER.local.md"
HEADER = """# Job tracker

Open the links to apply manually. Change a job's checkbox from [ ] to [x] after
applying. Keep checked rows in this file to preserve your application history.

## Listings
"""
POSTED = re.compile(r"<!-- posted:([^>]+) -->")
FIELD_SEPARATOR = " · "
FIELD_SEPARATOR_ENTITY = " &#183; "
IDENTITY = re.compile(r"<!-- job:([a-f0-9]{64}) url:([a-f0-9]{64}) -->")


def tracker_identities(current):
    pairs = IDENTITY.findall(current)
    return {job_id for job_id, _ in pairs}, {url_id for _, url_id in pairs}


def listing_identity(company, title, location, url):
    parts = (company, title, location)
    job_id = digest("|".join(" ".join(re.findall(r"\w+", part.lower())) for part in parts))
    return job_id, digest(canonical_url(url))


def select_untracked(jobs, current, since):
    cutoff = posting_date(since)
    if since and cutoff is None:
        raise ValueError("Job tracker cutoff must be a posting timestamp")
    known_jobs, known_urls = tracker_identities(current)
    selected = []
    for job in jobs:
        if cutoff and (not job.posted_at or job.posted_at <= cutoff):
            continue
        job_id, url_id = listing_identity(job.company, job.title, job.location, job.url)
        if job_id not in known_jobs and url_id not in known_urls:
            selected.append(job)
            known_jobs.add(job_id)
            known_urls.add(url_id)
    return selected


def merge(current, listings):
    known_jobs, known_urls = tracker_identities(current)

    lines = []
    for listing in listings:
        url = canonical_url(listing["url"])
        fields = ("company", "title", "location")
        parts = [" ".join(listing[key].split()) for key in fields]
        job_id, url_id = listing_identity(*parts, url)
        if job_id in known_jobs or url_id in known_urls:
            continue
        escaped = [
            re.sub(r'([\\*_{}\[\]()<>!#&])', r'\\\1', part)
            .replace(FIELD_SEPARATOR, FIELD_SEPARATOR_ENTITY)
            for part in parts
        ]
        label = FIELD_SEPARATOR.join(escaped)
        target = quote(url, safe=":/?=&%+@,;~-")
        posted = posting_date(listing.get("posted_at"))
        display_date = posted[:10] if posted else "Posting date unavailable"
        date_marker = f" <!-- posted:{posted} -->" if posted else ""
        details = []
        if "target_year_stated" in listing:
            details.append("2027 stated" if listing["target_year_stated"] else "Start year unstated")
        if "full_time_stated" in listing:
            details.append("Full-time" if listing["full_time_stated"] else "Verify full-time")
        if listing.get("followed"):
            details.append("Followed company")
        note = " — " + " · ".join(details) if details else ""
        lines.append(f"- [ ] {display_date} · {label} · [Apply]({target}) "
                     f"<!-- job:{job_id} url:{url_id} -->{date_marker}{note}")
        known_jobs.add(job_id)
        known_urls.add(url_id)

    current = current or HEADER
    if not lines:
        return current, 0
    prefix, heading, previous = current.partition("## Listings\n")
    if not heading:
        raise ValueError("Tracker heading is missing")
    rows = previous.strip("\n").splitlines() if previous.strip("\n") else []
    added = len(lines)
    lines.extend(rows)
    lines.sort(key=lambda line: match[1] if (match := POSTED.search(line)) else "", reverse=True)
    updated = prefix + heading + "\n" + "\n".join(lines) + "\n"
    return updated, added


def load_listings(path):
    if path.suffix.lower() == ".zip":
        with ZipFile(path) as archive:
            with archive.open("matched-jobs.json") as stream:
                listings = json.load(stream)
    else:
        listings = read(path)
    if not isinstance(listings, list):
        raise ValueError("Expected a matched-jobs JSON list")
    return listings


def git(*args, cwd=ROOT, check=True, input=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          check=check, input=input, timeout=45)


def publish(listings):
    ref = "refs/heads/job-tracker"
    for _ in range(3):
        remote = git("ls-remote", "--exit-code", "origin", ref, check=False)
        if remote.returncode == 0:
            git("fetch", "--no-tags", "origin", ref)
            base = "FETCH_HEAD"
        elif remote.returncode == 2:
            tree = git("mktree", input="").stdout.strip()
            base = git("commit-tree", tree, "-m", "Initialize job tracker history").stdout.strip()
        else:
            raise RuntimeError("Could not read the job tracker branch")

        with tempfile.TemporaryDirectory(prefix="job-tracker-") as temporary:
            worktree = Path(temporary) / "branch"
            git("worktree", "add", "--detach", str(worktree), base)
            try:
                path = worktree / "JOB_TRACKER.md"
                current = path.read_text(encoding="utf-8") if path.exists() else ""
                updated, added = merge(current, listings)
                if updated == current:
                    return 0
                write(path, updated)
                git("add", path.name, cwd=worktree)
                git("commit", "-m", "Update application checklist", cwd=worktree)
                if git("push", "origin", f"HEAD:{ref}", cwd=worktree, check=False).returncode == 0:
                    return added
            finally:
                git("worktree", "remove", "--force", str(worktree))
    raise RuntimeError("Could not update the job tracker branch after three attempts")


def main():
    parser = argparse.ArgumentParser(description="Import application links into your local checklist")
    parser.add_argument("reports", type=Path, nargs="+", help="matched-jobs ZIP or extracted JSON")
    parser.add_argument("--publish", action="store_true", help="Update the job-tracker branch")
    args = parser.parse_args()
    listings = [item for report in args.reports for item in load_listings(report)]
    if args.publish:
        print(f"Added {publish(listings)} new links to the GitHub tracker")
        return
    current = TRACKER.read_text(encoding="utf-8") if TRACKER.exists() else ""
    updated, added = merge(current, listings)
    if updated != current:
        write(TRACKER, updated)
    print(f"Added {added} new links to {TRACKER.name}")


if __name__ == "__main__":
    main()
