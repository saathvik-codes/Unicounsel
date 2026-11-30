"""Photos and facts about a university, from Wikipedia, Wikimedia Commons and Wikidata.

Images are real, openly licensed files and always carry their author and licence. If nothing is found, nothing is shown.
"""
import json
import re
import urllib.parse
import urllib.request

UA = "UniCounsel/1.0 (student planning tool)"
IMG = re.compile(r"\.(jpe?g|png|webp)$", re.I)
NOISE = re.compile(r"logo|seal|coat of arms|flag|map|diagram|signature|crest|banner|badge|poster|screenshot|chart|portrait|\bsvg\b", re.I)


def _json(url, params=None, timeout=10):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _strip(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def wikipedia(name):
    """{title, extract, image, url} for the best matching article, or None."""
    hits = _json("https://en.wikipedia.org/w/api.php", {"action": "query", "list": "search", "srsearch": f'"{name}"', "srlimit": 1, "format": "json"})["query"]["search"]
    if not hits:
        hits = _json("https://en.wikipedia.org/w/api.php", {"action": "query", "list": "search", "srsearch": f"{name} university", "srlimit": 1, "format": "json"})["query"]["search"]
    if not hits:
        return None
    title = hits[0]["title"]
    s = _json("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title.replace(" ", "_")))
    return {"title": s.get("title"), "extract": s.get("extract") or "", "image": (s.get("originalimage") or s.get("thumbnail") or {}).get("source"),
            "url": ((s.get("content_urls") or {}).get("desktop") or {}).get("page"), "wikidata": s.get("wikibase_item")}


ARCHIVAL = re.compile(r"protest|encampment|\bcamp\b|demolition|palestin|israel|riot|police|strike|arrest|vigil|accident|fire\b|funeral|archive|histor|19[0-9]{2}s?\b|18[0-9]{2}|vintage|old photo|postcard|aerial view from|\bfonds\b", re.I)


def _year(meta, info):
    """Year the photo was taken, or failing that, uploaded."""
    for key in ("DateTimeOriginal", "DateTime"):
        m = re.search(r"(19|20)\d{2}", _strip((meta.get(key) or {}).get("value")))
        if m:
            return int(m.group()), True
    m = re.match(r"(\d{4})", info.get("timestamp") or "")
    return (int(m.group(1)) if m else 0), False


def gallery(name, limit=12):
    """Recent, openly licensed photos of the campus from Wikimedia Commons, newest first:
    [{url, thumb, title, author, license, page, year}]"""
    cands, seen = [], set()
    tokens = [t for t in re.findall(r"[a-z]{4,}", name.lower()) if t not in ("university", "college", "institute", "technology", "school")]
    for term in (f"{name} campus", f"{name} building", f"{name} students", name):
        data = _json("https://commons.wikimedia.org/w/api.php", {
            "action": "query", "generator": "search", "gsrsearch": term, "gsrnamespace": 6, "gsrlimit": 40, "prop": "imageinfo",
            "iiprop": "url|extmetadata|size|timestamp", "iiurlwidth": 900, "format": "json"})
        for page in sorted((data.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0)):
            info = (page.get("imageinfo") or [{}])[0]
            title = page.get("title", "")
            if not info.get("thumburl") or not IMG.search(title) or NOISE.search(title) or ARCHIVAL.search(title) or title in seen:
                continue
            if info.get("width", 0) < 1000 or (tokens and not any(t in title.lower() for t in tokens)):
                continue
            meta = info.get("extmetadata") or {}
            if ARCHIVAL.search(_strip((meta.get("ImageDescription") or {}).get("value"))[:300]):
                continue
            year, taken = _year(meta, info)
            if year < (2008 if taken else 2012):
                continue
            seen.add(title)
            cands.append({"url": info.get("url"), "thumb": info.get("thumburl"), "title": re.sub(r"^File:|\.[a-z]+$", "", title, flags=re.I).replace("_", " "),
                          "author": _strip((meta.get("Artist") or {}).get("value"))[:80] or "Unknown", "license": (meta.get("LicenseShortName") or {}).get("value") or "",
                          "page": info.get("descriptionurl"), "year": year})
        if len(cands) >= limit * 2:
            break
    cands.sort(key=lambda c: -c["year"])
    return cands[:limit]


def facts(qid):
    """A few verifiable facts from Wikidata: founded, students, staff, motto, type."""
    if not qid:
        return {}
    ent = _json(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json")["entities"][qid]
    claims = ent.get("claims", {})

    def first(prop):
        for c in claims.get(prop, []):
            v = (c.get("mainsnak") or {}).get("datavalue", {}).get("value")
            if v is not None:
                return v
        return None

    out = {}
    inception = first("P571")
    if isinstance(inception, dict) and inception.get("time"):
        out["founded"] = inception["time"][1:5]
    for key, prop in (("students", "P2196"), ("staff", "P1128"), ("academic_staff", "P1128")):
        v = first(prop)
        if isinstance(v, dict) and v.get("amount"):
            out[key] = int(float(v["amount"]))
    motto = first("P1451")
    if isinstance(motto, dict) and motto.get("text"):
        out["motto"] = motto["text"]
    out["label"] = (ent.get("labels", {}).get("en") or {}).get("value")
    return out
