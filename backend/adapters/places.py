"""Real places around a campus, from OpenStreetMap (Overpass). Nothing here is made up: if the map has no entry, nothing is shown.

Every place keeps OpenStreetMap's own `wheelchair` tag, so accessibility is reported as yes / limited / no / unknown, never guessed.
"""
import json
import math
import urllib.parse
import urllib.request

OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter", "https://overpass.private.coffee/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
UA = "UniCounsel/1.0 (student planning tool)"

CATEGORIES = {
    "restaurants": {"label": "Restaurants", "icon": "fa-utensils", "q": ['["amenity"~"^(restaurant|fast_food|food_court)$"]']},
    "cafes": {"label": "Cafes", "icon": "fa-mug-hot", "q": ['["amenity"="cafe"]']},
    "groceries": {"label": "Groceries", "icon": "fa-basket-shopping", "q": ['["shop"~"^(supermarket|convenience|greengrocer|grocery)$"]']},
    "transport": {"label": "Transport", "icon": "fa-bus", "q": ['["highway"="bus_stop"]', '["railway"~"^(station|tram_stop|subway_entrance|halt)$"]', '["public_transport"="station"]']},
    "health": {"label": "Health", "icon": "fa-kit-medical", "q": ['["amenity"~"^(pharmacy|clinic|hospital|doctors)$"]']},
    "study": {"label": "Libraries and study", "icon": "fa-book-open", "q": ['["amenity"="library"]']},
    "toilets": {"label": "Public toilets", "icon": "fa-restroom", "q": ['["amenity"="toilets"]']},
}


def _post(url, query, timeout=16):
    req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": query}).encode(), headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _distance_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(a))


def _step_free(tags):
    value = str(tags.get("wheelchair") or "").lower()
    if value in ("yes", "designated"):
        return "yes"
    if value == "limited":
        return "limited"
    if value == "no":
        return "no"
    return "unknown"


def nearby(lat, lon, radius=1200, categories=None):
    """{places:[...], counts:{category: n}, accessibility:{yes, limited, no, unknown}} sorted by distance."""
    wanted = [c for c in (categories or CATEGORIES) if c in CATEGORIES]
    radius = max(200, min(int(radius), 3000))
    parts = []
    for cat in wanted:
        for sel in CATEGORIES[cat]["q"]:
            parts.append(f'nwr{sel}(around:{radius},{lat},{lon});')
    query = f'[out:json][timeout:15];({"".join(parts)});out center tags 250;'
    # Ask every mirror at once and take the first good answer, so one slow server never holds the page up
    from concurrent.futures import ThreadPoolExecutor, as_completed
    data, last = None, None
    pool = ThreadPoolExecutor(max_workers=len(OVERPASS))
    futures = [pool.submit(_post, url, query) for url in OVERPASS]
    try:
        for fut in as_completed(futures, timeout=22):
            try:
                data = fut.result()
                break
            except Exception as exc:
                last = exc
    except Exception as exc:
        last = last or exc
    pool.shutdown(wait=False, cancel_futures=True)
    if data is None:
        raise RuntimeError(f"The map service is busy ({last})")

    places, seen = [], set()
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        plat, plon = el.get("lat") or (el.get("center") or {}).get("lat"), el.get("lon") or (el.get("center") or {}).get("lon")
        if plat is None or plon is None:
            continue
        category = next((c for c in wanted if _matches(tags, c)), None)
        if not category:
            continue
        name = tags.get("name") or tags.get("name:en") or tags.get("brand") or ""
        if not name and category in ("restaurants", "cafes", "groceries", "health", "study"):
            continue  # an unnamed shop is not useful to a student
        key = (name.lower(), round(plat, 4), round(plon, 4))
        if key in seen:
            continue
        seen.add(key)
        places.append({
            "id": f"{el.get('type')}/{el.get('id')}", "name": name or CATEGORIES[category]["label"][:-1], "category": category, "lat": plat, "lon": plon,
            "distance_m": round(_distance_m(lat, lon, plat, plon)),
            "step_free": _step_free(tags),
            "cuisine": (tags.get("cuisine") or "").replace("_", " ").replace(";", ", "),
            "hours": tags.get("opening_hours") or "",
            "website": tags.get("website") or tags.get("contact:website") or "",
            "phone": tags.get("phone") or tags.get("contact:phone") or "",
            "address": " ".join(x for x in [tags.get("addr:housenumber"), tags.get("addr:street")] if x),
            "tactile_paving": tags.get("tactile_paving") == "yes",
            "toilets_step_free": _step_free({"wheelchair": tags.get("toilets:wheelchair")}) if tags.get("toilets:wheelchair") else "unknown",
        })
    places.sort(key=lambda p: p["distance_m"])
    counts = {c: sum(1 for p in places if p["category"] == c) for c in wanted}
    access = {k: sum(1 for p in places if p["step_free"] == k) for k in ("yes", "limited", "no", "unknown")}
    return {"places": places[:300], "counts": counts, "accessibility": access, "radius": radius, "source": "OpenStreetMap contributors"}


def _matches(tags, category):
    am, shop, hw, rw, pt = tags.get("amenity"), tags.get("shop"), tags.get("highway"), tags.get("railway"), tags.get("public_transport")
    return {
        "restaurants": am in ("restaurant", "fast_food", "food_court"),
        "cafes": am == "cafe",
        "groceries": shop in ("supermarket", "convenience", "greengrocer", "grocery"),
        "transport": hw == "bus_stop" or rw in ("station", "tram_stop", "subway_entrance", "halt") or pt == "station",
        "health": am in ("pharmacy", "clinic", "hospital", "doctors"),
        "study": am == "library",
        "toilets": am == "toilets",
    }[category]
