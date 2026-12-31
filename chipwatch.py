#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chipwatch — מוניטור משרות סטודנט / VLSI / שבבים בישראל
=====================================================
מריץ סריקה מול מערכות הגיוס הרשמיות של החברות, מזהה משרות חדשות/נסגרות,
מעדכן דוח HTML "חי" ושולח התראה (ntfy / Telegram / Discord / Slack / אימייל).

תלויות: סטנדרט בלבד (Python 3.8+). אין pip install.

שימוש:
    python3 chipwatch.py                # סריקה + דוח + התראה (אם יש חדש)
    python3 chipwatch.py --init         # בניית Baseline בלי שליחת התראה
    python3 chipwatch.py --dry-run      # הצגת חדשות בלי עדכון DB
    python3 chipwatch.py --test-notify  # בדיקת ערוץ ההתראה
    python3 chipwatch.py --verbose
"""

import json, os, re, sys, time, html, smtplib, datetime, argparse
import urllib.request, urllib.error, urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.mime.text import MIMEText
from email.header import Header

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH      = os.path.join(HERE, "data", "jobs_db.json")
LOG_PATH     = os.path.join(HERE, "data", "history.log")
REPORT_PATH  = os.path.join(HERE, "report.html")
DIGEST_PATH  = os.path.join(HERE, "LATEST.md")
CONFIG_PATH  = os.path.join(HERE, "config.json")
SOURCE_HEALTH_PATH = os.path.join(HERE, "data", "source_health.json")
# The pending push, written by the scan and sent by --notify-only once GitHub
# Pages is confirmed to be serving THIS report. Without the hand-off the link in
# the alert would open the previous scan's page for a minute or two.
LAST_DIGEST_PATH = os.path.join(HERE, "data", "last_digest.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")

# --------------------------------------------------------------------------- #
# Time zone — EVERY user-facing timestamp must be Israel wall-clock time.
# The scanner runs on GitHub Actions, whose clock is UTC. Using the runner's
# naive local time made every report and alert read 3 hours behind reality
# (IDT = UTC+3 in summer, IST = UTC+2 in winter), which is exactly the kind of
# thing that makes a "live" report look stale. zoneinfo handles DST for us;
# the fixed-offset fallback only kicks in on images without tzdata.
# --------------------------------------------------------------------------- #
def _israel_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("Asia/Jerusalem")
    except Exception:
        # No tzdata. Approximate: Israel is UTC+2 with DST roughly late March to
        # late October. Better an occasionally-1h-off offset than always UTC.
        u = datetime.datetime.now(datetime.timezone.utc)
        dst = (u.month > 3 or (u.month == 3 and u.day >= 23)) and \
              (u.month < 10 or (u.month == 10 and u.day <= 27))
        return datetime.timezone(datetime.timedelta(hours=3 if dst else 2),
                                 "IDT" if dst else "IST")

IL_TZ = _israel_tz()

def now_il():
    """Current Israel time, DST-aware. Use this for anything the user reads."""
    return datetime.datetime.now(datetime.timezone.utc).astimezone(IL_TZ)

# NOTE: word boundaries are mandatory — without them "custOMER" matches "omer",
# "LOnDON" matches "lod", etc. (bug found in production; do not remove \b).
IL_CITIES = (r"(\bisrael\b|\bhaifa\b|\btel[- ]aviv\b|\byokneam\b|\byoqneam\b|\bjerusalem\b|"
             r"\bpetah\b|\bra'?anana\b|\bbeer[- ]sheva\b|\bhod[- ]hasharon\b|\bcaesarea\b|"
             r"\bkesariya\b|\bkfar\b|\bnetanya\b|\bherzliyya\b|\bherzliya\b|\bramat[- ]gan\b|"
             r"\bkiryat\b|\bqiryat\b|\byavne\b|\bness?[- ]ziona\b|\brosh[- ]ha[' -]?ayin\b|\bairport city\b|"
             r"\bmodi'?in\b|\bholon\b|\bbnei[- ]brak\b|\bramat[- ]ha[- ]?sharon\b|\bor[- ]yehuda\b|"
             r"\byakum\b|\bashdod\b|\bashkelon\b|\bkarmiel\b|"
             r"\bgivatayim\b|\bmigdal\b|\brehovot\b|\blod\b|\bomer\b|\btefen\b|\bnetter\b)")

# Part-time-compatible markers ONLY. Deliberately excludes junior/graduate/new-grad:
# those are full-time post-degree roles and the user can only work part-time.
STUDENT_RE = re.compile(r"\b(student|students|intern|interns|internship|co-?op|trainee|" \
                        r"university|campus|part[- ]time)\b|" \
                        r"סטודנט|התמחות|משרת סטודנט|משרה חלקית", re.I)
# Full-time but entry-level: worth showing, worth alerting separately, but the
# user asked to keep "needs a completed degree / full-time" roles OUT of Tier A.
JUNIOR_RE = re.compile(r"\b(junior|jr\.?|graduate|graduates|new[- ]grad|entry[- ]level|" \
                       r"associate engineer|academia|outstanding graduate)\b|" \
                       r"בוגר|הנדסאי", re.I)
CHIP_RE = re.compile(r"(vlsi|chip|silicon|asic|soc\b|rtl|verilog|systemverilog|" \
                     r"verification|physical design|layout|analog|mixed[- ]signal|dft|" \
                     r"fpga|back[- ]end design|design back[- ]end|physical back[- ]end|" \
                     r"sta\b|timing|pdk|serdes|emulation|post[- ]silicon|" \
                     r"post[- ]si\b|pre[- ]silicon|cpu core|pd\b|eda|process node|" \
                     r"rfic|photonic|semiconductor|fabric|tapeout|tape-out|" \
                     # --- added 20.09.2026 after the LinkedIn coverage audit ---
                     r"signal integrity|power integrity|\bsi/pi\b|ic design|circuit design|" \
                     r"chip design|ic package|package design|\bpcb\b|\bcad\b|network[- ]on[- ]chip|" \
                     r"characterization|\bhw\b|hardware validation|" \
                     r"device engineer|process integration|wafer|\bic\b|silicon design|" \
                     r"design engineer|validation engineer|dft engineer|test program|" \
                     r"optical|photon|quantum|electro[- ]optic|rf design|board design)", re.I)
SENIOR_RE = re.compile(r"\b(senior|sr\.?\b|staff|principal|director|manager|lead|expert|" \
                       r"architect|head of|vp)\b", re.I)
# Roles that require a doctorate are out of scope for a 3rd-year BSc student.
PHD_RE = re.compile(r"\b(ph\.?d|phd|doctorate|doctoral|d\.?sc)\b", re.I)
# Student postings that are clearly not engineering/EE — they would otherwise
# flood Tier B (found in the wild: Wix equity comp, PepsiCo metal engineering,
# TopGum customer service, Elbit procurement / industrial engineering).
NOISE_RE = re.compile(r"(equity|compensation|payroll|accounting|finance|legal|attorney|" \
                      r"procurement|purchasing|sales|marketing|customer service|" \
                      r"human resources|\bhr\b|recruit|logistics|supply chain|" \
                      r"רכש|תעשייה וניהול|שיווק|מכירות|משפטים|ראיית חשבון|" \
                      r"הנדסת מתכת|metal engineering|nutrition|nursing|clinical)", re.I)
SW_GENERAL_RE = re.compile(r"\b(software|backend|front[- ]?end|full[- ]?stack|web|mobile|ios|android|" \
                           r"devops|site reliability|sre|it\b|helpdesk|qa automation|data engineer|" \
                           r"machine learning|ai engineer|product manager)\b", re.I)
# LinkedIn spells company names differently than the companies' own ATS
# ("Marvell Technology" vs "Marvell"). Without canonicalisation the same job
# arrives twice and the user gets two alerts for one opening.
COMPANY_ALIAS = {
    "marvell technology": "Marvell", "marvell": "Marvell",
    "amazon web services (aws)": "AWS Annapurna", "amazon web services": "AWS Annapurna",
    "amazon": "AWS Annapurna", "annapurna labs": "AWS Annapurna",
    "nvidia ai": "NVIDIA", "nvidia": "NVIDIA", "mellanox": "NVIDIA",
    "intel corporation": "Intel", "intel": "Intel", "altera": "Altera",
    "apple": "Apple", "qualcomm": "Qualcomm", "micron technology": "Micron",
    "micron": "Micron", "sandisk": "Sandisk", "western digital": "WesternDigital",
    "wdc": "WesternDigital", "cisco": "Cisco", "astera labs": "Astera Labs",
    "google": "Google", "ceva, inc.": "CEVA", "ceva inc.": "CEVA", "ceva": "CEVA",
    "hillcrest labs, acquired by ceva": "CEVA", "hillcrest labs": "CEVA",
    "nextsilicon": "NextSilicon", "tower semiconductor": "Tower Semiconductor",
    "elbit systems israel": "Elbit Systems", "elbit systems": "Elbit Systems",
    "iai - israel aerospace industries": "IAI", "kla": "KLA",
    "synopsys inc": "Synopsys", "synopsys": "Synopsys", "cadence": "Cadence",
    "samsung semiconductor": "Samsung Semiconductor", "nxp semiconductors": "NXP",
    "nxp": "NXP", "renesas electronics": "Renesas", "renesas": "Renesas",
    "texas instruments europe": "Texas Instruments", "texas instruments": "Texas Instruments",
    "infineon technologies": "Infineon", "infineon": "Infineon",
    "siemens eda (siemens digital industries software)": "Siemens EDA",
    "siemens digital industries software": "Siemens EDA", "siemens eda": "Siemens EDA",
    "applied materials - israel": "Applied Materials", "applied materials": "Applied Materials",
    "motorola solutions": "Motorola Solutions", "quantum machines": "Quantum Machines",
    "proteantecs": "proteanTecs", "xsight labs": "Xsight Labs",
    "altair semiconductor": "Altair Semiconductor", "solaredge technologies": "SolarEdge",
    "rafael advanced defense systems": "Rafael", "sequans communications": "Sequans",
    "dialog": "Dialog", "lumentum": "Lumentum", "microsoft": "Microsoft", "ibm": "IBM",
    "mobileye": "Mobileye", "align technology": "Align Technology",
    "kornit digital": "Kornit Digital", "drs rada technologies": "DRS RADA",
    "get sat": "Get SAT", "quamcore": "QuamCore", "axon": "Axon",
    # punctuation-free variants (second lookup pass in canon_company)
    "ceva inc": "CEVA", "hillcrest labs acquired by ceva": "CEVA",
    "amazon web services aws": "AWS Annapurna",
    "iai israel aerospace industries": "IAI",
    "siemens eda siemens digital industries software": "Siemens EDA",
    "applied materials israel": "Applied Materials",
    "drs rada": "DRS RADA", "tower semiconductor": "Tower Semiconductor",
}
def canon_company(name):
    raw = re.sub(r"\s+", " ", (name or "?").strip())
    k = raw.lower().rstrip(" .,")
    if k in COMPANY_ALIAS:
        return COMPANY_ALIAS[k]
    # Second pass with punctuation removed — ".strip(' .,')" eats the trailing dot
    # of names like "Ceva, Inc.", which made the alias miss and the same company
    # show up twice under two different spellings.
    for variant in (re.sub(r"[.,]", "", k).strip(), re.sub(r"[^a-z0-9 ]", "", k).strip()):
        if variant in COMPANY_ALIAS:
            return COMPANY_ALIAS[variant]
    return raw

# LinkedIn titles arrive dirty in two reproducible ways:
#   * a trailing internal requisition id  — "סטודנט/ית לאדמיניסטרציה [76048394]"
#   * the title duplicated verbatim       — "Chip Design Student, Chip Design Student"
# Both defeat the (company, normalised-title) dedupe, so the same opening is
# stored twice and alerts twice.
_TAIL_ID = re.compile(r"\s*\[\d{4,}\]\s*$")
_DUP_TITLE = re.compile(r"^(.{6,}?)\s*[,·|]\s*\1$")
def clean_title(t):
    t = (t or "").strip()
    t = _TAIL_ID.sub("", t).strip()
    m = _DUP_TITLE.match(t)
    if m:
        t = m.group(1).strip()
    return re.sub(r"\s{2,}", " ", t)

def he_count(n, one, many):
    """Hebrew takes no plural after 1 — '1 משרות חדשות' reads wrong."""
    return f"משרה {one}" if n == 1 else f"{n} משרות {many}"


# LinkedIn writes "Tel Aviv-Yafo, Tel Aviv District, Israel". In a push
# notification that burns the byte budget for no benefit — keep the city only.
def short_loc(loc):
    loc = (loc or "").strip()
    if not loc:
        return ""
    first = loc.split(",")[0].strip()
    return first or loc

def normalize_location(loc):
    loc = re.sub(r"\s+", " ", (loc or "").strip())
    if not loc:
        return ""
    repl = {
        "Tel Aviv-Yafo": "Tel Aviv",
        "Tel Aviv District": "Tel Aviv",
        "Israel": "ישראל",
    }
    for src, dst in repl.items():
        loc = loc.replace(src, dst)
    parts, seen = [], set()
    for p in [x.strip() for x in loc.split(",") if x.strip()]:
        k = p.lower()
        if k in seen:
            continue
        seen.add(k)
        parts.append(p)
    return ", ".join(parts)

# --------------------------------------------------------------------------- #
# Where the live report can actually be opened.
#
# A link into the repo is NOT enough: raw.githubusercontent.com serves .html as
# text/plain with X-Content-Type-Options: nosniff (verified 20.09.2026), so the
# phone shows source code, and github.com/blob renders it as source too. Only
# GitHub Pages serves it as a real page, so that is the primary; htmlpreview is
# the zero-setup fallback until Pages is switched on.
# --------------------------------------------------------------------------- #
def resolve_report_url(cfg, run_id=""):
    r = cfg.get("report", {})
    cands = []
    if r.get("pages_url"):
        cands.append(r["pages_url"])
    if r.get("preview_url"):
        cands.append(r["preview_url"])
    if not cands:
        return r.get("pages_url") or ""
    for u in cands:
        try:
            req = urllib.request.Request(u, method="GET", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=12) as resp:
                ct = (resp.headers.get("Content-Type") or "").lower()
                if resp.status == 200 and "html" in ct:
                    return u
        except Exception:
            continue
    # Nothing verified reachable. Return "" rather than guessing: a private repo
    # makes both Pages and htmlpreview 404, and a dead link in the alert is worse
    # than no link — the report is attached to the message anyway.
    return ""

# How many consecutive scans a job may be missing before we call it closed.
CLOSE_GRACE = 3

PIPELINE_MARKERS = [
    "this posting is to advertise potential job opportunities",
    "this exact role may not be open today",
    "we are proactively trying to find candidates",
    "position may not be available at this time",
    "שמירת קורות חיים",
]

# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_get(url, timeout=30, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

def http_post_json(url, payload, timeout=30):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": UA, "Content-Type": "application/json",
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

def safe(fn, *a, **kw):
    """Run a source function, never let one failure kill the scan."""
    try:
        return fn(*a, **kw)
    except Exception as e:
        print(f"    ! source error in {fn.__name__}: {type(e).__name__}: {e}", file=sys.stderr)
        return []

# --------------------------------------------------------------------------- #
# Source adapters — each returns list of job dicts
# --------------------------------------------------------------------------- #
def src_workday(name, company, host, tenant, site, queries, base):
    """Workday CXS search API (Marvell, Intel...)."""
    jobs, seen = [], set()
    for q in queries:
        offset = 0
        while offset < 1000:
            try:
                d = json.loads(http_post_json(
                    f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                    {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": q}))
            except urllib.error.HTTPError as e:
                if e.code in (405, 422, 403):
                    print(f"    ! {name}: Workday API blocked (HTTP {e.code})")
                raise
            posts = d.get("jobPostings", [])
            if not posts:
                break
            for j in posts:
                # NOTE: multi-site reqs show locationsText="2 Locations" and hide the
                # actual cities — so also inspect additionalLocations and the URL path.
                loc = j.get("locationsText", "")
                extra = j.get("additionalLocations") or []
                segs = j.get("externalPath", "").split("/")
                path_loc = segs[2].replace("-", " ") if len(segs) > 3 else ""
                if not re.search(IL_CITIES, " ".join([loc] + extra + [path_loc]), re.I):
                    continue
                if re.fullmatch(r"\d+ Locations?", loc) or not loc:
                    # "2 Locations" hides the real city → rebuild from URL path + extras
                    loc = ", ".join([path_loc] + extra) or loc
                key = j["externalPath"]
                if key in seen:
                    continue
                seen.add(key)
                jobs.append({
                    "id": j.get("bulletFields", [None])[0] or key,
                    "key": f"{company}|{key}",
                    "company": company, "title": j["title"], "location": loc,
                    "url": f"{base}{j['externalPath']}",
                    "posted": j.get("postedOn", ""), "hours": "",
                    "source": f"{name}",
                })
            if offset + 20 >= d.get("total", 0):
                break
            offset += 20
    return jobs

def src_apple_newest():
    """Apple: server-rendered search page — the newest ~20 Israel postings."""
    h = http_get("https://jobs.apple.com/en-us/search?location=israel-ISR")
    jobs, seen = [], set()
    for block in re.split(r'<div id="search-search-job-content-', h)[1:]:
        role = block.split('"', 1)[0]
        m = re.search(r'aria-label="See full role description: ([^"]+)"', block)
        if not m or not role:
            continue
        title = html.unescape(m.group(1))
        base = role.split("-")[0]
        if base in seen:
            continue
        seen.add(base)
        link = re.search(r'href="([^"]*/details/[^"?]+)', block)
        hrs = re.search(r'Weekly Hours:</span>\s*<span[^>]*>([^<]+)<', block)
        jobs.append({
            "id": role, "key": f"Apple|{base}", "company": "Apple",
            "title": title, "location": "ישראל (הרצליה / חיפה / ירושלים)",
            "url": "https://jobs.apple.com" + (link.group(1) if link else f"/en-us/details/{role}"),
            "posted": "", "hours": (hrs.group(1).strip() if hrs else ""), "source": "apple",
        })
    return jobs

def src_apple_watchlist(role_ids):
    """Apple: poll known role IDs via the public jobDetails API (catches closures)."""
    jobs = []
    for rid in role_ids:
        try:
            d = json.loads(http_get(f"https://jobs.apple.com/api/v1/jobDetails/{rid}"))["res"]
        except Exception:
            continue  # job no longer exists -> considered closed
        jobs.append({
            "id": rid, "key": f"Apple|{rid.split('-')[0]}", "company": "Apple",
            "title": d.get("postingTitle", ""),
            "location": ", ".join(l["name"] for l in (d.get("localeLocation") or [])),
            "url": f"https://jobs.apple.com/en-us/details/{rid}/{d.get('transformedPostingTitle','')}",
            "posted": d.get("postingDate", ""), "hours": "", "source": "apple-watchlist",
        })
    return jobs

def clean_slug_title(slug):
    """Eightfold URLs repeat the location inside the slug:
       'intern-fy27-ai-driven-test-automation-engineer-hod-hasharon-hod-hasharon-haifa-district-israel'
       → 'Intern FY27 Ai Driven Test Automation Engineer'"""
    parts = slug.split("?")[0].split("-")
    for i in range(3, len(parts)):
        m = re.search(IL_CITIES, " ".join(parts[i:]), re.I)
        if m and m.start() == 0:          # tail starts with a city name → cut
            parts = parts[:i]
            break
    return " ".join(parts).title().replace("Fy", "FY")


def src_eightfold_sitemap(name, company, base, domain):
    """Eightfold-based career sites (Qualcomm, Micron, NVIDIA/jobs.nvidia.com)."""
    xml = http_get(f"{base}/careers/sitemap.xml?domain={domain}", timeout=60)
    jobs = []
    for loc in re.findall(r"<loc>(.*?)</loc>", xml):
        if not re.search(IL_CITIES, loc, re.I):
            continue
        slug = loc.rstrip("/").split("/")[-1]
        m = re.match(r"(\d+)-(.+)", slug)
        if not m:
            continue
        jid, title_slug = m.group(1), m.group(2)
        jobs.append({
            "id": jid, "key": f"{company}|{jid}", "company": company,
            "title": clean_slug_title(title_slug),
            "location": "ישראל", "url": loc, "posted": "", "hours": "",
            "source": name,
        })
    return jobs

def src_nvidia_workday_sitemap():
    """NVIDIA Workday sitemap = the 100 newest reqs. Partial coverage — student reqs
    live on Workday whose search API is blocked, so new ones surface here only if
    they appear among the newest 100. Best effort."""
    xml = http_get("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/siteMap.xml", timeout=60)
    jobs = []
    for loc in re.findall(r"<loc>(.*?)</loc>", xml):
        if "Israel" not in loc:
            continue
        slug = loc.rstrip("/").split("/")[-1]
        m = re.search(r"_(JR\d+)", slug)
        if not m:
            continue
        jid = m.group(1)
        title = slug.split("_")[0].replace("-", " ")
        jobs.append({
            "id": jid, "key": f"NVIDIA|{jid}", "company": "NVIDIA", "title": title,
            "location": loc.split("/")[-2] if "/" in loc else "ישראל",
            "url": loc, "posted": "", "hours": "", "source": "nvidia-sitemap (כיסוי חלקי)",
        })
    return jobs

def src_lever(name, company, host="api.eu.lever.co"):
    d = json.loads(http_get(f"https://{host}/v0/postings/{company}?mode=json"))
    jobs = []
    for j in d:
        loc = j.get("categories", {}).get("location", "")
        if not re.search(IL_CITIES, loc, re.I):
            continue
        jobs.append({
            "id": j.get("id", ""), "key": f"{company}|{j.get('id','')}",
            "company": company, "title": j.get("text", ""), "location": loc,
            "url": j.get("hostedUrl", ""), "posted": "", "hours": "",
            "commitment": j.get("categories", {}).get("commitment", ""),
            "source": name,
        })
    return jobs

def src_smartrecruiters(name, company):
    jobs, off = [], 0
    while off < 800:
        d = json.loads(http_get(
            f"https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=100&offset={off}"))
        content = d.get("content", [])
        if not content:
            break
        for p in content:
            loc = p.get("location", {})
            city, country = str(loc.get("city", "")), str(loc.get("country", ""))
            if not (re.search(IL_CITIES, city, re.I) or country.upper() in ("IL", "ISR")):
                continue
            jobs.append({
                "id": p.get("id", ""), "key": f"{company}|{p.get('id','')}",
                "company": company, "title": p.get("name", ""), "location": city,
                "url": f"https://jobs.smartrecruiters.com/{company}/{p.get('id','')}",
                "posted": (p.get("releasedDate") or "")[:10], "hours": "", "source": name,
            })
        off += 100
        if len(jobs) + off >= d.get("totalFound", 0) + 100:
            break
    return jobs

def src_career_sitemap(name, company, sitemap_url, must_contain=None):
    """Fallback parser for career sitemaps of companies without open ATS APIs."""
    xml = http_get(sitemap_url, timeout=60)
    jobs = []
    must = [str(x).lower() for x in (must_contain or []) if str(x).strip()]
    for loc in re.findall(r"<loc>(.*?)</loc>", xml):
        low = loc.lower()
        if must and not any(m in low for m in must):
            continue
        if not re.search(IL_CITIES, loc, re.I):
            continue
        slug = loc.rstrip("/").split("/")[-1]
        jobs.append({
            "id": slug, "key": f"SITEMAP:{company}|{slug}",
            "company": company, "title": clean_slug_title(slug),
            "location": "ישראל", "url": loc, "posted": "", "hours": "",
            "source": name,
        })
    return jobs

def src_cisco_sitemap():
    """Cisco (Phenom) — also detects 'pipeline'/CV-collection postings."""
    jobs = []
    for i in (1, 2, 3):
        try:
            xml = http_get(f"https://careers.cisco.com/global/en/sitemap{i}.xml", timeout=60)
        except Exception:
            continue
        for loc in re.findall(r"<loc>(.*?)</loc>", xml):
            if not re.search(IL_CITIES, loc, re.I):
                continue
            slug = loc.rstrip("/").split("/")[-1]
            jobs.append({
                "id": loc.split("/")[-2], "key": f"Cisco|{slug}", "company": "Cisco",
                "title": slug.replace("-", " "), "location": "ישראל",
                "url": loc, "posted": "", "hours": "", "source": "cisco",
            })
    return jobs

# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #
# Core semiconductor employers: a student posting here is domain-relevant even
# when the title itself has no hardware keyword (e.g. "Data Science Student" at Intel).
CHIP_CORE_COMPANIES = {
    "Intel", "Marvell", "Apple", "Qualcomm", "NVIDIA", "Cisco", "Micron", "Sandisk",
    "WesternDigital", "Astera Labs", "Altera", "CEVA", "NextSilicon", "Tower Semiconductor",
    "Synopsys", "Cadence", "Siemens EDA", "Mobileye", "AWS Annapurna",
    "Samsung Semiconductor", "NXP", "Renesas", "Texas Instruments", "Infineon",
    "Applied Materials", "KLA", "AMD", "Broadcom", "Dialog", "Sequans", "Altair Semiconductor",
    "Xsight Labs", "proteanTecs", "Quantum Machines",
}
# NOTE: Elbit / IAI / Rafael are deliberately NOT here. They are defence
# contractors, not semiconductor employers — listing them promoted pure junk to
# Tier B ("IAI סטודנט/ית לאדמיניסטרציה", "Elbit Software Engineer Student").
# Their genuinely electrical postings still reach Tier B via EE_RE on the title
# ("Student Hardware Engineer", "Electrical Engineering Intern", "Control and Servo").
# NOTE: Google / Microsoft / IBM are deliberately NOT in this set. They do design
# silicon, but their Israeli *student* postings are overwhelmingly software, and
# listing them here promoted "Microsoft Software Engineering INTERN" to Tier B.
# Their genuine silicon roles still reach Tier J via JUNIOR_RE + CHIP_RE on the
# title (e.g. "Junior SoC IP Design Engineer, Google Cloud").
# Hardware/EE adjacency — lets a student role at a non-chip employer (Elbit, IAI,
# Rafael, Kornit) still reach Tier B when the work itself is electrical/optical.
EE_RE = re.compile(r"(electrical|electronic|hardware|\bhw\b|embedded|firmware|" \
                   r"electro[- ]optic|optic|optical|photon|physics|device|semiconductor|" \
                   r"wafer|\bpcb\b|circuit|\brf\b|sensor|imaging|radar|lidar|quantum|" \
                   r"control|signal|validation|characterization|\blab\b|device engineer|" \
                   r"חשמל|אלקטרוניקה|חומרה|אופטרוניקה|פיזיקה)", re.I)

# --------------------------------------------------------------------------- #
# LinkedIn guest search — the coverage net.
#
# Most of the Israeli chip industry has no ATS API we can reach: AWS Annapurna,
# Astera Labs, Altera, Google silicon, Texas Instruments, Infineon, Elbit, IAI,
# Tower, CEVA, Xsight, proteanTecs, Quantum Machines... LinkedIn's public guest
# endpoint returns real job cards with no authentication and covers them all —
# a single adapter reached 115 employers / 370 Israel postings in testing.
#
# Two hard-won constraints, both verified empirically on 20.09.2026:
#   * f_E (experience level) and f_JT (job type) are SILENTLY IGNORED by the
#     guest endpoint — byte-identical results with and without them. Only f_TPR
#     (time-posted-range) is honoured, so recency is filtered server-side and
#     relevance must be filtered here by title.
#   * It rate-limits: 25 back-to-back requests produced 9 failures. LI_DELAY
#     must stay around 1.5-2s, with backoff on 429/999.
#
# LinkedIn is an aggregator: it has no weekly-hours field, and postings there
# can lag the employer's own ATS. Jobs found only here are marked
# source="LinkedIn (מאגד)" so the report can flag them as secondary evidence.
# --------------------------------------------------------------------------- #
LI_BASE    = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LI_DELAY   = 1.6
LI_TPR     = "r2592000"          # last 30 days — kills the stale-ad problem
LI_HEADERS = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
              "Accept-Language": "en-US,en;q=0.9",
              "Referer": "https://www.linkedin.com/jobs/search"}

LI_KEYWORDS = [
    "vlsi", "chip design", "physical design", "design verification", "analog design",
    "rtl design", "dft", "asic design", "soc design", "semiconductor", "silicon design",
    "ic layout", "emulation", "post silicon", "serdes", "mixed signal", "ic design",
    "hardware student", "student engineer", "intern hardware", "verification student", "hw student",
    "signal integrity", "power integrity", "board design", "embedded hardware intern",
    "physical design student", "rtl student", "dft student", "verification intern",
    "סטודנט חומרה", "משרת סטודנט", "סטודנט הנדסת חשמל", "סטודנט אלקטרוניקה",
]
LI_COMPANIES = [
    "NVIDIA", "Intel", "Apple", "Qualcomm", "Marvell", "Broadcom", "Amazon Annapurna",
    "Google", "Microsoft", "Cisco", "Mobileye", "Samsung Semiconductor", "NXP",
    "Renesas", "Texas Instruments", "Analog Devices", "Infineon", "Applied Materials",
    "KLA", "Synopsys", "Cadence", "Siemens EDA", "Tower Semiconductor", "Astera Labs",
    "Altera", "Ceva", "NextSilicon", "Hailo", "Vayyar", "Elbit", "Rafael", "IBM",
    "MediaTek", "Micron", "Sandisk", "Sequans", "Altair Semiconductor", "SolarEdge",
    "Quantum Machines", "proteanTecs", "Xsight", "IAI",
]
LI_BACKFILL_QUERIES = [
    "silicon student israel", "vlsi student israel", "asic intern israel",
    "soc verification intern israel", "physical design intern israel",
    "rfic intern israel", "hardware validation student israel",
]

def _uniq_keep_order(items):
    out, seen = [], set()
    for x in items:
        s = re.sub(r"\s+", " ", str(x or "").strip())
        if not s:
            continue
        k = s.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
    return out

def _li_fetch(url, tries=3):
    for a in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **LI_HEADERS})
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.status, r.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            if e.code in (429, 999):
                time.sleep(5 * (a + 1)); continue
            return e.code, ""
        except Exception:
            time.sleep(2 * (a + 1))
    return None, ""

def _li_parse(page):
    out = []
    for blk in re.split(r'(?=<div class="base-card)', page):
        m = re.search(r'data-entity-urn="urn:li:jobPosting:(\d+)"', blk)
        if not m:
            continue
        def g(pat):
            r = re.search(pat, blk, re.S)
            return html.unescape(re.sub(r"\s+", " ", r.group(1))).strip() if r else ""
        title = g(r'base-search-card__title[^>]*>([^<]+)')
        if not title:
            continue
        out.append({
            "id": m.group(1),
            "title": title,
            "company": g(r'hidden-nested-link"[^>]*>([^<]+)'),
            "location": g(r'job-search-card__location[^>]*>([^<]+)'),
            "posted": g(r'datetime="([^"]+)"'),
            # NOTE: the anchor carries extra utility classes between the class name
            # and the quote — `base-card__full-link"` alone matches nothing.
            "url": g(r'base-card__full-link[^"]*"\s+href="([^"]+)"').split("?")[0],
        })
    return out

def _li_query(params):
    p = {"location": "Israel", "f_TPR": LI_TPR}
    p.update(params)
    st, page = _li_fetch(LI_BASE + "?" + urllib.parse.urlencode(p))
    return _li_parse(page) if st == 200 else []

def src_linkedin(cfg=None):
    cov = (cfg or {}).get("coverage", {})
    li_cfg = cov.get("linkedin", {})
    keywords = _uniq_keep_order(LI_KEYWORDS + li_cfg.get("extra_keywords", []))
    companies = _uniq_keep_order(
        LI_COMPANIES + li_cfg.get("extra_companies", []) + cov.get("must_cover_companies", [])
    )
    backfill_queries = _uniq_keep_order(LI_BACKFILL_QUERIES + li_cfg.get("backfill_queries", []))
    starts = [int(s) for s in li_cfg.get("starts", [0, 10, 20])]
    seen, out = {}, []
    def absorb(items):
        for j in items:
            if j["id"] in seen:
                continue
            seen[j["id"]] = True
            out.append({
                "id": j["id"], "key": f"LI|{j['id']}",
                "company": canon_company(j["company"]), "title": j["title"],
                "location": j["location"], "url": j["url"], "posted": j["posted"],
                "hours": "", "source": "LinkedIn (מאגד)",
            })
    for kw in keywords:
        for start in starts:
            got = _li_query({"keywords": kw, "start": start})
            absorb(got)
            if not got:
                break
            time.sleep(LI_DELAY)
    for co in companies:
        for term in ("student", "intern"):
            for start in starts:
                got = _li_query({"keywords": f"{co} {term}", "start": start})
                # keep only cards that really belong to the company we asked for
                token = co.split()[0].lower()
                got = [g for g in got
                       if token in (g["company"] or "").lower() or token in g["title"].lower()]
                absorb(got)
                if not got:
                    break
                time.sleep(LI_DELAY)
    for q in backfill_queries:
        for start in starts:
            got = _li_query({"keywords": q, "start": start})
            absorb(got)
            if not got:
                break
            time.sleep(LI_DELAY)
    return out

# --------------------------------------------------------------------------- #
# Generic ATS adapters. Adding a company is one list entry, not new code.
# Verified live on 20.09.2026: Astera Labs (Greenhouse) alone contributed
# "Physical Design Student" in Tel Aviv — a Tier-A role no other source had.
# --------------------------------------------------------------------------- #
GREENHOUSE_BOARDS = ["asteralabs", "lattice", "tenstorrent", "flex"]
ASHBY_BOARDS      = ["sierra", "cerebras", "etched", "sela", "axelera"]
WORKABLE_BOARDS   = []
LEVER_BOARDS      = ["mobileye"]

def src_greenhouse(slug):
    d = json.loads(http_get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"))
    jobs = []
    for p in d.get("jobs", []):
        loc = p.get("location", {})
        loc = loc.get("name", "") if isinstance(loc, dict) else str(loc)
        if not re.search(IL_CITIES, loc, re.I):
            continue
        jobs.append({
            "id": str(p.get("id", "")), "key": f"GH:{slug}|{p.get('id','')}",
            "company": canon_company(str(p.get("company_name") or slug).replace("-", " ").title()),
            "title": p.get("title", ""), "location": loc,
            "url": p.get("absolute_url", ""), "posted": (p.get("updated_at") or "")[:10],
            "hours": "", "source": f"Greenhouse ({slug})",
        })
    return jobs

def src_ashby(slug):
    d = json.loads(http_get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}"))
    jobs = []
    for p in d.get("jobs", []):
        locs = ", ".join((l.get("location") or "") for l in (p.get("locations") or []))
        loc = locs or str(p.get("location", ""))
        if not re.search(IL_CITIES, loc, re.I):
            continue
        jobs.append({
            "id": str(p.get("id", "")), "key": f"ASHBY:{slug}|{p.get('id','')}",
            "company": canon_company(slug.title()), "title": p.get("title", ""),
            "location": loc, "url": p.get("jobUrl") or p.get("applyUrl") or "",
            "posted": (p.get("publishedAt") or "")[:10], "hours": "",
            "source": f"Ashby ({slug})",
        })
    return jobs

def src_workable(slug):
    d = json.loads(http_get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}"))
    jobs = []
    for p in d.get("jobs", []):
        loc = f"{p.get('city','')}, {p.get('country','')}"
        if not re.search(IL_CITIES, loc, re.I):
            continue
        jobs.append({
            "id": str(p.get("id", "")), "key": f"WORKABLE:{slug}|{p.get('shortcode','')}",
            "company": canon_company(str(d.get("name") or slug).title()),
            "title": p.get("title", ""), "location": loc,
            "url": p.get("url", ""), "posted": (p.get("published") or "")[:10],
            "hours": "", "source": f"Workable ({slug})",
        })
    return jobs


def classify(job):
    t = job["title"]
    job["is_student"] = bool(STUDENT_RE.search(t)) or job.get("commitment") == "Student"
    job["is_chip"]    = bool(CHIP_RE.search(t))
    job["is_senior"]  = bool(SENIOR_RE.search(t))
    job["is_junior"]  = bool(JUNIOR_RE.search(t))
    job["phd_only"]   = bool(PHD_RE.search(t))
    job["noise"]      = bool(NOISE_RE.search(t))
    co = job.get("company", "?")
    job["core_chip_company"] = co in CHIP_CORE_COMPANIES
    job["is_sw_general"] = bool(SW_GENERAL_RE.search(t)) and not bool(CHIP_RE.search(t) or EE_RE.search(t))
    job["ee_adjacent"] = bool(EE_RE.search(t)) or (job["core_chip_company"] and not job["is_sw_general"])

    if job["phd_only"]:
        # Requires a doctorate — out of scope for a 3rd-year BSc student.
        job["tier"], job["tier_label"] = "P", "דורש דוקטורט — לא מתאים"
    elif job["noise"]:
        job["tier"], job["tier_label"] = "D", "לא רלוונטי"
    elif job["is_student"] and job["is_chip"] and not job["is_senior"]:
        job["tier"], job["tier_label"] = "A", "מתאים ישירות"
    elif job["is_student"] and job["ee_adjacent"] and not job["is_senior"]:
        job["tier"], job["tier_label"] = "B", "סטודנט — לא תכנון שבבים"
    elif job["is_junior"] and job["is_chip"] and not job["is_senior"]:
        # Full-time entry-level: real chip work, but needs the degree in hand.
        job["tier"], job["tier_label"] = "J", "ג'וניור — משרה מלאה/דורש תואר"
    elif job["is_chip"] and not job["is_senior"]:
        job["tier"], job["tier_label"] = "C", "לא מסומן סטודנט"
    else:
        job["tier"], job["tier_label"] = "D", "לא רלוונטי"
    return job

def mark_pipeline(job):
    """Cisco-style 'advertise potential opportunities' postings."""
    if job["company"] != "Cisco":
        return False
    try:
        h = http_get(job["url"], timeout=25)
        low = h.lower()
        return any(m in low for m in PIPELINE_MARKERS)
    except Exception:
        return False

# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_db():
    if os.path.exists(DB_PATH):
        with open(DB_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}

def load_source_health():
    if os.path.exists(SOURCE_HEALTH_PATH):
        with open(SOURCE_HEALTH_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_source_health(health):
    os.makedirs(os.path.dirname(SOURCE_HEALTH_PATH), exist_ok=True)
    with open(SOURCE_HEALTH_PATH, "w", encoding="utf-8") as f:
        json.dump(health, f, ensure_ascii=False, indent=1)

def coverage_audit(jobs, status, cfg, health_prev):
    cov = cfg.get("coverage", {})
    tier1 = [canon_company(x) for x in cov.get("tier1_companies", [])]
    must_cover = [canon_company(x) for x in cov.get("must_cover_companies", [])]
    min_direct = int(cov.get("min_active_direct_sources", 0) or 0)
    weak_threshold = int(cov.get("weak_source_threshold", 1) or 1)
    zero_streak_limit = int(cov.get("critical_zero_streak_limit", 2) or 2)
    weak_streak_limit = int(cov.get("critical_weak_streak_limit", 3) or 3)
    critical_sources = set(cov.get("critical_sources", []))

    direct_status = {k: v for k, v in status.items() if "LinkedIn (מאגד" not in k}
    active_direct = sum(1 for v in direct_status.values() if v > 0)
    active_ok = (active_direct >= min_direct) if min_direct else True

    present_companies = {canon_company(j.get("company")) for j in jobs if j.get("tier") != "D"}
    missing_tier1 = sorted([c for c in tier1 if c not in present_companies])
    missing_must_cover = sorted([c for c in must_cover if c not in present_companies])

    company_coverage = {}
    for j in jobs:
        if j.get("tier") == "D":
            continue
        co = canon_company(j.get("company"))
        row = company_coverage.setdefault(co, {"direct": 0, "linkedin": 0, "total": 0})
        if str(j.get("source", "")).startswith("LinkedIn"):
            row["linkedin"] += 1
        else:
            row["direct"] += 1
        row["total"] += 1

    health = {}
    weak_or_zero_critical = []
    for src, cnt in sorted(direct_status.items()):
        prev = health_prev.get(src, {})
        zero_streak = (prev.get("zero_streak", 0) + 1) if cnt == 0 else 0
        weak_streak = (prev.get("weak_streak", 0) + 1) if cnt <= weak_threshold else 0
        health[src] = {"last_count": cnt, "zero_streak": zero_streak, "weak_streak": weak_streak}
        if src in critical_sources and (zero_streak >= zero_streak_limit or weak_streak >= weak_streak_limit):
            weak_or_zero_critical.append((src, cnt, zero_streak, weak_streak))

    alerts = []
    if not active_ok and min_direct:
        alerts.append(f"⚠️ כיסוי ישיר חלש: {active_direct}/{len(direct_status)} מקורות ישירים פעילים "
                      f"(יעד מינימום: {min_direct})")
    if missing_tier1:
        alerts.append("⚠️ חברות Tier-1 שלא הופיעו בריצה: " + ", ".join(missing_tier1))
    if missing_must_cover:
        alerts.append("🚨 חברות חובה שלא הופיעו בריצה: " + ", ".join(missing_must_cover))
    if weak_or_zero_critical:
        alerts.append("⚠️ מקורות קריטיים חלשים/ריקים ברצף: " +
                      "; ".join(f"{s} (count={c}, zero_streak={z}, weak_streak={w})"
                                for s, c, z, w in weak_or_zero_critical))
    return {
        "active_direct": active_direct,
        "total_direct": len(direct_status),
        "min_direct": min_direct,
        "active_ok": active_ok,
        "missing_tier1": missing_tier1,
        "missing_must_cover": missing_must_cover,
        "must_cover_total": len(must_cover),
        "company_coverage": company_coverage,
        "critical_issues": weak_or_zero_critical,
        "alerts": alerts,
        "health": health,
    }

def save_db(db):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)

def log(msg):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{now_il().isoformat(timespec='seconds')}] {msg}\n")

# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #
def _hdr(s):
    """Smuggle UTF-8 text through an HTTP header.

    http.client encodes header values as latin-1, so Hebrew would raise
    UnicodeEncodeError. Re-encoding UTF-8 bytes as latin-1 preserves every byte
    and the ntfy server decodes them back correctly (verified live).
    """
    return s.encode("utf-8").decode("latin-1", "ignore")

def notify(cfg, subject, body, click="", priority="3", tags="rotating_light",
           attach_path=None):
    n = cfg.get("notify", {})
    sent = []
    # Hard ceiling: ntfy silently rejects anything over 4096 bytes and Telegram caps
    # at 4096 characters. The digest is built to fit, but never trust that — clip with
    # an explicit pointer to the report instead of letting the send fail and the user
    # get nothing at all (this actually happened: 41 jobs built a 9645-byte body).
    if len(body.encode("utf-8")) > 3900:
        out = []
        for ln in body.split("\n"):
            if len("\n".join(out + [ln]).encode("utf-8")) > 3650:
                break
            out.append(ln)
        body = "\n".join(out) + "\n…(הרשימה קוצרה כדי לעבור במגבלת ההודעות — המלאה בדוח)"
    if n.get("ntfy_topic"):
        topic_url = f"https://ntfy.sh/{n['ntfy_topic']}"
        h = {"Title": _hdr(subject) or "ChipWatch",
             "Tags": _hdr(tags),
             "Priority": str(priority)}
        # The report travels WITH the alert as a file attachment. This is what
        # makes the whole setup work on a PRIVATE repo: no GitHub Pages, no
        # htmlpreview, no anonymous read access needed. ntfy serves the file
        # back as text/html from its own CDN, so it opens as a real page and —
        # unlike a live link — it is a frozen snapshot of this exact scan.
        # Verified live: a 75KB report attaches fine, and the "Message" header
        # still carries the text body, so it remains ONE notification.
        attached = bool(attach_path) and os.path.isfile(attach_path)
        send_url = topic_url
        if attached:
            h["Filename"] = "chipwatch-report.html"
            # The body CANNOT go in a "Message" header here: HTTP headers may not
            # contain raw newlines and urllib raises "Invalid header value" on the
            # digest's multi-line text (hit this live). ntfy also accepts the
            # message as a query parameter, which is URL-encoded, so newlines and
            # Hebrew both survive — verified against the running server.
            q = urllib.parse.quote(body)
            # Guard the URL length: Hebrew percent-encodes to ~9 bytes per char.
            # Most servers reject past ~8KB, so keep a wide margin and clip the
            # body rather than lose the whole notification.
            while len(q) > 6000 and "\n" in body:
                body = body.rsplit("\n", 1)[0] + "\n…(קוצר — המלא בדוח המצורף)"
                q = urllib.parse.quote(body)
            send_url = f"{topic_url}?message={q}"
            # Deliberately no "Click": when a message carries an attachment,
            # tapping it should open that attachment (the report), not a URL.
        elif click:
            h["Click"] = click
        try:
            if attached:
                with open(attach_path, "rb") as fh:
                    data = fh.read()
                req = urllib.request.Request(send_url, data=data, method="PUT", headers=h)
            else:
                req = urllib.request.Request(topic_url, data=body.encode("utf-8"),
                                             method="POST", headers=h)
            with urllib.request.urlopen(req, timeout=90) as resp:
                try:
                    info = json.loads(resp.read().decode("utf-8", "ignore"))
                except Exception:
                    info = {}
            att = (info.get("attachment") or {}).get("url")
            sent.append(f"ntfy.sh/{n['ntfy_topic']}" + ("+report" if attached else ""))
            if att:
                print(f"  📎 הדוח מצורף להודעה: {att}", file=sys.stderr)
        except Exception as e:
            print("  ! ntfy failed:", e, file=sys.stderr)
            # Fall back to a plain text push so the user still hears about the
            # scan even if the attachment upload was rejected.
            if attached:
                try:
                    h2 = dict(h); h2.pop("Filename", None); h2.pop("Message", None)
                    if click:
                        h2["Click"] = click
                    req = urllib.request.Request(topic_url, data=body.encode("utf-8"),
                                                 method="POST", headers=h2)
                    urllib.request.urlopen(req, timeout=20)
                    sent.append(f"ntfy.sh/{n['ntfy_topic']} (text-only fallback)")
                except Exception as e2:
                    print("  ! ntfy fallback failed:", e2, file=sys.stderr)
    if n.get("telegram_token") and n.get("telegram_chat"):
        try:
            u = f"https://api.telegram.org/bot{n['telegram_token']}/sendMessage"
            d = urllib.parse.urlencode({"chat_id": n["telegram_chat"], "text": subject + "\n\n" + body}).encode()
            urllib.request.urlopen(urllib.request.Request(u, data=d), timeout=20)
            sent.append("telegram")
        except Exception as e:
            print("  ! telegram failed:", e, file=sys.stderr)
    for key in ("discord_webhook", "slack_webhook"):
        if n.get(key):
            try:
                payload = {"content": f"*{subject}*\n{body}"} if key.startswith("discord") else {"text": f"*{subject}*\n{body}"}
                req = urllib.request.Request(n[key], data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=20)
                sent.append(key.split("_")[0])
            except Exception as e:
                print(f"  ! {key} failed:", e, file=sys.stderr)
    if n.get("email_to") and n.get("smtp_host"):
        try:
            msg = MIMEText(body, "plain", "utf-8")
            msg["Subject"] = Header(subject, "utf-8")
            msg["From"], msg["To"] = n.get("email_from", n["email_to"]), n["email_to"]
            with smtplib.SMTP(n["smtp_host"], n.get("smtp_port", 587), timeout=30) as s:
                s.starttls()
                if n.get("smtp_user"):
                    s.login(n["smtp_user"], n.get("smtp_pass", ""))
                s.send_message(msg)
            sent.append("email")
        except Exception as e:
            print("  ! email failed:", e, file=sys.stderr)
    return sent

# --------------------------------------------------------------------------- #
# HTML report
# --------------------------------------------------------------------------- #
TIER_COLORS = {"A": "#d9f5e3", "B": "#fff3cf", "J": "#ffe8d6", "P": "#f0e6f6",
               "C": "#e7ecf5", "D": "#f2f2f2"}
# Sort order for the report: A and B first (the actionable ones), then the
# borderline tiers, then everything else.
TIER_ORDER = {"A": 0, "B": 1, "J": 2, "P": 3, "C": 4, "D": 5}

def render_html(jobs, new_keys, now, closed=None, run_id="", coverage=None):
    closed = closed or []
    coverage = coverage or {}
    rows = []
    for j in sorted(jobs, key=lambda x: (TIER_ORDER.get(x["tier"], 9), x["company"], x["title"])):
        if j["tier"] == "D":
            continue
        is_new = j["key"] in new_keys
        new = '<span style="background:#e10600;color:#fff;padding:2px 7px;border-radius:12px;font-size:11px;">חדש!</span>' \
              if is_new else ""
        hours = f"<br><span style='color:#666;font-size:12px'>{html.escape(j['hours'])}</span>" if j.get("hours") else ""
        note = '<br><span style="color:#a00;font-size:12px">⚠️ מודעת איסוף קורות חיים</span>' if j.get("pipeline") else ""
        phd  = '<br><span style="color:#7a3e9d;font-size:12px">🎓 דורש דוקטורט</span>' if j.get("phd_only") else ""
        # Aggregator-only findings have no weekly-hours field and can lag the
        # employer's own ATS — flag them instead of presenting them as verified.
        agg  = ('<br><span style="color:#8a6d3b;font-size:11.5px">🔗 נמצא דרך LinkedIn — לא אומת מול מערכת הגיוס של החברה</span>'
                if str(j.get("source", "")).startswith("LinkedIn") else "")
        rows.append(f"""<tr{' class="newrow"' if is_new else ''}>
<td><b>{html.escape(j['company'])}</b></td>
<td><b>{html.escape(j['title'])}</b> {new}{hours}{note}{phd}{agg}</td>
<td>{html.escape(j.get('location',''))}</td>
<td>{html.escape(j.get('tier_label',''))}</td>
<td>{html.escape(j.get('posted','') or j.get('source',''))}</td>
<td><a href="{html.escape(j['url'])}" target="_blank">קישור</a></td></tr>""")
    total_new = len(new_keys)
    n_closed_ab = len([1 for _k, m in closed if m.get("tier") in ("A", "B")])
    if total_new or n_closed_ab:
        parts = []
        if total_new:
            parts.append("🆕 <b>" + he_count(total_new, "חדשה אחת", "חדשות")
                         + "</b> מאז הסריקה הקודמת — מסומנות ברקע ירוק")
        if n_closed_ab:
            parts.append("❌ <b>"
                         + ("משרת סטודנט אחת נסגרה" if n_closed_ab == 1
                            else f"{n_closed_ab} משרות סטודנט נסגרו")
                         + "</b>")
        change_banner = ('<div class="banner">' + " · ".join(parts)
                         + f' · נכון ל-{now}</div>')
    else:
        change_banner = ('<div class="banner none">✅ <b>אין שינויים</b> '
                         f'מאז הסריקה הקודמת · נכון ל-{now}</div>')
    # The report must never contradict the alert. Only Tier A/B closures count as
    # a "change" (that is what relevant_closed uses below), so a Tier C churn —
    # e.g. NVIDIA re-posting the same role under a new req id — used to paint a
    # red "1 job closed" box under a green "no changes" banner. Split them: real
    # closures in red, informational ones in a muted grey box that says why they
    # did not trigger an alert.
    def _li(m):
        return (f"<li>[{html.escape(str(m.get('company','')))}] "
                f"{html.escape(str(m.get('title','')))}"
                f" <span style='color:#8a8a8a'>"
                f"({html.escape(str(m.get('closed_at') or ''))})</span></li>")
    _rel = [m for _k, m in closed if m.get("tier") in ("A", "B")]
    _info = [m for _k, m in closed if m.get("tier") not in ("A", "B")]
    _boxes = []
    if _rel:
        _boxes.append('<div class="closedbox"><b>❌ נסגרו משרות רלוונטיות '
                      f'({len(_rel)})</b> — זו הסיבה שההתראה נשלחה'
                      '<ul style="margin:6px 0 0;padding-right:20px">'
                      + "".join(_li(m) for m in _rel) + "</ul></div>")
    if _info:
        _boxes.append('<div class="closedbox muted"><b>ℹ️ נסגרו, אבל לא נחשבות '
                      f'שינוי ({len(_info)})</b> — דרגת ג\'וניור/דוקטורט/לא-מסומן-'
                      'סטודנט: מוצגות בדוח בלבד ולא מפעילות התראה, כדי לא להרעיש '
                      'על תחלופת מודעות'
                      '<ul style="margin:6px 0 0;padding-right:20px">'
                      + "".join(_li(m) for m in _info) + "</ul></div>")
    closed_box = "".join(_boxes)
    cov_box = ""
    if coverage:
        miss = coverage.get("missing_tier1") or []
        miss_required = coverage.get("missing_must_cover") or []
        crit = coverage.get("critical_issues") or []
        lines = [f"🎯 כיסוי ישיר פעיל: {coverage.get('active_direct', 0)}/{coverage.get('total_direct', 0)}"]
        if coverage.get("min_direct"):
            lines[0] += f" (יעד מינימום: {coverage.get('min_direct')})"
        lines.append("🏢 Tier-1 שלא הופיעו: " + (", ".join(miss) if miss else "אין"))
        if coverage.get("must_cover_total"):
            lines.append("📌 חברות חובה שלא הופיעו: " +
                         (", ".join(miss_required) if miss_required else "אין"))
        if crit:
            lines.append("🚨 מקורות קריטיים חלשים/ריקים ברצף: " +
                         "; ".join(f"{s} (count={c})" for s, c, _z, _w in crit))
        cov_box = ('<div class="banner" style="background:#edf5ff;border-color:#9ec5ff"><b>בקרת כיסוי</b><br>'
                   + "<br>".join(html.escape(x) for x in lines) + "</div>")
    _marker = f"<!-- chipwatch-run:{run_id} -->" if run_id else ""
    return _marker + f"""<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<title>ChipWatch — משרות שבבים לסטודנטים</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;background:#f5f7fa;color:#1a2233;margin:0;padding:24px;line-height:1.6}}
.wrap{{max-width:1150px;margin:auto;background:#fff;padding:22px 26px;border-radius:12px;box-shadow:0 2px 10px rgba(20,40,80,.08)}}
h1{{font-size:24px;margin:0 0 4px}} .sub{{color:#5a6b82;font-size:14px;margin-bottom:18px}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
th,td{{border:1px solid #dde5ef;padding:8px 10px;text-align:right;vertical-align:top}}
th{{background:#eef3fa}} tr:nth-child(even) td{{background:#fafbfd}}
tr.newrow td{{background:#d7f7dd !important}}
tr.newrow td:first-child{{border-right:5px solid #12a150}}
.banner{{background:#fff8e1;border:1px solid #f0c36d;border-radius:10px;padding:12px 16px;margin:0 0 16px;font-size:14px}}
.banner.none{{background:#eef7f0;border-color:#a8d8b9}}
.closedbox{{background:#fff5f5;border:1px solid #f3b6b6;border-radius:10px;padding:12px 16px;margin:0 0 16px;font-size:13.5px}}
.closedbox.muted{{background:#f6f7f9;border-color:#d8dde5;color:#4a5568}}
a{{color:#0b5ed7}} .n{{display:inline-block;background:#0b3d6b;color:#fff;border-radius:20px;padding:3px 12px;font-size:20px}}
</style></head><body><div class="wrap">
<h1>🔎 ChipWatch — משרות שבבים לסטודנטים בישראל</h1>
<div class="sub">עדכון אחרון: <b>{now}</b> • <span class="n">{total_new} משרות חדשות</span> • מתוך {len([j for j in jobs if j['tier']!='D'])} משרות רלוונטיות</div>
{change_banner}
{cov_box}
{closed_box}
<table><tr><th>חברה</th><th>תפקיד</th><th>מיקום</th><th>התאמה</th><th>עדכניות/מקור</th><th>קישור</th></tr>
{''.join(rows) or '<tr><td colspan="6">אין משרות רלוונטיות כרגע.</td></tr>'}
</table>
<p style="font-size:12px;color:#6b7a90;margin-top:18px">
דוח זה נוצר אוטומטית ע"י chipwatch.py.<br>
<b>מקורות ישירים (ATS של המעסיק — כולל היקף משרה):</b> Workday (Marvell, Intel) · Apple Jobs · Eightfold (Qualcomm, Micron, NVIDIA) ·
Lever (Mobileye) · SmartRecruiters (Sandisk/WD) · Cisco Phenom · Greenhouse (Astera Labs ועוד) · Ashby.<br>
<b>מקור מאגד (השלמת כיסוי):</b> LinkedIn guest API — מגיע לכ-115 מעסיקים בישראל שאין להם API פתוח
(AWS Annapurna, Astera Labs, Altera, Google silicon, Texas Instruments, Infineon, Elbit, IAI, Tower, CEVA, Xsight, proteanTecs ועוד).
משרות שמופיעות <u>רק</u> דרך LinkedIn מסומנות בהתאם: אין להן שדה היקף משרה, והן עלולות לפגר אחרי ה-ATS של החברה.<br>
<b>סינון:</b> רק משרות שפורסמו ב-30 הימים האחרונים (f_TPR) · משרות הדורשות דוקטורט מדורגות P ולא שולחות התראה ·
משרות ג'וניור במשרה מלאה מדורגות J ולא שולחות התראה.
</p></div></body></html>"""

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def collect(cfg, verbose=False):
    cov = cfg.get("coverage", {})
    gh_boards = _uniq_keep_order(GREENHOUSE_BOARDS + cov.get("extra_greenhouse_boards", []))
    ashby_boards = _uniq_keep_order(ASHBY_BOARDS + cov.get("extra_ashby_boards", []))
    workable_boards = _uniq_keep_order(WORKABLE_BOARDS + cov.get("extra_workable_boards", []))
    lever_boards = _uniq_keep_order(LEVER_BOARDS + cov.get("extra_lever_boards", []))
    extra_sitemaps = cov.get("extra_career_sitemaps", [])
    tasks = {
        "Marvell (Workday)": lambda: src_workday(
            "marvell", "Marvell", "marvell.wd1.myworkdayjobs.com", "marvell", "MarvellCareers",
            cfg["queries"]["workday"], "https://marvell.wd1.myworkdayjobs.com/en-US/MarvellCareers"),
        "Intel (Workday)": lambda: src_workday(
            "intel", "Intel", "intel.wd1.myworkdayjobs.com", "intel", "External",
            cfg["queries"]["workday"], "https://intel.wd1.myworkdayjobs.com/en-US/External"),
        "Apple (חדשות בישראל)": src_apple_newest,
        "Apple (מעקב משרות ידועות)": lambda: src_apple_watchlist(cfg["apple_watchlist"]),
        "Qualcomm (Eightfold)": lambda: src_eightfold_sitemap(
            "qualcomm", "Qualcomm", "https://careers.qualcomm.com", "qualcomm.com"),
        "Micron (Eightfold)": lambda: src_eightfold_sitemap(
            "micron", "Micron", "https://careers.micron.com", "micron.com"),
        "NVIDIA (jobs.nvidia.com)": lambda: src_eightfold_sitemap(
            "nvidia-ef", "NVIDIA", "https://jobs.nvidia.com", "nvidia.com"),
        "NVIDIA (Workday sitemap — חלקי)": src_nvidia_workday_sitemap,
        "Mobileye (Lever)": lambda: src_lever("mobileye", "mobileye"),
        "Sandisk (SmartRecruiters)": lambda: src_smartrecruiters("sandisk", "Sandisk"),
        "Western Digital (SmartRecruiters)": lambda: src_smartrecruiters("wd", "WesternDigital"),
        "Cisco (Phenom)": src_cisco_sitemap,
        # --- added 20.09.2026 after the coverage audit ------------------- #
        # The single biggest win: reaches ~115 Israeli employers that expose no
        # API at all (AWS Annapurna, Astera Labs, Altera, Google silicon, TI,
        # Infineon, Elbit, IAI, Tower, CEVA, Xsight, proteanTecs, ...).
        "LinkedIn (מאגד — כל החברות)": lambda: src_linkedin(cfg),
    }
    for slug in gh_boards:
        tasks[f"Greenhouse ({slug})"] = (lambda s=slug: src_greenhouse(s))
    for slug in ashby_boards:
        tasks[f"Ashby ({slug})"] = (lambda s=slug: src_ashby(s))
    for slug in workable_boards:
        tasks[f"Workable ({slug})"] = (lambda s=slug: src_workable(s))
    for slug in lever_boards:
        if slug == "mobileye":
            continue
        tasks[f"Lever ({slug})"] = (lambda s=slug: src_lever(s, s))
    for spec in extra_sitemaps:
        if not isinstance(spec, dict):
            continue
        name = str(spec.get("name") or "").strip()
        company = canon_company(str(spec.get("company") or name))
        sitemap_url = str(spec.get("sitemap_url") or "").strip()
        must_contain = spec.get("must_contain", [])
        if not (name and company and sitemap_url):
            continue
        tasks[f"{name} (Sitemap)"] = (
            lambda n=name, c=company, u=sitemap_url, m=must_contain: src_career_sitemap(n, c, u, m)
        )

    jobs, status = [], {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(safe, fn): name for name, fn in tasks.items()}
        for fut in as_completed(futs):
            name = futs[fut]
            res = fut.result()
            status[name] = len(res)
            for j in res:
                j["_src"] = name
            jobs += res
            if verbose:
                print(f"  · {name}: {len(res)} משרות בישראל")
    # Canonicalise company names across sources. LinkedIn writes "Marvell
    # Technology", the Workday adapter writes "Marvell" — without this the same
    # requisition arrives twice under two company names and the user gets two
    # alerts for one opening.
    for j in jobs:
        j["company"] = canon_company(j.get("company"))
        j["title"] = clean_title(j.get("title"))
        j["location"] = normalize_location(j.get("location"))
    # dedupe: first by key. Then, only suppress LinkedIn cards when we already have
    # the same company+title from a direct employer source.
    #
    # Important: do NOT collapse direct-source jobs by title alone. Companies often
    # open multiple distinct requisitions with the same title, and collapsing them
    # hides real openings.
    uniq = {}
    for j in jobs:
        uniq.setdefault(j["key"], j)
    has_direct_by_title = set()
    for j in uniq.values():
        if j.get("source", "").startswith("LinkedIn"):
            continue
        norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", j["title"].lower())).strip()
        has_direct_by_title.add((j["company"], norm))
    out = []
    for j in uniq.values():
        if j.get("source", "").startswith("LinkedIn"):
            norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", j["title"].lower())).strip()
            if (j["company"], norm) in has_direct_by_title:
                continue
        out.append(j)
    return out, status

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true", help="בניית baseline ללא שליחת התראה")
    ap.add_argument("--dry-run", action="store_true", help="הצגה בלי עדכון DB")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--no-notify", action="store_true",
                    help="סורק ושומר את ההתראה ב-data/last_digest.json בלי לשלוח")
    ap.add_argument("--notify-only", action="store_true",
                    help="שולח את ההתראה השמורה (אחרי שהדוח כבר עלה לאוויר)")
    args = ap.parse_args()

    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("coverage", {})
    cfg["coverage"].setdefault("tier1_companies", [])
    cfg["coverage"].setdefault("must_cover_companies", [])
    cfg["coverage"].setdefault("min_active_direct_sources", 0)
    cfg["coverage"].setdefault("weak_source_threshold", 1)
    cfg["coverage"].setdefault("critical_zero_streak_limit", 2)
    cfg["coverage"].setdefault("critical_weak_streak_limit", 3)
    cfg["coverage"].setdefault("critical_sources", [])
    cfg["coverage"].setdefault("extra_greenhouse_boards", [])
    cfg["coverage"].setdefault("extra_ashby_boards", [])
    cfg["coverage"].setdefault("extra_workable_boards", [])
    cfg["coverage"].setdefault("extra_lever_boards", [])
    cfg["coverage"].setdefault("extra_career_sitemaps", [])
    cfg["coverage"].setdefault("linkedin", {})

    # Environment overrides — lets CI pass secrets without editing config.json
    env = {
        "ntfy_topic": os.environ.get("CHIPWATCH_NTFY") or os.environ.get("NTFY_TOPIC"),
        "telegram_token": os.environ.get("TELEGRAM_TOKEN"),
        "telegram_chat": os.environ.get("TELEGRAM_CHAT"),
        "discord_webhook": os.environ.get("DISCORD_WEBHOOK"),
        "slack_webhook": os.environ.get("SLACK_WEBHOOK"),
        "email_to": os.environ.get("EMAIL_TO"),
        "email_from": os.environ.get("EMAIL_FROM"),
        "smtp_host": os.environ.get("SMTP_HOST"),
        "smtp_user": os.environ.get("SMTP_USER"),
        "smtp_pass": os.environ.get("SMTP_PASS"),
    }
    for k, v in env.items():
        if v:
            cfg["notify"][k] = v
    if os.environ.get("SMTP_PORT"):
        cfg["notify"]["smtp_port"] = int(os.environ["SMTP_PORT"])

    if args.notify_only:
        if not os.path.exists(LAST_DIGEST_PATH):
            print("אין data/last_digest.json — אין מה לשלוח.")
            return
        with open(LAST_DIGEST_PATH, encoding="utf-8") as f:
            d = json.load(f)
        print(f"שולח התראה שמורה (ריצה {d.get('run_id','?')})...")
        # The report for THIS run is still on disk (CI scans then notifies in
        # the same workspace), so the replayed alert carries the same frozen
        # snapshot the user was promised — not a link that may have moved on.
        att = REPORT_PATH if os.path.isfile(REPORT_PATH) else None
        sent = notify(cfg, d["subject"], d["body"], click=d.get("click", ""),
                      priority=d.get("priority", "3"), tags=d.get("tags", "rotating_light"),
                      attach_path=att)
        print("📨 נשלח ל:", sent or "אין ערוץ מוגדר — ערוך config.json")
        return

    if args.test_notify:
        print("שולח הודעת בדיקה...")
        print("נשלח ל:", notify(cfg, "ChipWatch — בדיקה ✅", "התראות עובדות. כל משרת סטודנט חדשה בשבבים תגיע לכאן."))
        return

    now = now_il().strftime("%d.%m.%Y %H:%M")   # Israel wall-clock, not the runner's UTC
    print(f"\n=== ChipWatch — סריקה {now} ===")
    jobs, status = collect(cfg, verbose=args.verbose)
    for j in jobs:
        classify(j)
    _c = {t: len([j for j in jobs if j["tier"] == t]) for t in ("A", "B", "J", "P", "C")}
    print(f"  סה\"כ {len(jobs)} משרות בישראל מ-{len(status)} מקורות:")
    print(f"    🎯 A מתאים ישירות (סטודנט+שבבים) : {_c['A']}   ← שולח התראה")
    print(f"    📘 B סטודנט, חומרה/EE סמוך        : {_c['B']}   ← שולח התראה")
    print(f"    🟠 J ג'וניור שבבים (משרה מלאה)    : {_c['J']}   ← בדוח בלבד")
    print(f"    🎓 P דורש דוקטורט                 : {_c['P']}   ← בדוח בלבד")
    print(f"    ⚪ C לא מסומן סטודנט              : {_c['C']}   ← בדוח בלבד")
    health_prev = load_source_health()
    cov_audit = coverage_audit(jobs, status, cfg, health_prev)
    print(f"  🎯 כיסוי ישיר פעיל: {cov_audit['active_direct']}/{cov_audit['total_direct']}"
          + (f" (יעד: {cov_audit['min_direct']})" if cov_audit["min_direct"] else ""))
    if cov_audit["missing_tier1"]:
        print("  ⚠️ חסרות Tier-1 בריצה: " + ", ".join(cov_audit["missing_tier1"]))
    if cov_audit["missing_must_cover"]:
        print("  🚨 חסרות חברות חובה בריצה: " + ", ".join(cov_audit["missing_must_cover"]))
    if cov_audit["critical_issues"]:
        print("  ⚠️ מקורות קריטיים חלשים/ריקים ברצף: " +
              "; ".join(s for s, _c, _z, _w in cov_audit["critical_issues"]))
    closure_guard = (
        (not cov_audit["active_ok"])
        or bool(cov_audit["missing_tier1"])
        or bool(cov_audit["missing_must_cover"])
        or bool(cov_audit["critical_issues"])
    )
    if closure_guard:
        print("  ⚠️ איכות כיסוי חלקית: מקורות שלא החזירו כלום לא יסגרו משרות")

    # pipeline detection (only for Cisco — expensive, cached)
    for j in jobs:
        if j["company"] == "Cisco" and j["tier"] in ("A", "B", "C"):
            j["pipeline"] = safe(mark_pipeline, j)

    db = load_db()
    # A missing/empty DB means this is the very first run (e.g. a fresh clone on
    # GitHub Actions where data/jobs_db.json wasn't committed). Without this guard
    # every single job would look "new" and the user would get blasted with a dozen
    # alerts on run #1. Treat it as a silent baseline build instead.
    first_run = (not os.path.exists(DB_PATH)) or (not db)
    if first_run:
        print("  🌱 הרצה ראשונה — נבנה baseline, לא נשלחות התראות.")
    new, closed = [], []
    for j in jobs:
        if j["tier"] == "D":
            continue
        if j["key"] in db:
            db[j["key"]]["src"] = j.get("_src")
        if j["key"] not in db:
            new.append(j)
            db[j["key"]] = {"first_seen": now, "title": j["title"],
                            "company": j["company"], "url": j["url"], "tier": j["tier"],
                            "src": j.get("_src")}
        elif db[j["key"]].get("closed_notified"):
            # came back after being declared closed — re-arm so a later closure re-alerts
            db[j["key"]].update(miss_count=0, closed_notified=False, closed_at=None)
    live_keys = {j["key"] for j in jobs if j["tier"] != "D"}
    for k, meta in list(db.items()):
        if k in live_keys:
            if meta.get("miss_count"):
                db[k]["miss_count"] = 0
            continue
        # Guard per source, not globally: one broken source must not stop every
        # other source from closing jobs.
        src = meta.get("src")
        if src and not status.get(src):
            continue
        # LinkedIn returns a partial sample, so require many more misses.
        # Entries saved before "src" existed get the same caution.
        grace = CLOSE_GRACE if src and not src.startswith("LinkedIn") else max(CLOSE_GRACE, 10)
        # Some feeds are rolling windows (Apple shows only the 20 newest jobs), so a
        # job can vanish for one scan and come back. Require CLOSE_GRACE consecutive
        # misses before declaring it closed — avoids spurious "job closed" alerts.
        misses = meta.get("miss_count", 0) + 1
        db[k]["miss_count"] = misses
        if misses >= grace and not meta.get("closed_notified"):
            # Old entries close silently, to avoid one huge backlog alert.
            if src:
                closed.append((k, meta))
            db[k]["closed_notified"] = True
            db[k]["closed_at"] = now

    print(f"\n  🆕 חדשות: {len(new)}   ❌ נסגרו: {len(closed)}")

    # ------------------------------------------------------------------ #
    # Report + the single always-on alert.
    #
    # Requirement: one push every four hours, never split, never truncated,
    # always saying whether anything changed, always linking to a live HTML
    # report in which the changed jobs are coloured. So the notification is no
    # longer gated on "is there something new".
    # ------------------------------------------------------------------ #
    new_keys = set() if first_run else {j["key"] for j in new}
    run_id = now.replace(" ", "_").replace(":", "").replace(".", "-")
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(render_html(jobs, new_keys, now, closed=closed, run_id=run_id, coverage=cov_audit))

    report_url = resolve_report_url(cfg)

    relevant_new = [j for j in new if j["tier"] in ("A", "B")]
    relevant_closed = [(k, m) for k, m in closed if m.get("tier") in ("A", "B")]
    counts = {t: len([j for j in jobs if j["tier"] == t]) for t in ("A", "B", "J", "P", "C")}

    # --- LATEST.md: the long form, no byte limits here ---
    lines = [f"# ChipWatch — עדכון {now}\n"]
    lines.append(f"**דוח חי:** {report_url}\n")
    lines.append(f"נסרקו {len(jobs)} משרות בישראל מ-{len(status)} מקורות · "
                 f"A={counts['A']} B={counts['B']} J={counts['J']} "
                 f"P={counts['P']} C={counts['C']}\n")
    lines.append("## 🎯 בקרת כיסוי\n")
    lines.append(f"- מקורות ישירים פעילים: {cov_audit['active_direct']}/{cov_audit['total_direct']}"
                 + (f" (יעד {cov_audit['min_direct']})" if cov_audit["min_direct"] else ""))
    lines.append("- Tier-1 שלא הופיעו: " + (", ".join(cov_audit["missing_tier1"]) if cov_audit["missing_tier1"] else "אין"))
    if cov_audit["must_cover_total"]:
        lines.append("- חברות חובה שלא הופיעו: " +
                     (", ".join(cov_audit["missing_must_cover"]) if cov_audit["missing_must_cover"] else "אין"))
    if cov_audit["critical_issues"]:
        lines.append("- מקורות קריטיים חלשים/ריקים ברצף: " +
                     "; ".join(f"{s} (count={c}, zero={z}, weak={w})"
                               for s, c, z, w in cov_audit["critical_issues"]))
    else:
        lines.append("- מקורות קריטיים חלשים/ריקים ברצף: אין")
    rows = sorted((cov_audit.get("company_coverage") or {}).items())
    if rows:
        lines.append("")
        lines.append("### כיסוי פר חברה")
        for co, meta in rows:
            lines.append(f"- {co}: סה\"כ {meta.get('total', 0)} · ישיר {meta.get('direct', 0)} · LinkedIn {meta.get('linkedin', 0)}")
    lines.append("")
    if relevant_new:
        lines.append(f"## 🆕 {len(relevant_new)} משרות סטודנט חדשות\n")
        for j in sorted(relevant_new,
                        key=lambda x: (TIER_ORDER.get(x["tier"], 9), x["company"])):
            lines.append(
                f"- **[{j['company']}] {j['title']}** — {j.get('location','')} · {j['tier_label']}"
                + (f" · {j['hours']}" if j.get("hours") else "")
                + (f" · ⚠️ איסוף קורות חיים" if j.get("pipeline") else "")
                + (f" · 🔗 לא אומת מול ה-ATS"
                   if str(j.get("source", "")).startswith("LinkedIn") else "")
                + f"\n  {j['url']}")
    else:
        lines.append("## ✅ אין משרות סטודנט חדשות מאז הסריקה הקודמת\n")
    if closed:
        lines.append(f"\n## ❌ נסגרו ({len(closed)})\n")
        for k, m in closed:
            lines.append(f"- [{m.get('company')}] {m.get('title')}")
    lines.append("\n---\n### מצב מקורות\n")
    for k, v in sorted(status.items()):
        lines.append(f"- {k}: {v} משרות")
    with open(DIGEST_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    # --- the push itself: exactly one message, every run ---
    changed = bool(relevant_new or relevant_closed)
    cov_alert = bool(cov_audit["alerts"])
    if first_run:
        subject, tags, prio = "🌱 ChipWatch · נבנה baseline", "seedling", "3"
    elif changed:
        bits = []
        if relevant_new:
            bits.append(he_count(len(relevant_new), "חדשה אחת", "חדשות"))
        if relevant_closed:
            bits.append(he_count(len(relevant_closed), "נסגרה", "נסגרו"))
        subject = "🔔 ChipWatch · " + " · ".join(bits)
        tags, prio = "rotating_light", "4"
    elif cov_alert:
        subject, tags, prio = "⚠️ ChipWatch · אזהרת כיסוי", "warning", "4"
    else:
        subject, tags, prio = "✅ ChipWatch · אין שינויים", "white_check_mark", "3"

    body = [f"⏱ מצב מעודכן ל-{now}", ""]
    if first_run:
        body.append("🌱 ריצה ראשונה — נבנה בסיס הנתונים. "
                    "מהריצה הבאה כל שינוי ידווח כאן.")
    elif changed:
        body.append("⚡ יש שינוי במשרות:")
        body.append("")
        for j in sorted(relevant_new,
                        key=lambda x: (TIER_ORDER.get(x["tier"], 9), x["company"])):
            loc = short_loc(j.get("location", ""))
            body.append(f"🆕 [{j['company']}] {j['title']}")
            body.append(f"     {loc} · {j['tier_label']}"
                        + (f" · {j['hours']}" if j.get("hours") else ""))
        for k, m in relevant_closed:
            body.append(f"❌ נסגרה: [{m.get('company')}] {m.get('title')}")
    else:
        body.append("⚡ אין שינוי במשרות מאז הסריקה הקודמת.")
    body += ["",
             "📊 תמונת מצב:",
             f"   🎯 מתאים ישירות (סטודנט+שבבים): {counts['A']}",
             f"   📘 סטודנט / חומרה-EE: {counts['B']}",
             f"   🟠 ג'וניור — משרה מלאה: {counts['J']}",
             f"   🎓 דורש דוקטורט: {counts['P']}",
             f"   ⚪ לא מסומן סטודנט: {counts['C']}",
             "",
             "🎯 בקרת כיסוי:",
             f"   מקורות ישירים פעילים: {cov_audit['active_direct']}/{cov_audit['total_direct']}"
             + (f" (יעד {cov_audit['min_direct']})" if cov_audit["min_direct"] else ""),
             "   Tier-1 שלא הופיעו: " + (", ".join(cov_audit["missing_tier1"]) if cov_audit["missing_tier1"] else "אין"),
             ("   חברות חובה שלא הופיעו: " +
             (", ".join(cov_audit["missing_must_cover"]) if cov_audit["missing_must_cover"] else "אין"))
             if cov_audit["must_cover_total"] else "   חברות חובה שלא הופיעו: לא הוגדר",
             "",
             "📄 הדוח המלא מצורף להודעה הזו — הקש עליה כדי לפתוח אותו.",
             "   משרות חדשות ברקע ירוק, משרות שנסגרו בתיבה אדומה.",
             f"   הדוח קפוא לשעת הסריקה ({now}), לא מתרענן לבד."]
    if cov_audit["alerts"]:
        body += ["", "🚨 אזהרות כיסוי:", *[f"   - {x}" for x in cov_audit["alerts"]]]
    # A browser link is a bonus, not a requirement. resolve_report_url() returns
    # "" when nothing is publicly reachable (private repo), and a dead link is
    # worse than no link — the attachment already carries the report.
    if report_url:
        body += ["", "🔗 עותק קבוע בדפדפן:", report_url]
    msg = "\n".join(body)

    print(f"\n  דוח: {REPORT_PATH}\n  סיכום: {DIGEST_PATH}")
    print(f"  גודל ההתראה: {len(msg.encode('utf-8'))} בתים "
          f"(מגבלת ntfy‏ 4096 — הודעה אחת, בלי פיצול)")

    if not args.dry_run:
        save_db(db)
        save_source_health(cov_audit["health"])
        log(f"scan: {len(jobs)} jobs, {len(new)} new, {len(closed)} closed")
        os.makedirs(os.path.dirname(LAST_DIGEST_PATH), exist_ok=True)
        with open(LAST_DIGEST_PATH, "w", encoding="utf-8") as f:
            json.dump({"subject": subject, "body": msg, "click": report_url,
                       "priority": prio, "tags": tags, "run_id": run_id,
                       "created": now, "attach": os.path.basename(REPORT_PATH)},
                      f, ensure_ascii=False, indent=1)

    if args.init:
        print("  (מצב --init: baseline נשמר, לא נשלחה התראה)")
    elif args.dry_run:
        print("  (מצב --dry-run: לא נשלחה התראה)")
    elif args.no_notify:
        print("  ⏸ --no-notify: ההתראה שמורה ב-data/last_digest.json "
              "ותישלח ע\"י --notify-only")
    else:
        sent = notify(cfg, subject, msg, click=report_url, priority=prio, tags=tags,
                      attach_path=REPORT_PATH)
        print("  📨 התראה נשלחה ל:", sent or "אין ערוץ מוגדר — ערוך config.json")

if __name__ == "__main__":
    main()
