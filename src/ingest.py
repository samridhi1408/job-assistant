import csv
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os
from html import unescape
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from defusedxml import ElementTree

ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
}
GREENHOUSE_BATCH_SIZE = 64
US_CITIES = re.compile(
    r"\b(?:NYC|New York City|New York|San Francisco|Bay Area|Seattle|Chicago|Boston|"
    r"Pittsburgh|San Diego|Los Angeles|Salt Lake City|Raleigh|Mountain View|"
    r"Philadelphia|Houston|Dallas|Atlanta|Baltimore)\b|^SF$", re.I
)
TRACKING = {"source", "ref", "referrer", "gh_src", "lever-source", "fbclid", "gclid"}
STATES = (
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|"
    "Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|"
    "Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|"
    "New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|"
    "Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|"
    "Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming"
)
STATE_CODES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV "
    "NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).replace(" ", "|")
US = re.compile(r"\b(?:United States|USA|U\.S|US|Washington,?\s*D\.?C)\b", re.I)
US_STATE = re.compile(rf"(?:,\s*|\s-\s)(?:(?i:{STATES})|{STATE_CODES})\b")
TARGET_YEAR = "2027"
NON_PERMANENT = re.compile(
    r"\b(?:internships?|interns?|co[- ]?op|part[- ]?time|temporar(?:y|ily)|seasonal|"
    r"contract(?:or|[- ]to[- ]hire)?|post[- ]?doc(?:toral)?|fellowship|returnship|volunteer)\b"
    r"|\bfixed[- ]term\b", re.I
)
FULL_TIME = re.compile(r"\b(?:full[- ]?time|permanent|regular)\b", re.I)
EMPLOYMENT_LABEL = re.compile(r"^(?:employment|job|position) type\s*:\s*(.+)$", re.I)
EARLY_CAREER = (
    r"(?:new (?:college )?grad(?:uate)?s?|(?:university|college|recent) grad(?:uate)?s?|"
    r"early[- ]career|entry[- ]level|campus hire|graduate (?:program|programme))"
)
ENTRY_TITLE = re.compile(
    rf"\b(?:{EARLY_CAREER}|junior|jr\.?|associate|trainee)\b|"
    r"\b(?:engineer|scientist|developer|analyst|programmer|biologist|bioinformatician|"
    r"specialist|researcher|biostatistician|pharmacometrician|informaticist)\s*[-,:]?\s*(?:I|1)\b", re.I
)
SENIOR_TITLE = re.compile(
    r"\b(?:senior|sr\.?|staff|principal|lead|manager|director|head|chief|architect|"
    r"distinguished|founding|vp|vice president|expert)\b|"
    r"\b(?:engineer|scientist|developer|analyst|programmer|biologist|bioinformatician|"
    r"specialist|researcher|associate|biostatistician|pharmacometrician|informaticist)\s*[-,:]?\s*(?:II|III|IV|V|VI|[2-9]|[1-9]\d)\b", re.I
)
EXPERIENCE = re.compile(
    r"\b(\d{1,2})(?:\s*(?:[-–—]|to)\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)"
    r"(?:\s+of)?(?:\s+(?:relevant|professional|industry|work|related|practical|"
    r"hands[- ]on|postgraduate|research))*\s+experience\b", re.I
)
FULL_TIME_STATEMENT = re.compile(
    r"^(?:full[- ]?time|permanent|regular)(?:\s+employment)?[.!]?$|"
    r"\b(?:this (?:is|role is|position is)|(?:role|position|employment) is)"
    r"\s+(?:a |an )?full[- ]?time\b", re.I
)
YEAR_CONTEXT = (
    rf"(?:class of|graduat(?:e|ion|ing)(?:\s+(?:in|by))?|{EARLY_CAREER}|"
    r"start(?:s|ing)?(?:\s+(?:in|on|date|by))?)"
)
SEASON_OR_MONTH = (
    r"(?:spring|summer|fall|autumn|winter|jan\w*|feb\w*|mar\w*|apr\w*|may|"
    r"jun\w*|jul\w*|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*)"
)
COHORT = re.compile(
    rf"\b{YEAR_CONTEXT}\s*[-–:/,(]*\s*(?:{SEASON_OR_MONTH}\s+)?(20\d{{2}})"
    rf"(?:\s*(?:[-–/]|to|or|and)\s*(20\d{{2}}))?\b|"
    rf"\b(20\d{{2}})\s*[-–:]?\s*(?:{SEASON_OR_MONTH}\s+)?{YEAR_CONTEXT}\b", re.I
)
SOFTWARE = re.compile(
    r"\b(?:software (?:engineer\w*|developer|development)|SWE|"
    r"(?:backend|back[- ]end|frontend|front[- ]end|full[- ]stack|platform|infrastructure|"
    r"site reliability|cloud|AI|ML|machine learning|data|research|forward deployed|"
    r"security|integration) (?:software )?engineer\w*|"
    r"(?:backend|frontend|full[- ]stack|fullstack|application|web) developer|"
    r"DevOps engineer|data scientis\w*|member of technical staff)\b", re.I
)
DRY_LAB = re.compile(
    r"\b(?:bio[- ]?informatic\w*|chem(?:o)?informatic\w*|pharmacometric\w*|"
    r"computational (?:biolog\w*|chem\w*|genom\w*|scientist|research|medicine)|"
    r"biostatistic\w*|statistical programm\w*|"
    r"(?:clinical|biomedical|health(?:care)?|medical|research|genom\w*|omics|scientific) "
    r"(?:data|informatics|analyst|software|computing)|"
    r"clinical (?:science|scientist)|(?:clinical|pharmaco) epidemiolog\w*|"
    r"real[- ]world evidence|health economics|quantitative systems pharmacology|"
    r"dry[- ]lab|(?:genomics|omics) (?:analyst|scientist)|scientific programmer)\b", re.I
)
DOMAIN = re.compile(
    r"\b(?:biotech\w*|biopharma\w*|pharma\w*|health[- ]?tech|health[- ]?care|"
    r"life sciences|clinical (?:trials?|data)|drug discovery|genomics|diagnostics|"
    r"medical (?:devices?|data)|digital health)\b", re.I
)
RELATED_TITLE = re.compile(
    r"\b(?:scientist|research (?:associate|analyst|engineer)|data analyst|"
    r"analytics engineer|analyst,? (?:data|informatics)|programmer|modeling|"
    r"health informatics|informatics specialist|data integration)\b", re.I
)
COMPUTATIONAL_WORK = re.compile(
    r"\b(?:bioinformatics|computational biology|statistical (?:analysis|modeling|programming)|"
    r"data (?:analysis|science|engineering|pipelines?|integration)|"
    r"machine learning|health informatics|scientific computing|quantitative modeling)\b", re.I
)
WET_LAB = re.compile(
    r"\b(?:wet[- ]lab|bench scientist|maintain cell cultures|perform (?:assays|cell culture)|"
    r"conduct (?:wet[- ]lab|in vitro) experiments)\b", re.I
)
SECTION = re.compile(
    r"^(?:responsibilities|requirements|qualifications|what you(?:'ll| will) (?:do|bring)|"
    r"what we(?:'re| are) looking for|(?:minimum|preferred|basic|required) qualifications|"
    r"about (?:the role|you)|your (?:role|impact))\s*[:.]?$", re.I
)
BOILERPLATE = re.compile(
    r"^(?:equal (?:employment )?opportunity|accommodations?|privacy(?: policy| notice)?|"
    r"benefits|compensation|about (?:us|the company)|apply now|job alerts?|"
    r"we are an equal opportunity|all qualified applicants)\b", re.I
)


@dataclass(frozen=True)
class Job:
    title: str
    company: str
    location: str
    url: str
    description: str
    job_hash: str
    url_hash: str
    posted_at: str | None = None
    role: str = "Software engineering"
    target_year_stated: bool = False
    full_time_stated: bool = False
    followed: bool = False


def canonical_url(value):
    url = urlsplit(value.strip())
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("Application URL must be HTTPS")
    if url.port not in (443, None):
        raise ValueError("Nonstandard application URL port")
    query = sorted((k, v) for k, v in parse_qsl(url.query) if
                   not k.lower().startswith("utm_") and k.lower() not in TRACKING)
    host = url.hostname.lower()
    if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
        host = "job-boards.greenhouse.io"
    return urlunsplit(("https", host, url.path.rstrip("/") or "/", urlencode(query), ""))


def lines(markup):
    soup = BeautifulSoup(unescape(markup) if "&lt;" in markup and "<" not in markup
                         else markup, "html.parser")
    for element in soup.select("nav, footer, header, script, style, button"):
        element.decompose()
    for element in soup.select("p, li, div, br, h1, h2, h3, h4, h5, h6"):
        element.insert_after("\n")
    return [" ".join(line.split()) for line in soup.get_text().splitlines() if line.strip()]


def compact(description_lines):
    selected = []
    active = False
    for line in description_lines:
        if SECTION.fullmatch(line):
            active = True
        elif BOILERPLATE.match(line):
            active = False
        elif active:
            selected.append(line)
    return "\n".join(selected)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def posting_date(value):
    if not value or not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            timestamp = value / 1000 if value > 100_000_000_000 else value
            date = datetime.fromtimestamp(timestamp, timezone.utc)
        else:
            try:
                date = datetime.fromisoformat(value)
            except ValueError:
                date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def role_family(title, context, domain):
    if DRY_LAB.search(title):
        return "Life sciences / healthtech"
    if SOFTWARE.search(title):
        return "Life sciences / healthtech" if DOMAIN.search(domain) else "Software engineering"
    if (RELATED_TITLE.search(title) and DOMAIN.search(domain + " " + context)
            and COMPUTATIONAL_WORK.search(context) and not WET_LAB.search(context)):
        return "Life sciences / healthtech"
    return None


def entry_level(title, description_lines=(), source_entry_level=False):
    if NON_PERMANENT.search(title) or SENIOR_TITLE.search(title):
        return False
    experience = []
    preferred_section = False
    for line in description_lines:
        if re.match(r"^(?:preferred|nice to have|bonus)(?: qualifications?| skills?| experience)?[:.]?$", line, re.I):
            preferred_section = True
        elif SECTION.fullmatch(line):
            preferred_section = False
        if preferred_section or re.search(r"\b(?:preferred|a plus|nice to have|bonus)\b", line, re.I):
            continue
        experience.extend(int(match[1]) for match in EXPERIENCE.finditer(line))
    if experience and max(experience) > 2:
        return False
    return bool(ENTRY_TITLE.search(title) or source_entry_level or experience
                or any(re.search(r"\b(?:new grads? (?:are )?welcome|no experience required|"
                                 r"recent graduates? (?:are )?encouraged)\b", line, re.I)
                       for line in description_lines))


def make_job(title, company, location, url, markup, posted_at=None, employment="", source_entry_level=False, *,
             us_remote=False, season="", domain="", followed=False, full_time_feed=False):
    employment = str(employment or "").strip()
    if (NON_PERMANENT.search(title) or NON_PERMANENT.search(employment)
            or employment.lower() in {"parttime", "internship", "fixedterm", "fixed-term"}):
        return None
    if not (US.search(location) or US_STATE.search(location) or any(
            US_CITIES.search(item.strip()) for item in location.split(";")) or
            (us_remote and location.strip().lower() in {"remote", "remote - us"})):
        return None

    if not any(pattern.search(title) for pattern in (DRY_LAB, SOFTWARE, RELATED_TITLE)):
        return None
    description_lines = lines(markup or "")
    context = "\n".join(description_lines)
    role = role_family(title, context, domain)
    if role is None or not entry_level(title, description_lines, source_entry_level):
        return None

    labeled_employment = [match[1] for line in description_lines
                          if (match := EMPLOYMENT_LABEL.match(line))]
    for index, line in enumerate(description_lines[:-1]):
        if re.fullmatch(r"(?:employment|job|position) type:?|employment", line, re.I):
            labeled_employment.append(description_lines[index + 1])
    if any(NON_PERMANENT.search(value) for value in labeled_employment):
        return None
    full_time = bool(full_time_feed or any(FULL_TIME.search(value) for value in
                                         [employment, title, *labeled_employment])
                     or any(FULL_TIME_STATEMENT.search(line) for line in description_lines))
    if not full_time:
        return None
    # The current year in a copyright notice or a past milestone is not a start date.
    title_years = set(re.findall(r"\b20[2-3]\d\b", title))
    cohort_years = title_years or {year for match in COHORT.findall(context) for year in match if year}
    if cohort_years and TARGET_YEAR not in cohort_years:
        return None
    target_year = TARGET_YEAR in cohort_years or bool(re.search(r"\b2027\b", season))
    url = canonical_url(url)
    identity = "|".join(
        " ".join(re.findall(r"\w+", value.lower()))
        for value in (company, title, location)
    )
    return Job(title, company, location, url, compact(description_lines),
               digest(identity), digest(url), posting_date(posted_at), role, target_year, full_time, followed)


def greenhouse_boards(text, run_number):
    boards = {}
    for row in csv.DictReader(text.splitlines()):
        if row["ats"] != "greenhouse" or not re.fullmatch(r"[A-Za-z0-9_-]+", row["slug"]):
            continue
        slug = row["slug"].lower()
        boards[slug] = row["company_name"] or slug
    ordered = sorted(boards)
    if not ordered:
        raise ValueError("Empty Greenhouse directory")
    start = (run_number - 1) * GREENHOUSE_BATCH_SIZE
    size = min(len(ordered), GREENHOUSE_BATCH_SIZE)
    for offset in range(size):
        slug = ordered[(start + offset) % len(ordered)]
        yield {"type": "greenhouse", "company": boards[slug], "board": slug, "timeout": 5}


def records(feed):
    kind = feed["type"]
    url = ENDPOINTS[kind].format(quote(feed["board"], safe="")) if kind in ENDPOINTS else feed["url"]
    response = requests.get(url, timeout=feed.get("timeout", 15))
    response.raise_for_status()
    if kind == "rss":
        for item in ElementTree.fromstring(response.content).findall("./channel/item"):
            yield (item.findtext("title", ""), item.findtext("company", feed.get("company", "")),
                   item.findtext("location", feed.get("location", "")),
                   item.findtext("link", ""), item.findtext("description", ""), item.findtext("pubDate"))
        return
    payload = response.json()
    if kind == "simplify":
        for item in payload:
            if (item.get("active") and item.get("is_visible") and
                    feed["season"] in (item.get("terms") or [])):
                yield (item["title"], item["company_name"], "; ".join(item["locations"]),
                       item["url"], "", item.get("date_posted"))
    elif kind == "fulltime_new_grad":
        for item in payload["jobs"]:
            if item.get("listingUrl"):
                yield (item["title"], item["company"], item["location"], item["listingUrl"],
                       "", item.get("posted"), "Full-time",
                       item.get("matchKind") == "entry_level" or
                       bool(ENTRY_TITLE.search(str(item.get("eligibility", "")))))
    elif kind == "greenhouse":
        for item in payload["jobs"]:
            if "internal_job_id" in item and item["internal_job_id"] is None:
                continue
            employment = next(
                (field.get("value") for field in item.get("metadata") or []
                 if str(field.get("name", "")).casefold() in {"employment type", "job type", "position type"}),
                "",
            )
            yield (item["title"], feed["company"], item["location"]["name"], item["absolute_url"],
                   item.get("content", ""), item.get("first_published"), employment)
    elif kind == "lever":
        for item in payload:
            jd = item.get("description", "") + "".join(
                "<h3>" + section["text"] + "</h3>" + section["content"]
                for section in item.get("lists", []) if section.get("text")
            )
            categories = item["categories"]
            locations = [categories.get("location", ""), *(categories.get("allLocations") or [])]
            yield (item["text"], feed["company"], "; ".join(dict.fromkeys(filter(None, locations))),
                   item["applyUrl"], jd, item.get("publishedAt"), categories.get("commitment"))
    elif kind == "ashby":
        for item in payload["jobs"]:
            if item.get("isListed", True):
                locations = []
                for entry in [item, *(item.get("secondaryLocations") or [])]:
                    address = (entry.get("address") or {}).get("postalAddress") or {}
                    locations.append(", ".join(filter(None, (entry.get("location"), address.get("addressCountry")))))
                yield (item["title"], feed["company"], "; ".join(dict.fromkeys(filter(None, locations))),
                       item["applyUrl"], item.get("descriptionHtml", ""), item.get("publishedAt"),
                       item.get("employmentType"))
    elif kind == "curated":
        for item in payload:
            yield (item["title"], item["company"], item["location"], item["apply_url"],
                   item.get("description", ""), item.get("posted_at"), item.get("employment_type"))
    else:
        raise ValueError("Unknown feed type")


def ingest(feeds, seen, limit):
    jobs, errors = [], 0
    if limit == 0:
        return jobs, errors
    for feed in feeds:
        try:
            if feed.get("type") == "greenhouse_directory":
                directory = requests.get(feed["url"], timeout=15)
                directory.raise_for_status()
                run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or
                                 (datetime.now(timezone.utc).timestamp() // 900))
                sources = greenhouse_boards(directory.text, run_number)
            else:
                sources = [feed]
            for source in sources:
                try:
                    for record in records(source):
                        try:
                            job = make_job(*record, us_remote=source.get("us_remote", False),
                                           season=source.get("season", ""),
                                           domain=source.get("domain", ""), followed=source.get("followed", False),
                                           full_time_feed=source.get("full_time", False))
                        except (ValueError, TypeError, AttributeError):
                            errors += 1
                            continue
                        if job:
                            jobs.append(job)
                except requests.HTTPError as error:
                    if feed.get("type") != "greenhouse_directory":
                        raise
                    if error.response.status_code not in {404, 410}:
                        errors += 1
                    if error.response.status_code == 429:
                        break
                except requests.RequestException:
                    if feed.get("type") != "greenhouse_directory":
                        raise
                    errors += 1
        except (requests.RequestException, ValueError, KeyError, TypeError, ElementTree.ParseError):
            errors += 1
    return select_new(jobs, seen, limit), errors


def select_new(jobs, seen, limit):
    if limit == 0:
        return []
    selected = []
    urls = {value["url_hash"] for value in seen.values()
            if value["status"] in {"draft_ready", "skipped", "reviewed", "submitted"}}
    hashes = {key for key, value in seen.items()
              if value["status"] in {"draft_ready", "skipped", "reviewed", "submitted"}}
    candidates = sorted(jobs, key=lambda item: (not item.description, item.company.casefold(), item.title, item.url))
    candidates.sort(key=lambda item: item.posted_at or "", reverse=True)
    candidates.sort(key=lambda item: (not item.followed, not item.target_year_stated,
                                      not item.full_time_stated))
    for job in candidates:
        if job.url_hash in urls or job.job_hash in hashes:
            continue
        selected.append(job)
        urls.add(job.url_hash)
        hashes.add(job.job_hash)
        if len(selected) == limit:
            break
    return selected
