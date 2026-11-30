"""Tuition and fees, looked up from places that actually publish them.

Sources are tried in order and every answer says where it came from, so a number can always be checked:
  1. US universities: the U.S. Department of Education College Scorecard (official data).
  2. Any university: its own website. We read robots.txt first, follow the fees or tuition link from the home page,
     and report amounts that appear next to words like "international", "tuition" or "per year", with the sentence they came from.
If nothing is published, the answer is "not found". Nothing is estimated here.
"""
import json
import os
import re
import time
import urllib.parse
import urllib.request
import urllib.robotparser
from html import unescape

UA = "UniCounselBot/1.0 (+student planning tool; respects robots.txt)"
CUR = {"$": "USD", "US$": "USD", "A$": "AUD", "AU$": "AUD", "C$": "CAD", "CA$": "CAD", "NZ$": "NZD", "€": "EUR", "£": "GBP", "CHF": "CHF"}
CODES = ("USD", "AUD", "CAD", "NZD", "EUR", "GBP", "CHF", "SGD", "HKD", "JPY", "INR")
AMOUNT = re.compile(r"(?P<cur>US\$|AU\$|A\$|CA\$|C\$|NZ\$|\$|€|£|CHF|" + "|".join(CODES) + r")\s?(?P<n>\d{1,3}(?:[,\s]\d{3})+|\d{4,6})(?:\.\d{2})?|(?P<n2>\d{1,3}(?:,\d{3})+|\d{4,6})\s?(?P<cur2>" + "|".join(CODES) + r")\b")
AWARD = re.compile(r"scholarship|award|bursar|grant|prize|funding|stipend|loan|(?<![a-z])aid(?![a-z])|waiver", re.I)
LINK = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
WORDS = re.compile(r"tuition|fees?\b|cost|international", re.I)


_deadline = [0.0]


def _get(url, timeout=6, limit=500_000):
    if _deadline[0] and time.time() > _deadline[0]:
        raise TimeoutError("out of time")
    timeout = min(timeout, 4) if _deadline[0] else timeout
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        ctype = r.headers.get("content-type", "")
        return r.read(limit).decode("utf-8", "ignore"), ctype, r.geturl()


def _allowed(url):
    parts = urllib.parse.urlparse(url)
    rp = urllib.robotparser.RobotFileParser()
    try:
        body, _, _ = _get(f"{parts.scheme}://{parts.netloc}/robots.txt", timeout=4, limit=100_000)
        rp.parse(body.splitlines())
    except Exception:
        return True  # no robots.txt to read
    return rp.can_fetch(UA, url)


def _text(html):
    html = re.sub(r"(?is)<(script|style|noscript|svg).*?</\1>", " ", html)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html))).strip()


# ---- 1. College Scorecard (US) ------------------------------------------------------------------------------------
def scorecard(name):
    key = os.environ.get("COLLEGE_SCORECARD_API_KEY") or "DEMO_KEY"
    fields = "school.name,school.school_url,latest.cost.tuition.in_state,latest.cost.tuition.out_of_state,latest.cost.avg_net_price.overall,latest.student.size"
    url = "https://api.data.gov/ed/collegescorecard/v1/schools?" + urllib.parse.urlencode({"api_key": key, "school.name": name, "fields": fields, "per_page": 1})
    body, _, _ = _get(url, timeout=8)
    rows = json.loads(body).get("results") or []
    if not rows:
        return []
    r = rows[0]
    out = r.get("latest.cost.tuition.out_of_state")
    net = r.get("latest.cost.avg_net_price.overall")
    items = []
    if out:
        items.append({"label": "Tuition for students from outside the state (the rate international students usually pay)", "amount": out, "currency": "USD", "period": "year"})
    if net:
        items.append({"label": "Average net price after aid", "amount": net, "currency": "USD", "period": "year"})
    for it in items:
        it["source"] = "U.S. Department of Education College Scorecard"
        it["source_url"] = "https://collegescorecard.ed.gov/search/?search=" + urllib.parse.quote(r.get("school.name") or name)
    return items


# ---- 2. The university's own website --------------------------------------------------------------------------------
def _candidates(home_url, html):
    base = urllib.parse.urlparse(home_url)
    scored = []
    for href, label in LINK.findall(html):
        text = _text(label).lower()
        target = urllib.parse.urljoin(home_url, href.split("#")[0])
        u = urllib.parse.urlparse(target)
        if u.scheme not in ("http", "https") or u.netloc.split(":")[0].split(".")[-2:] != base.netloc.split(":")[0].split(".")[-2:]:
            continue
        s = 0
        s += 4 if re.search(r"tuition", text + u.path.lower()) else 0
        s += 3 if re.search(r"\bfees?\b|fees-and|fees_and", text + u.path.lower()) else 0
        s += 2 if "international" in text + u.path.lower() else 0
        s += 1 if re.search(r"cost|afford|funding", text + u.path.lower()) else 0
        if s >= 3 and not re.search(r"\.(pdf|docx?|xlsx?)$", u.path.lower()):
            scored.append((s, target))
    seen, ordered = set(), []
    for s, t in sorted(scored, reverse=True):
        if t not in seen:
            seen.add(t)
            ordered.append(t)
    return ordered[:2]


def _amounts(text, page_url):
    found = []
    for m in AMOUNT.finditer(text):
        cur = m.group("cur") or m.group("cur2")
        n = float((m.group("n") or m.group("n2")).replace(",", "").replace(" ", ""))
        if not 1500 <= n <= 200000:
            continue
        start, end = max(0, m.start() - 140), min(len(text), m.end() + 100)
        window = text[start:end]
        if not WORDS.search(window) or AWARD.search(window) or not re.search(r"tuition|\bfees?\b|per (year|semester|term)", window, re.I):
            continue
        score = (3 if "international" in window.lower() else 0) + (2 if re.search(r"tuition", window, re.I) else 0) + (1 if re.search(r"per (year|annum|semester|term)|annual|a year|/year", window, re.I) else 0)
        if score < 2:
            continue
        found.append({"label": "Amount stated on the university's website", "amount": n, "currency": CUR.get(cur, cur), "period": "see page", "snippet": window.strip(), "source": "University website", "source_url": page_url, "_score": score})
    found.sort(key=lambda x: -x["_score"])
    for f in found:
        f.pop("_score", None)
    return found[:3]


GUESSES = ["/tuition", "/fees", "/tuition-and-fees", "/tuition-fees", "/international/fees", "/international/tuition", "/study/fees", "/admissions/tuition-fees", "/international-students/fees", "/costs"]
HUBS = re.compile(r"admission|international|prospective|apply|study|future|undergrad|graduate|programs?|courses?", re.I)


def _hubs(home_url, html):
    base = urllib.parse.urlparse(home_url).netloc.split(":")[0].split(".")[-2:]
    out = []
    for href, label in LINK.findall(html):
        text = _text(label)
        target = urllib.parse.urljoin(home_url, href.split("#")[0])
        u = urllib.parse.urlparse(target)
        if u.scheme in ("http", "https") and u.netloc.split(":")[0].split(".")[-2:] == base and HUBS.search(text + u.path) and not re.search(r"\.(pdf|docx?)$", u.path.lower()) and target not in out:
            out.append(target)
    return out[:3]


def _read(page, checked):
    if not _allowed(page):
        return None
    try:
        html, _, final = _get(page)
    except Exception:
        return None
    checked.append(final)
    return final, html


def website(url):
    checked, items, free = [], [], False
    if not url:
        return {"items": [], "checked": [], "tuition_free": False, "note": "No website on record"}
    if not _allowed(url):
        return {"items": [], "checked": [], "tuition_free": False, "note": "The website asks automated tools not to read it"}
    home = _read(url, checked)
    if not home:
        return {"items": [], "checked": checked, "tuition_free": False, "note": "The website could not be read"}
    final, html = home
    pages = _candidates(final, html)
    if not pages:  # go one level in: admissions or international pages usually link to the fees page
        for hub in _hubs(final, html):
            got = _read(hub, checked)
            if got:
                pages.extend(_candidates(got[0], got[1]))
            if pages:
                break
    if not pages:
        root = f"{urllib.parse.urlparse(final).scheme}://{urllib.parse.urlparse(final).netloc}"
        pages = [root + g for g in GUESSES[:6]]
    for p in pages[:4]:
        got = _read(p, checked)
        if not got:
            continue
        text = _text(got[1])
        if re.search(r"\b(no tuition fees|tuition[- ]free|free of tuition|do not charge tuition)\b", text, re.I):
            free = True
        items.extend(_amounts(text, got[0]))
        if items:
            break
    return {"items": items[:3], "checked": checked, "tuition_free": free, "note": "" if (items or free) else "No fee figures were published on the pages we could read"}


def lookup(name, country_code, site, budget=8.0):
    """{found, items, tuition_free, checked, note}. Stops after `budget` seconds so a slow site never holds a page up."""
    _deadline[0] = time.time() + budget
    items, note = [], ""
    if (country_code or "").upper() == "US" and name:
        try:
            items = scorecard(name)
        except Exception as exc:
            note = f"College Scorecard did not answer ({exc})"
    result = {"items": items, "checked": [], "tuition_free": False, "note": note}
    if not items:
        try:
            result = website(site)
        except Exception as exc:
            result = {"items": [], "checked": [], "tuition_free": False, "note": f"The website could not be read ({str(exc)[:80]})"}
    result["found"] = bool(result["items"] or result.get("tuition_free"))
    return result
