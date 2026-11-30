"""Scholarships as a university publishes them.

We open the university's own scholarship page (robots.txt respected) and list the awards it names, with any amount or closing date
printed next to the name. Nothing is estimated: if the page does not show a figure, the card says so.
"""
import re
import time
import urllib.parse
from html import unescape

from . import fees
from .fees import AMOUNT, CUR, LINK, _allowed, _get, _text

NAME_WORDS = re.compile(r"scholarship|bursar|award|fellowship|grant|prize|stipend|studentship", re.I)
SKIP = re.compile(r"found the right|find the right|winner|finalist|ceremony|conference|announce|congratulat|call for|how to apply|apply now|search|find a|all scholarships|view all|sign in|log ?in|menu|accept|cookie|news|events|contact|faq|terms|privacy|deadline[s]?$", re.I)
HEAD = re.compile(r"<(h[2-4])\b[^>]*>(.*?)</\1>", re.I | re.S)
DEADLINE = re.compile(r"(?:clos(?:es|ing)(?: date)?|deadline|apply by|applications? due|due)[:\s-]{0,3}(?:on |by )?((?:\d{1,2}(?:st|nd|rd|th)?\s+[A-Z][a-z]{2,8}\.?,?\s+\d{4})|(?:[A-Z][a-z]{2,8}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})|(?:\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}))", re.I)
LEVEL = [("PhD or research", r"phd|doctor|research|hdr"), ("Postgraduate", r"postgrad|master|graduate"), ("Undergraduate", r"undergrad|bachelor"), ("International students", r"international|overseas"), ("Need based", r"need|equity|access|hardship|low[- ]income"), ("Merit", r"merit|excellence|academic|high achiev|dean|vice-chancellor")]


def _kind(name):
    tags = [label for label, rx in LEVEL if re.search(rx, name, re.I)]
    return tags[:2]


def _page_for(site, checked):
    if not site or not _allowed(site):
        return None
    try:
        html, _, final = _get(site)
    except Exception:
        return None
    checked.append(final)
    base = urllib.parse.urlparse(final).netloc.split(":")[0].split(".")[-2:]
    best = []
    for href, label in LINK.findall(html):
        text = _text(label).lower()
        target = urllib.parse.urljoin(final, href.split("#")[0])
        u = urllib.parse.urlparse(target)
        if u.scheme not in ("http", "https") or u.netloc.split(":")[0].split(".")[-2:] != base or re.search(r"\.(pdf|docx?)$", u.path.lower()) or re.search(r"(news|event|blog|stor(y|ies)|innovation|press|media|entrepreneur|alumni|careers?|research-impact)", u.path.lower()):
            continue
        score = (4 if re.search(r"scholarship", text + u.path.lower()) else 0) + (2 if re.search(r"bursar|funding|award|financial aid", text + u.path.lower()) else 0) + (1 if "international" in text + u.path.lower() else 0)
        if score >= 2:
            best.append((score, target))
    seen, pages = set(), []
    for _, t in sorted(best, reverse=True):
        if t not in seen:
            seen.add(t)
            pages.append(t)
    if not pages:
        root = f"{urllib.parse.urlparse(final).scheme}://{urllib.parse.urlparse(final).netloc}"
        pages = [root + g for g in ("/scholarships", "/study/scholarships", "/international/scholarships", "/admissions/scholarships", "/fees-and-scholarships", "/fees-and-funding", "/financial-aid", "/funding", "/scholarships-and-funding", "/study/fees-and-funding")]
    return pages[:3]


def lookup(site, budget=7.0):
    """{found, items:[{name, kind, amount, currency, deadline, url}], page, note}"""
    fees._deadline[0] = time.time() + budget
    checked = []
    pages = _page_for(site, checked)
    if pages is None:
        return {"found": False, "items": [], "checked": checked, "note": "The website could not be read or asks automated tools not to read it"}
    items, page_used = [], None
    for page in pages:
        if not _allowed(page):
            continue
        try:
            html, _, final = _get(page)
        except Exception:
            continue
        checked.append(final)
        text = _text(html)
        found = []
        for _tag, inner in HEAD.findall(html):
            name = _text(inner)
            if not (8 <= len(name) <= 110) or not NAME_WORDS.search(name) or SKIP.search(name):
                continue
            pos = text.find(name)
            window = text[pos + len(name): pos + len(name) + 450] if pos >= 0 else ""
            window = re.split(r"(?=\b[A-Z][^.]{0,60}(?:Scholarship|Award|Bursary)\b)", window)[0]
            amt = AMOUNT.search(window)
            dl = DEADLINE.search(window)
            link = None
            for href, label in LINK.findall(html):
                if name.lower()[:30] in _text(label).lower():
                    link = urllib.parse.urljoin(final, href.split("#")[0])
                    break
            amount = None
            if amt:
                value = float((amt.group("n") or amt.group("n2")).replace(",", "").replace(" ", ""))
                if 500 <= value <= 300000:
                    amount = {"amount": value, "currency": CUR.get(amt.group("cur") or amt.group("cur2"), amt.group("cur") or amt.group("cur2"))}
            found.append({"name": name, "kind": _kind(name + " " + window[:200]), "amount": amount["amount"] if amount else None, "currency": amount["currency"] if amount else None,
                          "deadline": dl.group(1) if dl else None, "url": link or final})
        body = re.sub(r"(?is)<(header|footer|nav|aside)\b.*?</\1>", " ", html)
        for href, label in LINK.findall(body):
            name = _text(label)
            if not (10 <= len(name) <= 100) or not NAME_WORDS.search(name) or SKIP.search(name) or re.search(r"\.(pdf|docx?)$", href.lower()):
                continue
            found.append({"name": name, "kind": _kind(name), "amount": None, "currency": None, "deadline": None, "url": urllib.parse.urljoin(final, href.split("#")[0])})
        uniq, names = [], set()
        for f in found:
            if f["name"].lower() not in names:
                names.add(f["name"].lower())
                uniq.append(f)
        if uniq:
            items, page_used = uniq[:14], final
            break
    return {"found": bool(items), "items": items, "page": page_used, "checked": checked,
            "note": "" if items else "No named scholarships could be read from the university's pages"}
