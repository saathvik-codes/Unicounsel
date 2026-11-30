"""Requirements and costs read live from a country's official pages.

`data/official_sources.json` only says WHICH official pages to read for each country (immigration service, study-in portal).
All of the content shown to students is fetched from those pages when it is asked for, with the page address and the time it was read.
"""
import json
import re
import time
import urllib.parse
from html import unescape
from pathlib import Path

from . import fees
from .fees import AMOUNT, CUR, _allowed, _get, _text

SOURCES = Path(__file__).resolve().parent.parent / "data" / "official_sources.json"
DOC_HEAD = re.compile(r"document|what you(?:'|’)?ll need|what you need|requirement|evidence|supporting|prove|apply(?:ing)? for|eligib|checklist|you must", re.I)
SKIP_ITEM = re.compile(r"cookie|subscribe|share this|follow us|sign in|log in|skip to|menu|print|download the app|feedback", re.I)
COST_WORD = re.compile(r"tuition|fee|cost|living|per (year|semester|month)|a year|annual|free of charge|no tuition", re.I)


def sources():
    try:
        return json.loads(SOURCES.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _blocks(html):
    """Yield (heading_text, [list items]) pairs from a page, in order."""
    html = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header|form)\b.*?</\1>", " ", html)
    parts = re.split(r"(?i)(<h[1-4]\b[^>]*>.*?</h[1-4]>)", html, flags=re.S)
    heading, out = "", []
    for part in parts:
        m = re.match(r"(?is)<h[1-4]\b[^>]*>(.*?)</h[1-4]>", part)
        if m:
            heading = _text(m.group(1))
            continue
        items = [_text(x) for x in re.findall(r"(?is)<li\b[^>]*>(.*?)</li>", part)]
        paras = [_text(x) for x in re.findall(r"(?is)<p\b[^>]*>(.*?)</p>", part)]
        out.append((heading, [i for i in items if 6 <= len(i) <= 260 and not SKIP_ITEM.search(i)], [p for p in paras if 30 <= len(p) <= 420 and not SKIP_ITEM.search(p)]))
    return out


def requirements(code, budget=10.0):
    """Documents and requirements for a student visa: {found, groups:[{heading, items, source}], sources:[...], note}"""
    cfg = sources().get(code.upper())
    if not cfg or not cfg.get("visa"):
        return {"found": False, "groups": [], "sources": [], "note": "We have not set up an official source for this country yet."}
    fees._deadline[0] = time.time() + budget
    groups, used = [], []
    for url in cfg["visa"][:3]:
        try:
            if not _allowed(url):
                continue
            html, _, final = _get(url, timeout=8)
        except Exception:
            continue
        used.append(final)
        for heading, items, paras in _blocks(html):
            if heading and DOC_HEAD.search(heading) and len(items) >= 2:
                groups.append({"heading": heading[:120], "items": items[:14], "source": final})
        if len(groups) >= 3:
            break
    # de-duplicate groups that repeat the same items
    seen, uniq = set(), []
    for g in groups:
        key = tuple(g["items"][:3])
        if key not in seen:
            seen.add(key)
            uniq.append(g)
    return {"found": bool(uniq), "groups": uniq[:5], "sources": used or cfg["visa"][:1], "name": cfg.get("name"), "note": "" if uniq else "The official page did not list requirements in a form we could read. Open it directly."}


def study_costs(code, budget=10.0):
    """Cost statements from the country's official study-in pages: {found, items:[{text, amounts, source}], sources, note}"""
    cfg = sources().get(code.upper())
    if not cfg or not cfg.get("costs"):
        return {"found": False, "items": [], "sources": [], "note": ""}
    fees._deadline[0] = time.time() + budget
    items, used = [], []
    for url in cfg["costs"][:3]:
        try:
            if not _allowed(url):
                continue
            html, _, final = _get(url, timeout=8)
        except Exception:
            continue
        used.append(final)
        for heading, lis, paras in _blocks(html):
            for text in lis + paras:
                if not COST_WORD.search(text):
                    continue
                amounts = []
                for m in AMOUNT.finditer(text):
                    n = float((m.group("n") or m.group("n2")).replace(",", "").replace(" ", ""))
                    if 300 <= n <= 300000:
                        amounts.append({"amount": n, "currency": CUR.get(m.group("cur") or m.group("cur2"), m.group("cur") or m.group("cur2"))})
                free = bool(re.search(r"no tuition|free of tuition|tuition[- ]free|do not (?:have to )?pay tuition|tuition fees? (?:are|is) (?:not charged|abolished|free)", text, re.I))
                if amounts or free:
                    items.append({"text": text[:320], "amounts": amounts[:3], "tuition_free": free, "heading": heading[:90], "source": final})
        if len(items) >= 4:
            break
    seen, uniq = set(), []
    for it in items:
        if it["text"] not in seen:
            seen.add(it["text"])
            uniq.append(it)
    return {"found": bool(uniq), "items": uniq[:6], "sources": used or cfg["costs"][:1], "name": cfg.get("name"), "note": "" if uniq else "No cost figures could be read from the official pages."}


META = re.compile(r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\']([^"\']+)["\']', re.I)
META2 = re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:name|property)=["\'](?:description|og:description)["\']', re.I)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def programmes(code, budget=9.0):
    """National scholarship programmes for a country, with each page's own description read live: [{name, url, summary, deadline_text}]"""
    cfg = sources().get(code.upper()) or {}
    fees._deadline[0] = time.time() + budget
    out = []
    for p in cfg.get("scholarships", []):
        row = {"name": p["name"], "url": p["url"], "summary": "", "read": False}
        try:
            if _allowed(p["url"]):
                html, _, final = _get(p["url"], timeout=6)
                m = META.search(html) or META2.search(html)
                row["summary"] = _text(unescape(m.group(1)))[:320] if m else ""
                if not row["summary"]:
                    for _h, _items, paras in _blocks(html):
                        good = [p for p in paras if not re.match(r"(?i)^(by |posted|published|\d{1,2} \w+ \d{4}|[A-Z][a-z]{2} \d{1,2}, \d{4})", p)]
                        if good:
                            row["summary"] = good[0][:320]
                            break
                row["url"], row["read"] = final, bool(row["summary"])
        except Exception:
            pass
        out.append(row)
    return out
