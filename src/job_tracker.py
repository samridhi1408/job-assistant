import argparse
import json
import re
import subprocess
import tempfile
from itertools import combinations
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

from common import ROOT, read, write
from ingest import canonical_url, digest, entry_level, posting_date

TRACKER = ROOT / "JOB_TRACKER.local.md"
HEADER = """# Job tracker

Open the links to apply manually. Change a job's checkbox from [ ] to [x] after
applying. Keep checked rows in this file to preserve your application history.

## Listings
"""
POSTED = re.compile(r"<!-- posted:([^>]+) -->")
FIELD_SEPARATOR = " · "
FIELD_SEPARATOR_ENTITY = " &#183; "
ENTRY_LEVEL_MARKER = "<!-- entry-level-full-time -->"
ARCHIVE_HEADING = "## Archived listings"
ROW = re.compile(r"^- \[([ xX])\] (.*?) · \[Apply\]\((https://[^ )]+)\) ")
IDENTITY = re.compile(r"<!-- job:([a-f0-9]{64}) url:([a-f0-9]{64}) -->")


def tracker_identities(current):
    pairs = IDENTITY.findall(current)
    return {job_id for job_id, _ in pairs}, {url_id for _, url_id in pairs}


def listing_identity(company, title, location, url):
    parts = (company, title, location)
    job_id = digest("|".join(" ".join(re.findall(r"\w+", part.lower())) for part in parts))
    return job_id, digest(canonical_url(url))


def listing_fields(label, url, job_id):
    # The first separator always follows the tracker-generated date label.
    _, _, description = label.partition(FIELD_SEPARATOR)
    parts = [
        re.sub(r"\\([\\*_{}\[\]()<>!#&])", r"\1",
               part.replace(FIELD_SEPARATOR_ENTITY, FIELD_SEPARATOR))
        for part in description.split(FIELD_SEPARATOR)
    ]
    if len(parts) == 3:
        return parts

    # Older rows also used the separator inside field values. The existing
    # listing identity lets us verify where those fields originally ended.
    for company_end, role_end in combinations(range(1, len(parts)), 2):
        fields = tuple(
            FIELD_SEPARATOR.join(group)
            for group in (parts[:company_end], parts[company_end:role_end], parts[role_end:])
        )
        if listing_identity(*fields, url)[0] == job_id:
            return fields
    raise ValueError("Could not determine the company, role, and location")


def active_row(line):
    identity = IDENTITY.search(line)
    match = ROW.match(line)
    if not identity or not match:
        return False
    note = line[identity.end():]
    verified = ENTRY_LEVEL_MARKER in note
    if not verified and not re.search(r"(?: — | · )Full-time(?: · |$)", note):
        return False
    try:
        title = listing_fields(match[2], match[3], identity[1])[1]
    except ValueError:
        return False
    return entry_level(title, source_entry_level=verified)


def tracker_sections(current):
    prefix, heading, body = (current or HEADER).partition("## Listings\n")
    if not heading:
        raise ValueError("Tracker heading is missing")
    active, archive = [], []
    archived = False
    for line in body.splitlines():
        if line == ARCHIVE_HEADING:
            archived = True
            continue
        if not line.strip():
            continue
        if archived or (IDENTITY.search(line) and not active_row(line)):
            archive.append(line)
        else:
            active.append(line)
    return prefix + heading, active, archive


def select_untracked(jobs, current, since):
    cutoff = posting_date(since)
    if since and cutoff is None:
        raise ValueError("Job tracker cutoff must be a posting timestamp")
    _, active, _ = tracker_sections(current)
    known_jobs, known_urls = tracker_identities("\n".join(active))
    selected = []
    for job in jobs:
        if cutoff and (not job.posted_at or job.posted_at <= cutoff):
            continue
        job_id, url_id = listing_identity(job.company, job.title, job.location, job.url)
        if url_id not in known_urls:
            selected.append(job)
            known_jobs.add(job_id)
            known_urls.add(url_id)
    return selected


def merge(current, listings):
    prefix, lines, archive = tracker_sections(current)
    new_jobs, new_urls = tracker_identities("\n".join(lines))
    archive_by_job, archive_by_url = {}, {}
    for line in archive:
        if match := IDENTITY.search(line):
            archive_by_job[match[1]] = line
            archive_by_url[match[2]] = line

    promoted = set()
    added = 0
    for listing in listings:
        url = canonical_url(listing["url"])
        fields = ("company", "title", "location")
        parts = [" ".join(str(listing[key]).split()) for key in fields]
        job_id, url_id = listing_identity(*parts, url)
        if url_id in new_urls:
            continue
        eligible = bool(
            (listing.get("entry_level_full_time") or listing.get("full_time_stated")) and
            entry_level(listing["title"], source_entry_level=bool(listing.get("entry_level_full_time")))
        )
        previous = archive_by_url.get(url_id) or archive_by_job.get(job_id)
        checked = " "
        if previous:
            if not eligible or previous in promoted:
                continue
            # Promote the same record in place, retaining its original notes.
            if IDENTITY.search(previous).groups() == (job_id, url_id):
                promoted_line = previous.replace(" · Verify full-time", " · Full-time", 1)
                lines.append(promoted_line + " " + ENTRY_LEVEL_MARKER)
                promoted.add(previous)
                new_jobs.add(job_id)
                new_urls.add(url_id)
                continue
            # A posting can change its title or URL. Preserve the historical
            # row and use the new verified listing for the active view.
            if previous.startswith(("- [x]", "- [X]")):
                checked = "x"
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
        marker = " " + ENTRY_LEVEL_MARKER if eligible else ""
        line = (f"- [{checked}] {display_date} · {label} · [Apply]({target}) "
                f"<!-- job:{job_id} url:{url_id} -->{date_marker}{note}{marker}")
        (lines if eligible else archive).append(line)
        new_jobs.add(job_id)
        new_urls.add(url_id)
        added += 1

    archive = [line for line in archive if line not in promoted]
    for section in (lines, archive):
        section.sort(key=lambda line: match[1] if (match := POSTED.search(line)) else "", reverse=True)
    updated = prefix + "\n" + "\n".join(lines) + "\n"
    if archive:
        updated += "\n" + ARCHIVE_HEADING + "\n\n" + "\n".join(archive) + "\n"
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
                push = git("push", "origin", f"HEAD:{ref}", cwd=worktree, check=False)
                if push.returncode == 0:
                    return added
                last_error = (push.stderr or push.stdout).strip()
            finally:
                git("worktree", "remove", "--force", str(worktree))
    detail = f": {last_error}" if last_error else ""
    raise RuntimeError(f"Could not update the job tracker branch after three attempts{detail}")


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
