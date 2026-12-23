"""Canada job finder.

Pulls every open role straight from company job boards (Greenhouse, Lever, Ashby, Workday),
keeps jobs located in Canada and posted in the last 6 months, and writes:
  results.csv   - every job (direct employer links)
  results.html  - open in Firefox: filter by province, city, posted date (7 / 14 / 30 days /
                  6 months), finance roles only, and keyword
Jobs not seen on an earlier run are flagged NEW.

Edit config.json next to this file to change companies and the finance keyword list.
Run:  python finance_jobs.py          (add --open to open the results page when done)
"""
import csv
import html
import json
import random
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
SEEN = HERE / "seen_jobs.json"
CACHE = HERE / "cache"
CACHE_DAYS = 3      # show a company's last good results for this long if today's check is refused
REBUILD = "--rebuild" in sys.argv       # remake the page from today's saved results, without asking any site
RETRY = "--retry-workday" in sys.argv   # hourly mode: only re-try Workday companies not yet fetched today

# Windows' certificate store can reject some sites; use certifi's up-to-date bundle when present.
try:
    import certifi
    CTX = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    CTX = ssl.create_default_context()


# ---------------------------------------------------------------- fetching

def open_json(req):
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=25, context=CTX) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 1 or RETRY:
                raise  # still rate limited: skip this company today instead of adding more load
            time.sleep(30)


def fetch(url):
    return open_json(urllib.request.Request(url, headers={"User-Agent": "job-helper/1.0"}))


def plain(text):
    """HTML -> plain text (for reading experience requirements)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(text or ""))))


def greenhouse(token, name, cfg):
    data = fetch(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
    for j in data.get("jobs", []):
        yield {"company": name, "title": j.get("title", ""),
               "location": (j.get("location") or {}).get("name", ""),
               "url": j.get("absolute_url", ""),
               "posted": (j.get("first_published") or j.get("updated_at") or "")[:10],
               "desc": plain(j.get("content"))}


def lever(token, name, cfg):
    for j in fetch(f"https://api.lever.co/v0/postings/{token}?mode=json"):
        cat = j.get("categories") or {}
        locs = cat.get("allLocations") or [cat.get("location", "")]
        yield {"company": name, "title": j.get("text", ""), "location": "; ".join(filter(None, locs)),
               "url": j.get("hostedUrl", ""),
               "posted": datetime.fromtimestamp(j["createdAt"] / 1000, timezone.utc).date().isoformat()
               if j.get("createdAt") else "",
               "pay": j.get("salaryRange"),
               "desc": " ".join([j.get("descriptionPlain") or "", j.get("additionalPlain") or ""]
                                + [plain(x.get("content")) for x in j.get("lists") or []])}


def ashby(token, name, cfg):
    data = fetch(f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true")
    for j in data.get("jobs", []):
        locs = [j.get("location", "")] + [a.get("location", "") for a in j.get("secondaryLocations") or []]
        yield {"company": name, "title": j.get("title", ""), "location": "; ".join(filter(None, locs)),
               "url": j.get("jobUrl", ""), "posted": (j.get("publishedAt") or "")[:10],
               "desc": j.get("descriptionPlain") or "",
               "pay": (j.get("compensation") or {}).get("compensationTierSummary") or ""}


def workday_date(text):
    """'Posted Today' / 'Posted Yesterday' / 'Posted 5 Days Ago' / 'Posted 30+ Days Ago' -> ISO date.
    Workday never says more than '30+', so those get day 31 (outside the 30-day filter)."""
    t = text.lower()
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)", t)
        if not m:
            return ""
        days = int(m.group(1)) + (1 if "+" in t else 0)
    return (date.today() - timedelta(days=days)).isoformat()


def workday(token, name, cfg):
    """token = 'tenant/wdN/site', e.g. 'enbridge/wd3/Enbridge_Careers'. Pulls every posting."""
    tenant, wd, site = token.split("/")
    api = f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
    cap = cfg.get("workday_max_jobs_per_company", 200)  # newest first; keeps each run light
    for offset in range(0, cap, 20):
        body = json.dumps({"limit": 20, "offset": offset, "searchText": "",
                           "appliedFacets": {}}).encode()
        req = urllib.request.Request(api, data=body, method="POST", headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": "job-helper/1.0"})
        posts = open_json(req).get("jobPostings", [])
        time.sleep(3.0)  # be gentle; Workday rate-limits
        for j in posts:
            label = j.get("postedOn") or ""
            place = j.get("locationsText") or ""
            path = j.get("externalPath") or ""
            if re.match(r"\d+ Locations", place) and path.count("/") >= 3:
                # "3 Locations" hides the towns; the link still names the first one
                place = re.sub(r" ([A-Z]{2})$", r", \1", urllib.parse.unquote(path.split("/")[2]).replace("-", " ")) + f" ({place})"
            yield {"company": name, "title": j.get("title", ""),
                   "location": place,
                   "url": f"https://{tenant}.{wd}.myworkdayjobs.com/en-US/{site}{j.get('externalPath', '')}",
                   "posted": workday_date(label),
                   "posted_label": "30+ days ago" if "30+" in label else ""}
        if len(posts) < 20:
            break


def oracle(token, name, cfg):
    """token = 'host/site' (Oracle Recruiting, used by Goldman Sachs, JPMorgan, ATCO...).
    These boards are worldwide, so ask only for the places in oracle_searches."""
    host, site = token.split("/")
    done = set()
    for place in cfg.get("oracle_searches", ["Calgary", "Toronto", "Canada"]):
        data = fetch(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
                     "&expand=requisitionList.secondaryLocations&finder=findReqs;"
                     f"siteNumber={site},limit=200,keyword={urllib.parse.quote(place)},sortBy=POSTING_DATES_DESC")
        for j in (data.get("items") or [{}])[0].get("requisitionList") or []:
            if j["Id"] in done:
                continue
            done.add(j["Id"])
            locs = [j.get("PrimaryLocation")] + [x.get("Name") for x in j.get("secondaryLocations") or []]
            yield {"company": name, "title": j.get("Title", ""), "location": "; ".join(filter(None, locs)),
                   "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{j['Id']}",
                   "posted": (j.get("PostedDate") or "")[:10], "desc": plain(j.get("ShortDescriptionStr"))}
        time.sleep(0.5)


def jobbank(token, name, cfg):
    """Government of Canada Job Bank feed: employers of every size. token = province code.
    The feed only holds the newest postings, so earlier finds are kept for jobbank_keep_days."""
    keep = (date.today() - timedelta(days=cfg.get("jobbank_keep_days", 30))).isoformat()
    old = CACHE / (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".json")
    jobs = {j["url"]: j for j in json.loads(old.read_text(encoding="utf-8"))["jobs"]
            if j["posted"] >= keep} if old.exists() else {}
    grab = lambda pat, e: html.unescape((re.search(pat, e, re.S) or ["", ""])[1]).strip()
    for i, words in enumerate(cfg.get("jobbank_searches") or []):
        if i:
            time.sleep(5)  # the site's robots.txt asks for 5 seconds between requests
        url = "https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed?" + urllib.parse.urlencode(
            {"searchstring": words, "fprov": token, "sort": "D"})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "job-helper/1.0"}),
                                        timeout=25, context=CTX) as resp:
                feed = resp.read().decode("utf-8")
        except OSError as err:  # refused or dropped: stop asking, keep what we have
            if not jobs:
                raise
            print(f"  Job Bank stopped after {i} of {len(cfg['jobbank_searches'])} searches: {err}", file=sys.stderr)
            break
        for e in re.findall(r"<entry>.*?</entry>", feed, re.S):
            link = grab(r'<link[^>]*href="([^"]+)"', e)
            title = grab(r"<title[^>]*><!\[CDATA\[(.*?)\]\]>", e)
            jobs[link] = {"company": grab(r"Employer:</strong>(.*?)(?:<|\]\])", e) or "Employer on Job Bank",
                          "title": title[:1].upper() + title[1:],
                          "location": re.sub(r"\s*\((\w\w)\)", r", \1", grab(r"Location:</strong>(.*?)(?:<|\]\])", e)),
                          "url": link, "posted": grab(r"<updated>(.{10})", e), "via": "Job Bank"}
    yield from jobs.values()


def fetch_text(url):
    url = urllib.parse.quote(url, safe="%/:?=&,+()@!~*';$")  # accented letters in links
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "job-helper/1.0"}),
                                timeout=25, context=CTX) as r:
        return r.read().decode("utf-8", "replace")


def listed_date(text):
    """'Dec 22, 2026' or '22 Dec 2026' -> ISO date; anything else -> ''."""
    for style in ("%b %d, %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text.strip(), style).date().isoformat()
        except ValueError:
            pass
    return ""


def successfactors(token, name, cfg):
    """token = 'host' or 'host/PLACE,PLACE' (SAP SuccessFactors job lists: Pembina, Scotiabank...).
    Reads the public search page, newest first. With places, asks only for those."""
    host, _, places = token.partition("/")
    host, _, folder = host.partition(":")  # 'careers.ey.com:ey/Calgary' searches careers.ey.com/ey/search
    base = f"https://{host}/{folder}/search/" if folder else f"https://{host}/search/"
    done = set()
    for place in places.split(",") if places else [""]:
        start = 0
        for _ in range(cfg.get("max_pages_per_company", 10)):
            page = fetch_text(f"{base}?q=&locationsearch={urllib.parse.quote(place)}"
                              f"&sortColumn=referencedate&sortDirection=desc&startrow={start}")
            rows = re.split(r'<tr class="data-row|<li class="job-tile ', page)[1:]
            fresh = 0
            for row in rows:
                link = re.search(r"<a\b([^>]*jobTitle-link[^>]*)>(.*?)</a>", row, re.S)
                href = link and re.search(r'href="([^"]+)"', link[1])
                if not href or href[1] in done:
                    continue
                done.add(href[1])
                fresh += 1
                loc = (re.search(r'class="jobLocation">([^<]+)', row)
                       or re.search(r'section-label[^>]*>\s*[^<]*Location[^<]*</span>\s*<div[^>]*>([^<]+)', row))
                loc = plain(loc[1]).strip() if loc else ""
                if "," not in loc:  # tile layout gives only a town; these employers are Canadian
                    loc = (loc + ", Canada").strip(", ")
                when = re.search(r'(?:class="jobDate[^>]*>|section-date-value">)\s*([^<]+)', row)
                yield {"company": name, "title": plain(link[2]).strip(), "location": loc,
                       "url": f"https://{host}{html.unescape(href[1])}",
                       "posted": listed_date(when[1]) if when else ""}
            start += len(rows)
            total = re.search(r"Results <b>[^<]*</b> of <b>([\d,]+)", page)
            if not fresh or (total and start >= int(total[1].replace(",", ""))):
                break
            time.sleep(0.5)
    if not done and "jobTitle-link" not in page and "no " not in page.lower():
        raise ValueError("job list layout not recognised")


def eightfold(token, name, cfg):
    """token = 'host/domain' (Eightfold, used by ATB)."""
    host, domain = token.split("/")
    start = 0
    for _ in range(40):
        data = fetch(f"https://{host}/api/pcsx/search?domain={domain}&query=&location=&start={start}&sort_by=timestamp")["data"]
        posts = data.get("positions") or []
        for j in posts:
            yield {"company": name, "title": j.get("name", ""), "location": "; ".join(j.get("locations") or []),
                   "url": f"https://{host}{j.get('positionUrl', '')}",
                   "posted": datetime.fromtimestamp(j["postedTs"], timezone.utc).date().isoformat() if j.get("postedTs") else ""}
        start += len(posts)
        if not posts or start >= data.get("count", 10**6):
            break
        time.sleep(0.5)


def workable(token, name, cfg):
    jobs = {}  # a job open in several cities is listed once per city
    for j in fetch(f"https://apply.workable.com/api/v1/widget/accounts/{token}").get("jobs", []):
        place = ", ".join(filter(None, [j.get("city"), j.get("state"), j.get("country")]))
        jobs.setdefault(j.get("url", ""), (j, []))[1].append(place)
    for url, (j, places) in jobs.items():
        yield {"company": name, "title": j.get("title", ""), "location": "; ".join(dict.fromkeys(places)),
               "url": url, "posted": (j.get("published_on") or "")[:10]}


def deloitte_feed(token, name, cfg):
    """token = 'host' (SuccessFactors sites whose sitemap.xml is a job feed, such as Deloitte)."""
    feed = fetch_text(f"https://{token}/sitemap.xml")
    items = re.findall(r"<item>(.*?)</item>", feed, re.S)
    if not items:
        raise ValueError("job feed is empty")
    tag = lambda item, t: html.unescape((re.search(rf"<{t}>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</{t}>", item, re.S) or ["", ""])[1]).strip()
    for item in items:
        title = tag(item, "title")
        place = re.search(r"\s*\(([^()]*,[^()]*)\)$", title)
        when = tag(item, "pubDate") or tag(item, "g:publish_date")
        try:
            posted = parsedate_to_datetime(when).date().isoformat()
        except (TypeError, ValueError):
            posted = when[:10] if re.match(r"\d{4}-\d\d-\d\d", when) else ""
        yield {"company": name, "title": title[:place.start()] if place else title,
               "location": tag(item, "g:location") or (place[1] if place else ""),
               "url": tag(item, "link"), "posted": posted, "desc": plain(tag(item, "description"))}


def phenom(token, name, cfg):
    """token = 'host/ca/en' (Phenom sites: RBC, OMERS). Their search pages are off limits to programs, but the
    site map is published for them. Opens only finance-sounding, non-senior jobs, a limited number each run;
    jobs already opened on an earlier day are reused."""
    index = fetch_text(f"https://{token}/sitemap_index.xml") if token.startswith("jobs.rbc") else ""
    maps = re.findall(r"<loc>\s*([^<\s]+)", index) or [f"https://{token}/sitemap.xml"]
    urls = list(dict.fromkeys(u for m in maps for u in re.findall(r"<loc>\s*([^<\s]*/job/[^<\s]*)", fetch_text(m))))
    if not urls:
        raise ValueError("site map lists no jobs")
    known = {j["url"]: j for j in (load_cache({"name": name}) or {}).get("jobs", [])}
    slug = lambda u: urllib.parse.unquote(u.rsplit("/", 1)[1]).replace("-", " ")
    wanted = [u for u in urls if role_groups(slug(u), cfg) and not SENIOR_RE.search(slug(u))]
    wanted.sort(key=lambda u: "advisor" in slug(u).lower())  # branch-advisor jobs last; there are a lot
    budget = cfg.get("max_job_pages_per_run", 120)
    for u in wanted:
        if u in known:
            yield known[u]
            continue
        if budget <= 0:
            continue
        budget -= 1
        time.sleep(0.5)
        try:
            page = fetch_text(u)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                budget = 0  # asked to stop: keep what we have and leave the rest for another day
            continue
        except OSError:
            continue
        for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S):
            try:
                d = json.loads(block, strict=False)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("@type") != "JobPosting":
                continue
            places = d.get("jobLocation") or []
            locs = []
            for x in places if isinstance(places, list) else [places]:
                a = x.get("address") or {}
                locs.append(", ".join(str(a[k]) for k in ("addressLocality", "addressRegion", "addressCountry") if a.get(k)))
            yield {"company": name, "title": html.unescape(d.get("title") or slug(u)), "location": "; ".join(dict.fromkeys(filter(None, locs))),
                   "url": u, "posted": (d.get("datePosted") or "")[:10], "desc": plain(d.get("description"))}
            break


def avature(token, name, cfg):
    """token = 'host/path' (National Bank). Pages of 20; the list gives no posting dates."""
    done = set()
    for offset in range(0, 600, 20):
        page = fetch_text(f"https://{token}/SearchJobs/?jobRecordsPerPage=20&jobOffset={offset}")
        rows = re.findall(r'<a [^>]*href="([^"]*/JobDetail/[^"]*)"[^>]*>(.*?)</a>.*?</th>\s*<td>(.*?)</td>', page, re.S)
        fresh = [r for r in rows if r[0] not in done]
        if not fresh:
            break
        for url, title, place in fresh:
            done.add(url)
            yield {"company": name, "title": plain(title).strip(), "location": plain(place).strip(),
                   "url": html.unescape(url), "posted": ""}
        time.sleep(0.5)
    if not done:
        raise ValueError("job list layout not recognised")


SOURCES = {"deloitte_feed": deloitte_feed, "phenom": phenom, "avature": avature, "successfactors": successfactors, "eightfold": eightfold, "workable": workable, "greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday,
           "oracle": oracle, "jobbank": jobbank}


# ---------------------------------------------------------------- Canada locations

PROVINCES = {"AB": "Alberta", "BC": "British Columbia", "MB": "Manitoba", "NB": "New Brunswick",
             "NL": "Newfoundland and Labrador", "NS": "Nova Scotia", "NT": "Northwest Territories",
             "NU": "Nunavut", "ON": "Ontario", "PE": "Prince Edward Island", "QC": "Quebec",
             "SK": "Saskatchewan", "YT": "Yukon"}
NAME_TO_PROV = {v.lower(): v for v in PROVINCES.values()} | {"québec": "Quebec", "newfoundland": "Newfoundland and Labrador", "pei": "Prince Edward Island"}
CITIES = {"calgary": "AB", "edmonton": "AB", "red deer": "AB", "lethbridge": "AB", "airdrie": "AB",
          "fort mcmurray": "AB", "grande prairie": "AB", "medicine hat": "AB", "canmore": "AB",
          "toronto": "ON", "ottawa": "ON", "mississauga": "ON", "brampton": "ON", "markham": "ON",
          "waterloo": "ON", "kitchener": "ON", "hamilton": "ON", "london": "ON", "oakville": "ON",
          "vaughan": "ON", "burlington": "ON", "guelph": "ON", "richmond hill": "ON", "north york": "ON",
          "vancouver": "BC", "victoria": "BC", "burnaby": "BC", "surrey": "BC", "kelowna": "BC",
          "richmond": "BC", "montreal": "QC", "montréal": "QC", "quebec city": "QC", "laval": "QC",
          "gatineau": "QC", "winnipeg": "MB", "regina": "SK", "saskatoon": "SK", "halifax": "NS",
          "fredericton": "NB", "moncton": "NB", "saint john": "NB", "st. john's": "NL",
          "charlottetown": "PE", "whitehorse": "YT", "yellowknife": "NT"}
# "Calgary, AB" / "Calgary, AB, CAN". No US state shares a Canadian province code.
# City names that also exist outside Canada: only count them when the posting says Canada/province.
AMBIGUOUS = {"london", "richmond", "victoria", "hamilton", "waterloo", "burlington", "surrey",
             "halifax", "laval", "kingston", "windsor", "cambridge", "oakville", "saint john"}
ABBR_RE = re.compile(r",\s*(" + "|".join(PROVINCES) + r")\b")


def parse_canada(location):
    """Return (provinces, cities) for the Canadian parts of a location string; empty if none."""
    provs, cities = set(), set()
    for part in re.split(r"[;|•]| / | or ", location):
        p = part.strip()
        low = p.lower()
        if not p or "united states" in low:  # e.g. "La Canada, CA, United States"
            continue
        prov = None
        m = ABBR_RE.search(p)  # first, so "Fort Saskatchewan, AB" is Alberta
        if m:
            prov = PROVINCES[m.group(1)]
        else:
            for nm, full in NAME_TO_PROV.items():
                if re.search(rf"\b{nm}\b", low):
                    prov = full
        city = None
        for c, ab in CITIES.items():
            if re.search(rf"\b{re.escape(c)}\b", low):
                if c in AMBIGUOUS and not (prov or "canada" in low or re.search(r"\bCAN\b", p)):
                    continue  # e.g. "London" alone is usually London, UK
                city = {"montréal": "Montreal", "st. john's": "St. John's",
                        "fort mcmurray": "Fort McMurray"}.get(c, c.title())
                prov = prov or PROVINCES[ab]
                break
        is_canada = prov or "canada" in low or re.search(r"\bCAN\b", p)
        if not is_canada:
            continue
        if prov:
            provs.add(prov)
        if m and not city:  # "Fort Saskatchewan, AB": use the town as written
            city = p[:m.start()].split(",")[-1].strip() or None
        if city:
            cities.add(city)
        elif "remote" in low:
            cities.add("Remote")
        if not prov:
            provs.add("Canada-wide / Remote")
    return sorted(provs), sorted(cities)


# ---------------------------------------------------------------- experience level
# Title patterns gathered from Canadian new-grad postings (banks, energy, fintech):
# "New Grad 2027", "Analyst I", "Junior ...", "Graduate Development Program", "Rotational Program",
# "Pathway Program", "Early Career", "Trainee", "Staff Accountant", "Associate, ... New Grad", etc.
INTERN_RE = re.compile(r"\b(intern(ship)?s?|co-?op|student|summer (analyst|associate)|work term|"
                       r"placement|stagiaire|stage)\b", re.I)
ENTRY_RE = re.compile(
    r"\b(new[- ]?grad(uate)?s?|recent grad(uate)?s?|graduate (program|programme|analyst|associate|"
    r"rotational|development|trainee|role|hire|opportunit\w*)|grad(uate)? 20\d\d|20\d\d grad(uate)?|"
    r"entry[- ]level|junior|jr\.?|early[- ]career|early[- ]talent|emerging talent|campus|university (hire|recruit\w*)|"
    r"college hire|rotational|rotation program|development program|leadership development|associate program|"
    r"analyst program|pathway program|accelerat\w* program|trainee|apprentice\w*|"
    r"(analyst|associate|accountant|specialist|representative|advisor|adjudicator|officer|coordinator|"
    r"administrator|technician|consultant|engineer|auditor)[ ,]+(i|1|level (i|1))\b|"
    r"level (i|1)\b|staff accountant|accounting (clerk|assistant)|accounts (payable|receivable) "
    r"(clerk|specialist|assistant)|bookkeeper|bank teller|teller|financial services representative|"
    r"customer service representative|client service associate|personal banking associate|"
    r"débutant|nouveau diplômé|nouveaux diplômés|finissant)\b", re.I)
SENIOR_RE = re.compile(
    r"\b(senior|sr\.?|lead|leader|manager|director|principal|head|chief|vp|vice[- ]president|"
    r"president|partner|executive|architect|expert|supervisor|superintendent|staff (engineer|scientist)|"
    r"(ii|iii|iv|2|3|4)$|(analyst|associate|accountant|specialist|engineer|advisor|officer)[ ,]+(ii|iii|iv|2|3|4)\b|"
    r"level (ii|iii|iv|2|3|4))\b", re.I)
# Bare titles that are usually first-year when nothing says senior: flagged as "possibly".
MAYBE_RE = re.compile(r"\b(analyst|associate|accountant|assistant|clerk|coordinator|representative|"
                      r"administrator|adjudicator|teller|bookkeeper|agent|specialist|advisor)\b", re.I)
DESC_ENTRY_RE = re.compile(
    r"(\b(0|zero|1|one)\s*(\+|-|–|—|to)\s*(1|2|3|one|two|three)?\s*\+?\s*years?|"
    r"less than (1|2|one|two) years?|no (prior |previous )?experience (is )?required|"
    r"new grad(uate)?s?\b|recent(ly)? grad(uated|uate|uates)?|entry[- ]level|early[- ]career|"
    r"graduat(ed|ing) (in|by) (20\d\d|spring|summer|fall|winter|december|may|june)|class of 20\d\d)", re.I)
DESC_SENIOR_RE = re.compile(
    r"\b([3-9]|1[0-9]|three|four|five|six|seven|eight|ten)\s*\+?\s*(-|–|to)?\s*\d*\s*\+?\s*years?\b"
    r"[^.]{0,60}\b(experience|progressive|related|relevant|professional)", re.I)


def experience_level(title, desc):
    """Returns (level, reason). level: 'intern' | 'entry' | 'maybe' | ''."""
    if INTERN_RE.search(title):
        return "intern", "internship / co-op title"
    m = ENTRY_RE.search(title)
    if m and not re.search(r"\b(senior|sr\.?|manager|director|lead|head|principal)\b", title, re.I):
        return "entry", f'title says "{m.group(0)}"'
    if SENIOR_RE.search(title):
        return "", ""
    if desc:
        d = DESC_ENTRY_RE.search(desc)
        if d and not DESC_SENIOR_RE.search(desc):
            return "entry", f'posting says "{d.group(0).strip()}"'
        if DESC_SENIOR_RE.search(desc):
            return "", ""
    if MAYBE_RE.search(title):
        return "maybe", "no seniority in title; check the requirements"
    return "", ""


# ---------------------------------------------------------------- salary

MONEY = r"(?:CA|C|CAD|US)?\s?\$?\s?(\d{1,3}(?:,\d{3})+|\d{2,6}(?:\.\d+)?)\s?([kK])?"
RANGE_RE = re.compile(MONEY + r"\s*(?:CAD|USD)?\s*(?:-|–|—|to|and)\s*(?:CAD|USD)?\s*" + MONEY + r"\s*(CAD|USD)?")
US_RE = re.compile(r"US\$|\bUS\b|USD|United States|U\.S\.|New York|San Francisco|California|Seattle")


def posted_salary(job):
    """The pay the posting itself states, in Canadian dollars, or None."""
    pay = job.get("pay")
    if isinstance(pay, dict) and pay.get("min") and pay.get("currency") == "CAD":
        return {"low": pay["min"], "high": pay.get("max") or pay["min"],
                "unit": "hour" if "hour" in (pay.get("interval") or "") else "year", "kind": "posted"}
    summary = pay if isinstance(pay, str) else ""
    maybe_us = None
    for text in (summary, job.get("desc") or ""):
        for m in RANGE_RE.finditer(text):
            if "$" not in m.group(0) and not re.search(r"salary|pay range|compensation", text[max(0, m.start() - 60):m.start()], re.I):
                continue
            low, high = (float(m.group(i).replace(",", "")) * (1000 if m.group(i + 1) or (i == 1 and m.group(4)) else 1)
                         for i in (1, 3))
            canadian = re.search(r"CAD|CA?\$", m.group(0))
            if not canadian and US_RE.search(text[max(0, m.start() - 120):m.end() + 20]):
                continue
            after = text[m.end():m.end() + 25].lower()
            if 30000 <= low <= high <= 500000:
                found = {"low": low, "high": high, "unit": "year", "kind": "posted"}
                if text is summary and not canadian:  # Ashby writes CA$ for Canadian pay, so a bare $ is probably US
                    maybe_us = maybe_us or found | {"maybe_us": True}
                    continue
                return found
            if 15 <= low <= high <= 150 and ("hour" in after or "/hr" in after):
                return {"low": low, "high": high, "unit": "hour", "kind": "posted"}
    return maybe_us


# Words that don't say what the job is, so they are ignored when comparing job titles.
TITLE_FILLER = set("""a an and the of for in to at with or i ii iii 1 2 3 analyst associate specialist advisor adviser officer
    representative administrator coordinator support assistant bilingual junior jr senior sr intermediate canada canadian remote
    hybrid contract month months year term temporary permanent full time part new grad program team group""".split())
SAME_WORD = {"accountant": "accounting", "accountants": "accounting", "financial": "finance", "underwriter": "underwriting",
             "mortgages": "mortgage", "operation": "operations"}


def title_core(title):
    """The words that say what the job is: 'Bilingual Mortgage Underwriter II' -> {mortgage, underwriting}."""
    words = re.findall(r"[a-z]+|\d+", re.sub(r"\(.*?\)", " ", title.lower()))
    return {SAME_WORD.get(w, w) for w in words if w not in TITLE_FILLER and not w.isdigit()}


def similar_title(a, b):
    """True if at least half of the meaningful words in the two titles are the same."""
    a, b = title_core(a), title_core(b)
    return bool(a and b) and len(a & b) / len(a | b) >= 0.5


def add_estimates(jobs, cfg):
    """Finance jobs with no posted pay get a labelled estimate from jobs with the same or a similar title: a sourced
    reference from config.json, otherwise matching titles at other companies on this page. No match means no estimate."""
    posted = [j for j in jobs if j["finance"] and (j.get("salary") or {}).get("kind") == "posted"
              and j["salary"]["unit"] == "year" and not j["salary"].get("maybe_us")]
    for j in jobs:
        if j.get("salary") or not j["finance"]:
            continue
        intern = j["level"] == "intern"  # students are only compared with students
        ref = next((r for r in cfg.get("salary_references") or []
                    if bool(r.get("intern")) == intern and has_word(j["title"], r["words"])
                    and (not r.get("province") or r["province"] in j["provinces"])), None)
        if ref:
            j["salary"] = {"low": ref["low"], "high": ref["high"], "unit": ref.get("unit", "year"), "kind": "estimate",
                           "basis": ref["basis"], "source": ref["source"]}
            continue
        like = [p for p in posted if p["company"] != j["company"] and (p["level"] == "intern") == intern
                and similar_title(p["title"], j["title"])]
        if like:
            first = like[0]
            j["salary"] = {"low": round(median(p["salary"]["low"] for p in like), -3),
                           "high": round(median(p["salary"]["high"] for p in like), -3), "unit": "year", "kind": "estimate",
                           "basis": f"{first['title'].strip()} at {first['company']}"
                                    + (f" and {len(like) - 1} more like it" if len(like) > 1 else ""),
                           "source": first["url"]}


def salary_text(s):
    if not s:
        return ""
    fmt = lambda v: f"${v:,.2f}" if s["unit"] == "hour" else f"${v:,.0f}"
    text = fmt(s["low"]) + ("" if s["low"] == s["high"] else " - " + fmt(s["high"])) + ("/hour" if s["unit"] == "hour" else "")
    if s.get("maybe_us"):
        text += " (probably US$)"
    return text if s["kind"] == "posted" else f"{text} (estimate: {s['basis']})"


# ---------------------------------------------------------------- run

def careers_url(c):
    if c["ats"] == "workday":
        tenant, wd, site = c["token"].split("/")
        return f"https://{tenant}.{wd}.myworkdayjobs.com/en-US/{site}"
    if c["ats"] == "oracle":
        host, site = c["token"].split("/")
        return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/jobs"
    if c["ats"] == "jobbank":
        return f"https://www.jobbank.gc.ca/jobsearch/jobsearch?fprov={c['token']}&sort=D"
    if c["ats"] in ("deloitte_feed", "phenom", "avature"):
        return "https://" + c["token"]
    if c["ats"] in ("successfactors", "eightfold"):
        return "https://" + c["token"].split("/")[0].replace(":", "/") + ("/careers" if c["ats"] == "eightfold" else "/search/")
    if c["ats"] == "workable":
        return f"https://apply.workable.com/{c['token']}/"
    return {"greenhouse": "https://job-boards.greenhouse.io/{}", "lever": "https://jobs.lever.co/{}",
            "ashby": "https://jobs.ashbyhq.com/{}"}[c["ats"]].format(c["token"])


def cache_file(c):
    return CACHE / (re.sub(r"[^a-z0-9]+", "-", c["name"].lower()).strip("-") + ".json")


def load_cache(c):
    f = cache_file(c)
    if not f.exists():
        return None
    data = json.loads(f.read_text(encoding="utf-8"))
    data["age_days"] = (date.today() - date.fromisoformat(data["fetched"][:10])).days
    return data


def pull(company, cfg):
    try:
        found = list(SOURCES[company["ats"]](company["token"], company["name"], cfg))
    except Exception as e:  # one bad board shouldn't stop the run
        return [], (company, str(e))
    before = {j["url"]: j for j in (load_cache(company) or {}).get("jobs", [])}
    for j in found:
        j["salary"] = posted_salary(j) or (before.get(j["url"]) or {}).get("salary")
        if not j.get("posted"):  # no date given: use the day this finder first saw it, and say so
            old = before.get(j["url"]) or {}
            j["posted"] = old.get("posted") or date.today().isoformat()
            j["posted_label"], j["undated"] = "no date given; first seen", True
    CACHE.mkdir(exist_ok=True)
    slim = [j | {"desc": (j.get("desc") or "")[:4000]} for j in found]
    cache_file(company).write_text(json.dumps({"fetched": datetime.now().isoformat(timespec="minutes"),
                                               "jobs": slim}), encoding="utf-8")
    return found, None


def pull_workday(companies, cfg, only_stale=False):
    """One company at a time. After the first rate-limit refusal, stop asking Workday this run."""
    # Companies waiting longest go first, so the same few aren't always the ones left out.
    random.shuffle(companies)
    companies.sort(key=lambda c: (load_cache(c) or {}).get("fetched", ""))
    out, blocked, fetched = [], False, 0
    for c in companies:
        cached = load_cache(c)
        if only_stale and cached and cached["age_days"] == 0:
            out.append((cached["jobs"], None))
            continue
        if blocked:
            out.append(([], (c, "not tried: Workday was refusing requests")))
            continue
        print(f"  checking {c['name']}...")
        found, err = pull(c, cfg)
        if err and "429" in err[1]:
            blocked = True
        fetched += not err
        out.append((found, err))
    return out, fetched


def has_word(title, words):
    """True if any phrase appears at the start of a word: 'audit' matches Auditor.
    A phrase ending in '$' must also end there ('lead$' skips Leader)."""
    return any(re.search(r"(?<!\w)" + re.escape(w.rstrip("$").lower()) + (r"(?!\w)" if w.endswith("$") else ""),
                         title.lower()) for w in words)


def role_groups(title, cfg):
    """The Role type buttons this title belongs under; empty if it isn't a finance/accounting role."""
    if has_word(title, cfg["exclude_title_words"]):
        return []
    found = [g for g, words in cfg["role_groups"].items() if has_word(title, words)]
    other = cfg["other_group"]
    return found or ([other["name"]] if has_word(title, other["words"]) else [])


def is_hidden(job, cfg):
    """True for jobs listed under hide_jobs in config.json (e.g. Neo's mall sales roles)."""
    t = job["title"].lower()
    return any(job["company"] == h["company"] and any(w.lower() in t for w in h["title_contains"])
               for h in cfg.get("hide_jobs") or [])


def write_careers_page(cfg):
    """Make careers.html (links by sector)."""
    known = {c["name"]: careers_url(c) for c in cfg["companies"]}
    sectors = {s: dict(cs) for s, cs in (cfg.get("career_sectors") or {}).items()}
    listed = {n for cs in sectors.values() for n in cs}
    if extra := {n: "" for n in known if n not in listed}:  # companies added to config.json later
        sectors["Other"] = sectors.get("Other", {}) | extra
    data = [{"sector": s, "companies": [{"name": n, "url": u or known[n]}
                                        for n, u in sorted(cs.items(), key=lambda x: x[0].lower()) if u or n in known]}
            for s, cs in sectors.items()]
    template = (HERE / "careers_template.html").read_text(encoding="utf-8")
    payload = json.dumps(data).replace("</", "<\\/")
    (HERE / "careers.html").write_text(template.replace("/*DATA*/null", payload), encoding="utf-8")


def main():
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    if "--careers" in sys.argv:  # only remake the careers page; no searching
        write_careers_page(cfg)
        webbrowser.open((HERE / "careers.html").as_uri())
        return
    seen = set(json.loads(SEEN.read_text())) if SEEN.exists() else set()
    max_age = cfg.get("max_age_days", 183)
    cutoff = (date.today() - timedelta(days=max_age)).isoformat()

    fast = [c for c in cfg["companies"] if c["ats"] != "workday"]
    slow = [c for c in cfg["companies"] if c["ats"] == "workday"]
    if REBUILD:
        results = []
        for c in fast + slow:
            cached = load_cache(c)
            fresh = cached and cached["age_days"] == 0
            results.append((cached["jobs"], None) if fresh else ([], (c, "no results saved today")))
        wd = []
    elif RETRY:
        # use this morning's results for everything else; only ask Workday again
        results = [((load_cache(c) or {}).get("jobs", []), None) for c in fast]
        wd, fetched = pull_workday(slow, cfg, only_stale=True)
        if not fetched:
            print("Workday still refusing (or already up to date); results page left as is.")
            return
    else:
        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(lambda c: pull(c, cfg), fast))
        wd, fetched = pull_workday(slow, cfg)
    results += wd

    jobs, errors, urls, stale = [], [], set(), []
    for found, err in results:
        if err:
            errors.append(err)
            cached = load_cache(err[0])
            if cached and cached["age_days"] <= CACHE_DAYS:
                found = cached["jobs"]  # last good results, so the page isn't empty
                stale.append(err[0]["name"])
        for j in found:
            j = dict(j)
            if is_hidden(j, cfg):
                continue
            if j["url"] in urls or (j["posted"] and j["posted"] < cutoff):
                continue
            provs, cities = parse_canada(j["location"])
            multi = re.fullmatch(r"\d+ Locations", j["location"].strip())
            if not provs and not multi:
                continue  # Canada only
            urls.add(j["url"])
            j["provinces"] = provs or ["Multiple locations (see posting)"]
            j["cities"] = cities
            j["groups"] = role_groups(j["title"], cfg)
            j["finance"] = bool(j["groups"])
            j["level"], j["level_reason"] = experience_level(j["title"], j.pop("desc", ""))
            j["new"] = j["url"] not in seen
            j.setdefault("posted_label", "")
            jobs.append(j)

    add_estimates(jobs, cfg)
    jobs.sort(key=lambda j: j["posted"] or "0", reverse=True)

    fields = ["new", "finance", "groups", "level", "level_reason", "company", "title", "location", "provinces", "cities", "salary", "posted", "url"]
    with open(HERE / "results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for j in jobs:
            w.writerow(j | {"provinces": "; ".join(j["provinces"]), "cities": "; ".join(j["cities"]),
                            "groups": "; ".join(j["groups"]), "salary": salary_text(j.get("salary"))})

    skipped = [{"name": c["name"] + (" (showing last saved jobs)" if c["name"] in stale else ""),
                "url": careers_url(c)} for c, _ in errors]
    manual = [{"name": n, "url": u} for n, u in (cfg.get("check_by_hand") or {}).items()]
    payload = json.dumps({"jobs": jobs, "groups": list(cfg["role_groups"]) + [cfg["other_group"]["name"]], "skipped": skipped, "manual": manual,
                          "today": date.today().isoformat(), "maxAge": max_age}).replace("</", "<\\/")
    template = (HERE / "results_template.html").read_text(encoding="utf-8")
    (HERE / "results.html").write_text(template.replace("/*DATA*/null", payload), encoding="utf-8")

    write_careers_page(cfg)

    SEEN.write_text(json.dumps(sorted(seen | urls)))
    if "--open" in sys.argv or (RETRY and fetched):
        webbrowser.open((HERE / "results.html").as_uri())
    print(f"{len(jobs)} jobs in Canada from the last {max_age} days "
          f"({sum(j['finance'] for j in jobs)} finance, "
          f"{sum(j['level'] == 'entry' for j in jobs)} first-year, "
          f"{sum(j['level'] == 'maybe' for j in jobs)} possibly first-year, "
          f"{sum(j['level'] == 'intern' for j in jobs)} intern/co-op, {sum(j['new'] for j in jobs)} new) -> {HERE / 'results.html'}")
    for c, e in errors:
        print(f"  skipped {c['name']}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
