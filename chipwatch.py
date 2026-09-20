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

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0 Safari/537.36")

# NOTE: word boundaries are mandatory — without them "custOMER" matches "omer",
# "LOnDON" matches "lod", etc. (bug found in production; do not remove \b).
IL_CITIES = (r"(\bisrael\b|\bhaifa\b|\btel[- ]aviv\b|\byokneam\b|\byoqneam\b|\bjerusalem\b|"
             r"\bpetah\b|\bra'?anana\b|\bbeer[- ]sheva\b|\bhod[- ]hasharon\b|\bcaesarea\b|"
             r"\bkesariya\b|\bkfar\b|\bnetanya\b|\bherzliyya\b|\bherzliya\b|\bramat[- ]gan\b|"
             r"\bgivatayim\b|\bmigdal\b|\brehovot\b|\blod\b|\bomer\b|\btefen\b|\bnetter\b)")

STUDENT_RE = re.compile(r"\b(student|intern|internship|co-?op|trainee|graduate program|" \
                        r"university|סטודנט|התמחות)\b", re.I)
CHIP_RE = re.compile(r"(vlsi|chip|silicon|asic|soc\b|rtl|verilog|systemverilog|" \
                     r"verification|physical design|layout|analog|mixed[- ]signal|dft|" \
                     r"fpga|backend|sta\b|timing|pdk|serdes|emulation|post[- ]silicon|" \
                     r"post[- ]si\b|pre[- ]silicon|cpu core|pd\b|eda|process node|" \
                     r"rfic|photonic|semiconductor|fabric|tapeout|tape-out)", re.I)
SENIOR_RE = re.compile(r"\b(senior|sr\.?\b|staff|principal|director|manager|lead|expert|" \
                       r"architect|head of|vp)\b", re.I)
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
        for offset in (0, 20, 40):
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

def src_cisco_sitemap():
    """Cisco (Phenom) — also detects 'pipeline'/CV-collection postings."""
    jobs = []
    for i in (1, 2, 3):
        try:
            xml = http_get(f"https://careers.cisco.com/global/en/sitemap{i}.xml", timeout=60)
        except Exception:
            continue
        for loc in re.findall(r"<loc>(.*?)</loc>", xml):
            if not re.search(r"israel|caesarea|tel-aviv|netanya|herzliya|petah", loc, re.I):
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
def classify(job):
    t = job["title"]
    job["is_student"] = bool(STUDENT_RE.search(t)) or job.get("commitment") == "Student"
    job["is_chip"] = bool(CHIP_RE.search(t))
    job["is_senior"] = bool(SENIOR_RE.search(t))
    if job["is_student"] and job["is_chip"]:
        job["tier"], job["tier_label"] = "A", "מתאים ישירות"
    elif job["is_student"]:
        job["tier"], job["tier_label"] = "B", "סטודנט — לא תכנון שבבים"
    elif job["is_chip"] and not job["is_senior"]:
        job["tier"], job["tier_label"] = "C", "ג'וניור/לא מסומן סטודנט"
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

def save_db(db):
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False, indent=1)

def log(msg):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.datetime.now().isoformat(timespec='seconds')}] {msg}\n")

# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #
def notify(cfg, subject, body):
    n = cfg.get("notify", {})
    sent = []
    if n.get("ntfy_topic"):
        try:
            req = urllib.request.Request(f"https://ntfy.sh/{n['ntfy_topic']}",
                data=body.encode(), method="POST",
                headers={"Title": subject.encode("utf-8").decode("latin-1", "ignore") or "ChipWatch",
                         "Tags": "rotating_light"})
            urllib.request.urlopen(req, timeout=20)
            sent.append(f"ntfy.sh/{n['ntfy_topic']}")
        except Exception as e:
            print("  ! ntfy failed:", e, file=sys.stderr)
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
TIER_COLORS = {"A": "#d9f5e3", "B": "#fff3cf", "C": "#e7ecf5", "D": "#f2f2f2"}

def render_html(jobs, new_keys, now):
    rows = []
    for j in sorted(jobs, key=lambda x: (x["tier"], x["company"], x["title"])):
        if j["tier"] == "D":
            continue
        new = '<span style="background:#e10600;color:#fff;padding:2px 7px;border-radius:12px;font-size:11px;">חדש!</span>' \
              if j["key"] in new_keys else ""
        hours = f"<br><span style='color:#666;font-size:12px'>{html.escape(j['hours'])}</span>" if j.get("hours") else ""
        note = '<br><span style="color:#a00;font-size:12px">⚠️ מודעת איסוף קורות חיים</span>' if j.get("pipeline") else ""
        rows.append(f"""<tr>
<td><b>{html.escape(j['company'])}</b></td>
<td><b>{html.escape(j['title'])}</b> {new}{hours}{note}</td>
<td>{html.escape(j.get('location',''))}</td>
<td>{html.escape(j.get('tier_label',''))}</td>
<td>{html.escape(j.get('posted','') or j.get('source',''))}</td>
<td><a href="{html.escape(j['url'])}" target="_blank">קישור</a></td></tr>""")
    total_new = len(new_keys)
    return f"""<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="0">
<title>ChipWatch — משרות שבבים לסטודנטים</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;background:#f5f7fa;color:#1a2233;margin:0;padding:24px;line-height:1.6}}
.wrap{{max-width:1150px;margin:auto;background:#fff;padding:22px 26px;border-radius:12px;box-shadow:0 2px 10px rgba(20,40,80,.08)}}
h1{{font-size:24px;margin:0 0 4px}} .sub{{color:#5a6b82;font-size:14px;margin-bottom:18px}}
table{{width:100%;border-collapse:collapse;font-size:14px}}
th,td{{border:1px solid #dde5ef;padding:8px 10px;text-align:right;vertical-align:top}}
th{{background:#eef3fa}} tr:nth-child(even) td{{background:#fafbfd}}
a{{color:#0b5ed7}} .n{{display:inline-block;background:#0b3d6b;color:#fff;border-radius:20px;padding:3px 12px;font-size:20px}}
</style></head><body><div class="wrap">
<h1>🔎 ChipWatch — משרות שבבים לסטודנטים בישראל</h1>
<div class="sub">עדכון אחרון: <b>{now}</b> • <span class="n">{total_new} משרות חדשות</span> • מתוך {len([j for j in jobs if j['tier']!='D'])} משרות רלוונטיות</div>
<table><tr><th>חברה</th><th>תפקיד</th><th>מיקום</th><th>התאמה</th><th>עדכניות/מקור</th><th>קישור</th></tr>
{''.join(rows) or '<tr><td colspan="6">אין משרות רלוונטיות כרגע.</td></tr>'}
</table>
<p style="font-size:12px;color:#6b7a90;margin-top:18px">
דוח זה נוצר אוטומטית ע"י chipwatch.py. מקורות: Workday (Marvell, Intel), Apple Jobs, Eightfold (Qualcomm, Micron, NVIDIA),
Lever (Mobileye), SmartRecruiters (Sandisk/WD), Cisco Phenom, NVIDIA Workday sitemap (כיסוי חלקי).
NVIDIA Workday חוסם גישה אוטומטית — מומלץ להשלים עם התראת לינקדאין ידנית.
</p></div></body></html>"""

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def collect(cfg, verbose=False):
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
    }
    jobs, status = [], {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(safe, fn): name for name, fn in tasks.items()}
        for fut in as_completed(futs):
            name = futs[fut]
            res = fut.result()
            status[name] = len(res)
            jobs += res
            if verbose:
                print(f"  · {name}: {len(res)} משרות בישראל")
    # dedupe: first by key, then by (company, normalized title) to collapse
    # multi-city variants of the same requisition (e.g. "X - Haifa" / "X - Tel Aviv")
    uniq = {}
    for j in jobs:
        uniq.setdefault(j["key"], j)
    by_title = {}
    for j in uniq.values():
        norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", j["title"].lower())).strip()
        by_title.setdefault((j["company"], norm), j)
    return list(by_title.values()), status

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", action="store_true", help="בניית baseline ללא שליחת התראה")
    ap.add_argument("--dry-run", action="store_true", help="הצגה בלי עדכון DB")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)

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

    if args.test_notify:
        print("שולח הודעת בדיקה...")
        print("נשלח ל:", notify(cfg, "ChipWatch — בדיקה ✅", "התראות עובדות. כל משרת סטודנט חדשה בשבבים תגיע לכאן."))
        return

    now = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
    print(f"\n=== ChipWatch — סריקה {now} ===")
    jobs, status = collect(cfg, verbose=args.verbose)
    for j in jobs:
        classify(j)
    print(f"  סה\"כ {len(jobs)} משרות בישראל, מתוכן "
          f"{len([j for j in jobs if j['tier']=='A'])} בהתאמה ישירה, "
          f"{len([j for j in jobs if j['tier']=='B'])} סטודנט אחרות")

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
        if j["key"] not in db:
            new.append(j)
            db[j["key"]] = {"first_seen": now, "title": j["title"],
                            "company": j["company"], "url": j["url"], "tier": j["tier"]}
        elif db[j["key"]].get("closed_notified"):
            # came back after being declared closed — re-arm so a later closure re-alerts
            db[j["key"]].update(miss_count=0, closed_notified=False, closed_at=None)
    live_keys = {j["key"] for j in jobs if j["tier"] != "D"}
    for k, meta in list(db.items()):
        if k in live_keys:
            if meta.get("miss_count"):
                db[k]["miss_count"] = 0
            continue
        # Some feeds are rolling windows (Apple shows only the 20 newest jobs), so a
        # job can vanish for one scan and come back. Require CLOSE_GRACE consecutive
        # misses before declaring it closed — avoids spurious "job closed" alerts.
        misses = meta.get("miss_count", 0) + 1
        db[k]["miss_count"] = misses
        if misses >= CLOSE_GRACE and not meta.get("closed_notified"):
            closed.append((k, meta))
            db[k]["closed_notified"] = True
            db[k]["closed_at"] = now

    print(f"\n  🆕 חדשות: {len(new)}   ❌ נסגרו: {len(closed)}")

    # digest
    lines = [f"# ChipWatch — עדכון {now}\n"]
    relevant_new = [j for j in new if j["tier"] in ("A", "B")]
    if relevant_new:
        lines.append(f"## 🆕 {len(relevant_new)} משרות חדשות\n")
        for j in sorted(relevant_new, key=lambda x: x["tier"]):
            lines.append(f"- **[{j['company']}] {j['title']}** — {j.get('location','')} · {j['tier_label']}"
                         + (f" · {j['hours']}" if j.get("hours") else "")
                         + (f" · ⚠️ איסוף קורות חיים" if j.get("pipeline") else "")
                         + f"\n  {j['url']}")
    else:
        lines.append("## ✅ אין משרות חדשות מאז הסריקה הקודמת\n")
    if closed:
        lines.append(f"\n## ❌ נסגרו ({len(closed)})\n")
        for k, m in closed:
            lines.append(f"- [{m['company']}] {m['title']}")
    lines.append("\n---\n### מצב מקורות\n")
    for k, v in sorted(status.items()):
        lines.append(f"- {k}: {v} משרות")
    digest = "\n".join(lines)
    with open(DIGEST_PATH, "w", encoding="utf-8") as f:
        f.write(digest)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(render_html(jobs, set() if first_run else {j["key"] for j in new}, now))
    print(f"\n  דוח: {REPORT_PATH}\n  סיכום: {DIGEST_PATH}")

    if not args.dry_run:
        save_db(db)
        log(f"scan: {len(jobs)} jobs, {len(new)} new, {len(closed)} closed")

    if relevant_new and not args.init and not args.dry_run and not first_run:
        subject = f"🔔 {len(relevant_new)} משרות סטודנט חדשות בשבבים!"
        body = "\n".join(
            f"• [{j['company']}] {j['title']}\n  {j.get('location','')} · {j['tier_label']}"
            + (f" · {j['hours']}" if j.get("hours") else "")
            + (f" · ⚠️ איסוף קורות חיים" if j.get("pipeline") else "")
            + f"\n  {j['url']}"
            for j in sorted(relevant_new, key=lambda x: x["tier"]))
        sent = notify(cfg, subject, body)
        print("  📨 התראה נשלחה ל:", sent or "אין ערוץ מוגדר — ערוך config.json")
    elif args.init:
        print("  (מצב --init: baseline נשמר, לא נשלחה התראה)")

if __name__ == "__main__":
    main()
