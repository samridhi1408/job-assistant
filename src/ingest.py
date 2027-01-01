import csv
import hashlib
import json
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import os
from html import unescape
import re
from time import sleep, monotonic
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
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
GREENHOUSE_SHARDS = 4
GREENHOUSE_WORKERS = 12
GREENHOUSE_REQUESTS_PER_SECOND = 15
GREENHOUSE_SCAN_SECONDS = 320
RETRYABLE = {408, 429, 500, 502, 503, 504}
DESCRIPTION_LIMIT = 12
DETAIL_HOSTS = {"jobs.ashbyhq.com", "jobs.lever.co", "jobs.eu.lever.co"}
US_CITIES = re.compile(
    r"\b(?:NYC|New York City|New York|San Francisco|Bay Area|Seattle|Chicago|Boston|"
    r"Austin|Los Angeles|San Jose|Mountain View|Palo Alto|Menlo Park|Sunnyvale|"
    r"Santa Clara|Cupertino|Redwood City|San Mateo|San Diego|Sacramento|Denver|"
    r"Boulder|Salt Lake City|Atlanta|Dallas|Houston|Plano|Raleigh|Chapel Hill|"
    r"Research Triangle|Charlotte|Pittsburgh|Philadelphia|Baltimore|Washington,?\s*D\.?C\.?|"
    r"Arlington|McLean|Jersey City|Hoboken|Stamford|Greenwich|Minneapolis|Detroit|"
    r"Ann Arbor|Madison|Columbus|Indianapolis|Nashville|Miami|Tampa|Orlando|Phoenix|"
    r"Scottsdale|Tempe|Portland|Provo|Omaha|St\.?\s*Louis|Kansas City|Las Vegas|"
    r"Wilmington|Beaverton|Bethesda|Bellevue|Redmond|Kirkland|Culver City|Irvine|"
    r"Santa Monica|Burbank|Oakland|Berkeley|Emeryville|Pleasanton|Fremont|SF|LA|DC)\b",
    re.I,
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
US = re.compile(r"\b(?:United States|USA|U\.S\.?|US|Washington,?\s*D\.?C\.?)\b", re.I)
US_STATE = re.compile(rf"(?:,\s*|\s-\s)(?:(?i:{STATES})|{STATE_CODES})\b")
FOREIGN_COUNTRY = re.compile(
    r"\b(?:Canada|United Kingdom|UK|Great Britain|England|Scotland|Ireland|France|Germany|"
    r"Netherlands|Switzerland|Sweden|Norway|Denmark|Finland|Belgium|Austria|Spain|Portugal|"
    r"Italy|Poland|Czech(?:ia| Republic)?|Romania|Hungary|Greece|Ukraine|Israel|India|China|"
    r"Hong Kong|Taiwan|Japan|South Korea|Korea|Singapore|Vietnam|Thailand|Malaysia|Indonesia|"
    r"Philippines|Australia|New Zealand|Brazil|Mexico|Argentina|Colombia|Chile|Peru|South Africa|"
    r"Nigeria|Egypt|UAE|United Arab Emirates|Saudi Arabia|Turkey|Russia)\b",
    re.I,
)
FOREIGN_CITY_CODE = re.compile(
    r"\b(?:Toronto|Vancouver|Montreal|Montréal|Ottawa|Waterloo|Calgary|Edmonton|Victoria),\s*CA\b|"
    r"\b(?:Berlin|Munich|München|Hamburg|Frankfurt|Cologne|Köln|Stuttgart|Düsseldorf),\s*DE\b|"
    r"\b(?:Bangalore|Bengaluru|Hyderabad|Mumbai|Pune|Chennai|Noida|Gurgaon|Gurugram|Delhi|Kolkata),\s*IN\b|"
    r"\b(?:Bogot[aá]|Medell[ií]n),\s*CO\b|\bJakarta,\s*ID\b",
    re.I,
)


def is_us_location(location, us_remote=False):
    for raw in location.split(";"):
        item = raw.strip()
        if not item:
            continue
        if us_remote and item.lower() in {"remote", "remote - us"}:
            return True
        explicit_us = bool(US.search(item))
        if not explicit_us and (FOREIGN_COUNTRY.search(item) or FOREIGN_CITY_CODE.search(item)):
            continue
        if explicit_us or US_STATE.search(item) or US_CITIES.search(item):
            return True
    return False
TARGET_YEAR = "2027"
NON_PERMANENT = re.compile(
    r"\b(?:internships?|interns?|co[- ]?op|part[- ]?time|temporar(?:y|ily)|seasonal|"
    r"contract(?:or|[- ]to[- ]hire)?|post[- ]?doc(?:toral)?|fellowship|returnship|volunteer)\b"
    r"|\bfixed[- ]term\b", re.I
)
FULL_TIME = re.compile(r"\b(?:full[-_ ]?time|permanent|regular|salaried(?: employee)?)\b", re.I)
EMPLOYMENT_LABEL = re.compile(r"^(?:employment|job|position) type\s*:\s*(.+)$", re.I)
EARLY_CAREER = (
    r"(?:new (?:college )?grad(?:uate)?s?|(?:university|college|recent) grad(?:uate)?s?|"
    r"early[- ]career|entry[- ]level|campus hire|graduate (?:program|programme))"
)
EARLY_CAREER_TITLE = re.compile(rf"\b{EARLY_CAREER}\b", re.I)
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
MONTH_SPAN = rf"{SEASON_OR_MONTH}(?:\s*(?:[-–/]|or|and)\s*{SEASON_OR_MONTH})?"
COHORT = re.compile(
    rf"\b{YEAR_CONTEXT}\s*[-–:/,(]*\s*(?:{MONTH_SPAN}\s+)?(20\d{{2}})"
    rf"(?:\s*(?:[-–/]|to|or|and)\s*(20\d{{2}}))?\b|"
    rf"\b(?:{MONTH_SPAN}\s+)?(20\d{{2}})\s*[-–:]?\s*(?:{SEASON_OR_MONTH}\s+)?{YEAR_CONTEXT}\b", re.I
)
SOFTWARE = re.compile(
    r"\b(?:software (?:engineer\w*|developer|development)|SWE|"
    r"(?:backend|back[- ]end|frontend|front[- ]end|full[- ]stack|platform|infrastructure|"
    r"site reliability|cloud|AI|ML|machine learning|deep learning|NLP|computer vision|"
    r"LLM|MLOps|data|analytics|research|forward deployed|security|integration|mobile|"
    r"iOS|Android|embedded|systems) (?:software )?engineer\w*|"
    r"(?:backend|frontend|full[- ]stack|fullstack|application|web) developer|"
    r"(?:AI|ML|machine learning|deep learning|NLP|computer vision|applied|decision) scientist\w*|"
    r"DevOps engineer|SRE|data scientis\w*|member of technical staff)\b", re.I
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
    if not isinstance(markup, str) or not markup:
        return []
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


def fetch(url, timeout, *, attempts=3, allow_redirects=True, pace=None):
    if pace:
        attempts = 2
    for attempt in range(attempts):
        if pace:
            pace.reserve()
        delay = 2 ** attempt
        try:
            response = requests.get(url, timeout=timeout, allow_redirects=allow_redirects)
        except (requests.Timeout, requests.ConnectionError):
            if attempt + 1 == attempts:
                raise
        else:
            if response.status_code not in RETRYABLE:
                return response
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                retry_at = posting_date(retry_after)
                if retry_at:
                    delay = max(delay, (datetime.fromisoformat(retry_at) -
                                        datetime.now(timezone.utc)).total_seconds())
                elif retry_after.isdecimal():
                    delay = max(delay, int(retry_after))
            limited = pace and response.status_code == 429
            if limited:
                pace.backoff(delay)
            if delay > (30 if pace else 8) or attempt + 1 == attempts:
                return response
            response.close()
            if limited:
                continue
        sleep(delay)


def in_posting_window(value, now, days):
    if days is None:
        return True
    normalized = posting_date(value)
    if normalized is None:
        return False
    posted = datetime.fromisoformat(normalized)
    return now - timedelta(days=days) <= posted <= now


def published_details(url, now):
    canonical = canonical_url(url)
    parts = urlsplit(canonical)
    board = re.fullmatch(r"/([A-Za-z0-9_-]+)/jobs/(\d+)", parts.path)
    if parts.hostname == "job-boards.greenhouse.io" and board:
        endpoint = f"https://boards-api.greenhouse.io/v1/boards/{board[1]}/jobs/{board[2]}"
        response = fetch(endpoint, 4, attempts=2, allow_redirects=False)
        if response.status_code != 200:
            return None
        job = response.json()
        if "internal_job_id" in job and job["internal_job_id"] is None:
            return None
        employment = next((field.get("value") for field in job.get("metadata") or []
                           if str(field.get("name", "")).casefold() in
                           {"employment type", "job type", "position type"}), None)
        return job.get("content", ""), job.get("first_published"), employment

    if not (parts.hostname in DETAIL_HOSTS or parts.hostname.endswith(".myworkdayjobs.com")):
        return None
    response = fetch(canonical, 4, attempts=2, allow_redirects=False)
    if response.status_code != 200:
        return None
    soup = BeautifulSoup(response.content, "html.parser")
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "JobPosting":
                continue
            expiry = posting_date(node.get("validThrough"))
            if expiry and datetime.fromisoformat(expiry) < now:
                return None
            kind = node.get("employmentType")
            if isinstance(kind, list):
                kind = " ".join(str(item) for item in kind)
            return node.get("description", ""), node.get("datePosted"), kind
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
    if not isinstance(title, str) or not isinstance(company, str) or not isinstance(url, str):
        return None
    markup = markup if isinstance(markup, str) else ""
    employment = str(employment or "").strip().replace("_", " ")
    if (NON_PERMANENT.search(title) or NON_PERMANENT.search(employment)
            or employment.lower() in {"parttime", "internship", "fixedterm", "fixed-term"}):
        return None
    location = location.strip() if isinstance(location, str) else ""
    if not location or not is_us_location(location, us_remote=us_remote):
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
    # The current year in a copyright notice or a past milestone is not a start date.
    title_years = set(re.findall(r"\b20[2-3]\d\b", title))
    cohort_years = title_years or {year for match in COHORT.findall(context) for year in match if year}
    if cohort_years and TARGET_YEAR not in cohort_years:
        return None
    target_year = TARGET_YEAR in cohort_years or bool(re.search(r"\b2027\b", season))
    # Many Greenhouse boards (e.g. Databricks) omit an explicit Employment Type
    # label on salaried 2027 New Grad / Early Career roles.
    early_career_2027 = bool(target_year and EARLY_CAREER_TITLE.search(title))
    if not (full_time or early_career_2027):
        return None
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
    slot = (run_number - 1) % GREENHOUSE_SHARDS
    for slug in ordered[slot::GREENHOUSE_SHARDS]:
        yield {"type": "greenhouse", "company": boards[slug], "board": slug, "timeout": 4, "attempts": 2}


def records(feed, *, posting_days=None, now=None, run_number=1):
    kind = feed["type"]
    url = ENDPOINTS[kind].format(quote(feed["board"], safe="")) if kind in ENDPOINTS else feed["url"]
    response = fetch(url, feed.get("timeout", 15), attempts=feed.get("attempts", 3),
                     pace=feed.get("_pace"))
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
                location = "; ".join(
                    loc.strip() for loc in (item.get("locations") or []) if isinstance(loc, str) and loc.strip()
                )
                yield (item.get("title"), item.get("company_name"), location,
                       item.get("url"), "", item.get("date_posted"))
    elif kind == "fulltime_new_grad":
        candidates = [
            item for item in payload["jobs"] if item.get("listingUrl")
            and in_posting_window(item.get("posted"), now, posting_days)
        ]
        if candidates:
            offset = (run_number - 1) * DESCRIPTION_LIMIT % len(candidates)
            candidates = candidates[offset:] + candidates[:offset]
        loaded = 0
        for item in candidates:
            title = item.get("title")
            if not isinstance(title, str) or SENIOR_TITLE.search(title) or NON_PERMANENT.search(title):
                continue
            description, posted, employment = item.get("description") or "", item.get("posted"), "Full-time"
            if posting_days is not None and not description:
                if loaded == DESCRIPTION_LIMIT:
                    break
                try:
                    location = urlsplit(canonical_url(item["listingUrl"]))
                    if not (location.hostname in DETAIL_HOSTS | {"job-boards.greenhouse.io"}
                            or location.hostname.endswith(".myworkdayjobs.com")):
                        continue
                    loaded += 1
                    details = published_details(item["listingUrl"], now)
                except (requests.RequestException, ValueError):
                    continue
                if not details or not details[0]:
                    continue
                description, official_date, official_employment = details
                posted = official_date or posted
                employment = official_employment or employment
            yield (title, item.get("company"), item.get("location"), item["listingUrl"],
                   description, posted, employment,
                   item.get("matchKind") == "entry_level" or
                   bool(ENTRY_TITLE.search(str(item.get("eligibility", "")))))
    elif kind == "greenhouse":
        for item in payload["jobs"]:
            if "internal_job_id" in item and item["internal_job_id"] is None:
                continue
            employment = next(
                (field.get("value") for field in (item.get("metadata") or [])
                 if isinstance(field, dict)
                 and str(field.get("name", "")).casefold() in {"employment type", "job type", "position type"}),
                "",
            )
            raw_location = item.get("location")
            location = raw_location.get("name") if isinstance(raw_location, dict) else ""
            yield (item.get("title"), feed["company"], location or "", item.get("absolute_url"),
                   item.get("content") or "", item.get("first_published"), employment)
    elif kind == "lever":
        for item in payload:
            base_desc = item.get("description") or ""
            sections = item.get("lists") if isinstance(item.get("lists"), list) else []
            jd = base_desc + "".join(
                f"<h3>{section['text']}</h3>{section.get('content') or ''}"
                for section in sections if isinstance(section, dict) and section.get("text")
            )
            categories = item.get("categories") if isinstance(item.get("categories"), dict) else {}
            raw_locations = [categories.get("location"), *(categories.get("allLocations") or [])]
            location = "; ".join(dict.fromkeys(
                loc.strip() for loc in raw_locations if isinstance(loc, str) and loc.strip()
            ))
            yield (item.get("text"), feed["company"], location,
                   item.get("applyUrl"), jd, item.get("publishedAt"), categories.get("commitment"))
    elif kind == "ashby":
        for item in payload["jobs"]:
            if item.get("isListed", True):
                locations = []
                for entry in [item, *(item.get("secondaryLocations") or [])]:
                    if not isinstance(entry, dict):
                        continue
                    postal = (entry.get("address") or {}).get("postalAddress") if isinstance(entry.get("address"), dict) else {}
                    country = postal.get("addressCountry") if isinstance(postal, dict) else None
                    parts = [p.strip() for p in (entry.get("location"), country) if isinstance(p, str) and p.strip()]
                    if parts:
                        locations.append(", ".join(parts))
                yield (item.get("title"), feed["company"], "; ".join(dict.fromkeys(locations)),
                       item.get("applyUrl"), item.get("descriptionHtml") or "", item.get("publishedAt"),
                       item.get("employmentType"))
    elif kind == "curated":
        for item in payload:
            yield (item["title"], item["company"], item["location"], item["apply_url"],
                   item.get("description", ""), item.get("posted_at"), item.get("employment_type"))
    else:
        raise ValueError("Unknown feed type")


class GreenhouseDeferred(Exception):
    pass


class GreenhousePacer:
    def __init__(self, deadline):
        self.deadline = deadline
        self.requests_per_second = int(os.getenv("GREENHOUSE_REQUESTS_PER_SECOND") or
                                       GREENHOUSE_REQUESTS_PER_SECOND)
        if not 1 <= self.requests_per_second <= GREENHOUSE_REQUESTS_PER_SECOND:
            raise ValueError("GREENHOUSE_REQUESTS_PER_SECOND must be between 1 and 15")
        self.rate_limits = 0
        self.next_request = 0
        self.lock = Lock()
        self.stopped = False

    def reserve(self):
        while True:
            with self.lock:
                now = monotonic()
                if self.stopped or max(now, self.next_request) + 5 > self.deadline:
                    raise GreenhouseDeferred
                delay = self.next_request - now
                if delay <= 0:
                    self.next_request = now + 1 / self.requests_per_second
                    return
            sleep(min(delay, 1))

    def backoff(self, delay):
        with self.lock:
            self.rate_limits += 1
            self.requests_per_second = min(self.requests_per_second, 6)
            if delay > 30:
                self.stopped = True
            else:
                self.next_request = max(self.next_request, monotonic() + max(delay, 15))


def source_label(source):
    kind = re.sub(r"[^A-Za-z0-9_-]", "", str(source.get("type", "unknown")))[:40]
    if source.get("board"):
        name = re.sub(r"[^A-Za-z0-9_-]", "", str(source["board"]))[:80]
    else:
        try:
            host = urlsplit(source.get("url", "")).hostname or ""
        except (ValueError, TypeError):
            host = ""
        name = re.sub(r"[^A-Za-z0-9.-]", "", host)[:100]
    return f"{kind}/{name}" if name else kind


def error_reason(error):
    response = getattr(error, "response", None)
    return f"HTTP {response.status_code}" if response is not None else type(error).__name__


def scan_source(source, now, posting_days, is_directory, run_number):
    jobs, problems = [], []
    try:
        for record in records(source, posting_days=posting_days, now=now, run_number=run_number):
            if posting_days is not None and (
                not record[4] or not in_posting_window(record[5], now, posting_days)
            ):
                continue
            try:
                job = make_job(*record, us_remote=source.get("us_remote", False),
                               season=source.get("season", ""), domain=source.get("domain", ""),
                               followed=source.get("followed", False),
                               full_time_feed=source.get("full_time", False))
            except (ValueError, TypeError, AttributeError) as error:
                problems.append({"source": source_label(source),
                                 "reason": f"Invalid posting ({type(error).__name__})"})
                continue
            if job:
                jobs.append(job)
    except GreenhouseDeferred:
        return jobs, problems, "deferred"
    except (requests.RequestException, ValueError, KeyError, TypeError, ElementTree.ParseError) as error:
        response = getattr(error, "response", None)
        if is_directory and response is not None and response.status_code in {404, 410}:
            return jobs, problems, "unavailable"
        problems.append({"source": source_label(source), "reason": error_reason(error)})
        return jobs, problems, "failed"
    return jobs, problems, "succeeded"


def ingest(feeds, seen, limit, *, posting_days=None, diagnostics=None):
    jobs = []
    results = {"boards_checked": 0, "boards_succeeded": 0, "boards_failed": 0,
               "boards_unavailable": 0, "boards_skipped": 0, "invalid_records": 0, "failed_sources": []}
    if diagnostics is not None:
        diagnostics.update(results)
        results = diagnostics
    if limit == 0:
        return jobs, 0
    now = datetime.now(timezone.utc)
    run_number = int(os.environ.get("GITHUB_RUN_NUMBER") or (now.timestamp() // 900))
    seconds = int(os.environ.get("RUN_TIMEOUT_SEC") or "420")
    deadline = monotonic() + min(GREENHOUSE_SCAN_SECONDS, max(0, seconds - 35))

    def collect(result, is_board):
        found, problems, outcome = result
        jobs.extend(found)
        results["failed_sources"].extend(problems)
        results["invalid_records"] += len(problems) - (outcome == "failed")
        if is_board:
            if outcome == "deferred":
                results["boards_skipped"] += 1
            else:
                results["boards_checked"] += 1
                results[f"boards_{outcome}"] += 1

    for feed in feeds:
        if feed.get("type") != "greenhouse_directory":
            collect(scan_source(feed, now, posting_days, False, run_number), feed.get("type") in ENDPOINTS)
            continue
        try:
            directory = fetch(feed["url"], 15)
            directory.raise_for_status()
            sources = list(greenhouse_boards(directory.text, run_number))
        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
            results["failed_sources"].append({"source": source_label(feed), "reason": error_reason(error)})
            continue

        pace = GreenhousePacer(deadline)
        counts = {"succeeded": 0, "unavailable": 0, "failed": 0, "deferred": 0}

        def scan_board(source):
            return scan_source({**source, "_pace": pace}, now, posting_days, True, run_number)

        with ThreadPoolExecutor(max_workers=GREENHOUSE_WORKERS) as pool:
            for result in pool.map(scan_board, sources):
                collect(result, True)
                counts[result[2]] += 1
        results["greenhouse_batch"] = {
            "number": (run_number - 1) % GREENHOUSE_SHARDS + 1,
            "total_batches": GREENHOUSE_SHARDS, "scheduled": len(sources), **counts,
            "rate_limits": pace.rate_limits, "final_requests_per_second": pace.requests_per_second,
        }

    return select_new(jobs, seen, limit), len(results["failed_sources"])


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
        if job.url_hash in urls:
            continue
        selected.append(job)
        urls.add(job.url_hash)
        hashes.add(job.job_hash)
        if len(selected) == limit:
            break
    return selected
