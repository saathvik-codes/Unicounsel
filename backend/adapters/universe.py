"""Every university in a country, live from OpenAlex, with what each one is strong in.

Used to match a student against all universities in the countries they chose, not only the ones we hold fee records for.
Each record carries OpenAlex's topic counts, so "strong in Computer Science" is measured from the university's own research output.
"""
import json
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import cache

UA = "UniCounsel/1.0 (student planning tool)"
SELECT = "id,display_name,country_code,geo,homepage_url,works_count,cited_by_count,topics"


def _json(url, params):
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def _page(code, page):
    return _json("https://api.openalex.org/institutions", {"filter": f"type:education,country_code:{code}", "per-page": 100, "page": page, "select": SELECT, "sort": "cited_by_count:desc"})


def _shape(i):
    geo = i.get("geo") or {}
    return {
        "id": (i.get("id") or "").rsplit("/", 1)[-1], "name": i.get("display_name"), "country_code": i.get("country_code"), "country": geo.get("country"),
        "city": geo.get("city"), "lat": geo.get("latitude"), "lon": geo.get("longitude"), "website": i.get("homepage_url"),
        "papers": i.get("works_count") or 0, "citations": i.get("cited_by_count") or 0,
        "topics": [{"name": t.get("display_name") or "", "field": ((t.get("field") or {}).get("display_name")) or "", "subfield": ((t.get("subfield") or {}).get("display_name")) or "",
                    "count": t.get("count") or 0} for t in (i.get("topics") or [])],
    }


def _fetch(code):
    first = _page(code, 1)
    total = first["meta"]["count"]
    pages = min(8, (total + 99) // 100)  # the 800 most-cited universities in a country covers every one that matters
    rows = list(first["results"])
    if pages > 1:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for r in pool.map(lambda p: _page(code, p), range(2, pages + 1)):
                rows.extend(r["results"])
    return {"total": total, "results": [_shape(i) for i in rows]}


def country(code):
    """{total, results:[...]} for an ISO country code, cached for a day."""
    return cache.get(f"universe|{code.upper()}", lambda: _fetch(code.upper()), 24 * 3600) or {"total": 0, "results": []}
