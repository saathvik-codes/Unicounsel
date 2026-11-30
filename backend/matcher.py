"""University matching, in one place.

Every factor is a number between 0 and 1 worked out from the person's own answers and the university's own record, then weighted.
Nothing is a fixed score for a category, so two universities only tie when they genuinely fit the same way.
"""
import json
import re

MATCHER_VERSION = 3

WEIGHTS = {'field': 22, 'budget': 22, 'country': 18, 'level': 12, 'academics': 12, 'english': 8, 'scholarship': 6}

# What each interest means in course names
FIELD_WORDS = {
    'computer': ['computer', 'computing', 'software', 'information technology', 'it ', 'data', 'cyber', 'artificial', 'informatics', 'network'],
    'data': ['data', 'analytics', 'statistic', 'machine learning', 'artificial', 'computer'],
    'business': ['business', 'commerce', 'management', 'mba', 'accounting', 'finance', 'marketing', 'economics', 'entrepreneur'],
    'engineering': ['engineering', 'mechanical', 'civil', 'electrical', 'electronic', 'chemical', 'mechatronic', 'aerospace', 'technology'],
    'medicine': ['medicine', 'medical', 'nursing', 'health', 'pharmacy', 'biomedical', 'dental', 'clinical', 'midwifery', 'public health'],
    'psychology': ['psychology', 'counselling', 'behaviour', 'social work', 'mental'],
    'law': ['law', 'legal', 'justice', 'criminology'],
    'arts': ['art', 'design', 'creative', 'media', 'film', 'music', 'architecture', 'communication', 'humanities', 'literature'],
    'science': ['science', 'biology', 'chemistry', 'physics', 'mathematics', 'environment', 'agri'],
    'education': ['education', 'teaching', 'pedagog'],
}

LEVEL_FIT = {  # what someone with this qualification is applying for next
    '10th': (['diploma', 'foundation', 'certificate'], ['undergraduate', 'bachelor']),
    '12th': (['undergraduate', 'bachelor'], ['diploma', 'foundation']),
    'undergraduate': (['postgraduate', 'master', 'mba', 'graduate'], ['phd', 'doctor', 'research']),
    'postgraduate': (['phd', 'doctor', 'research', 'postgraduate'], ['master']),
}


def _num(text):
    m = re.search(r'\d+(?:\.\d+)?', str(text or '').replace(',', ''))
    return float(m.group()) if m else None


def _cost(value):
    n = _num(value)
    return n


def _list(text):
    text = str(text or '').strip()
    if not text:
        return []
    if text.startswith('['):
        try:
            return [str(x).strip() for x in json.loads(text) if str(x).strip()]
        except ValueError:
            pass
    return [p.strip() for p in re.split(r'[,;/]|\band\b', text.strip('[]')) if p.strip()]


def _words(text):
    return set(re.findall(r'[a-z]{3,}', str(text or '').lower()))


def _field_fit(wanted, course, level_text):
    interests = _list(wanted)
    if not interests:
        return 0.55, None
    haystack = f'{course} {level_text}'.lower()
    best, label = 0.0, None
    for interest in interests:
        low = interest.lower()
        if low in haystack:
            return 1.0, interest
        score = 0.0
        for key, words in FIELD_WORDS.items():
            if key in low or any(w.strip() in low for w in words[:2]):
                hits = [w for w in words if w in haystack]
                if hits:
                    score = max(score, min(0.9, 0.55 + 0.1 * len(hits)))
        shared = _words(low) & _words(haystack)
        if shared:
            score = max(score, min(0.85, 0.5 + 0.2 * len(shared)))
        if score > best:
            best, label = score, interest
    return (best, label) if best else (0.12, None)


def _level_fit(qualification, program_level, course):
    qual = str(qualification or '').strip().lower()
    text = f'{program_level} {course}'.lower()
    for key, (primary, secondary) in LEVEL_FIT.items():
        if key in qual:
            if any(p in text for p in primary):
                return 1.0
            if any(s in text for s in secondary):
                return 0.55
            return 0.12
    return 0.5


def _gpa_on_four(marks):
    """Turn '85%', '8.5 CGPA' or '3.4/4.0' into a rough 4.0 scale so it can sit next to a university's stated minimum."""
    text = str(marks or '').lower()
    n = _num(text)
    if n is None:
        return None
    if '%' in text or n > 10:
        return min(4.0, n / 25.0)
    if n > 4.3:
        return min(4.0, n / 2.5)
    return n


def _ielts_from(text):
    text = str(text or '').lower()
    n = _num(text)
    if n is None:
        return None
    if 'toefl' in text or n > 12:
        return max(4.0, min(9.0, 5.5 + (n - 60) * 0.05))
    return n


def _required_ielts(text):
    nums = [float(x) for x in re.findall(r'\d+(?:\.\d+)?', str(text or ''))]
    nums = [x for x in nums if 4 <= x <= 9]
    return sum(nums) / len(nums) if nums else None


def score_university(answers, uni):
    """Returns (score 0-100, reasons) for one university."""
    reasons = []
    parts = {}

    # Country
    wanted = [c.lower() for c in _list(answers.get('question_1_preferred_countries'))]
    country = str(uni.get('country') or '').strip().lower()
    if wanted:
        hit = any(country == c or country in c or c in country for c in wanted)
        parts['country'] = 1.0 if hit else 0.05
        if hit:
            reasons.append(f"In {uni.get('country')}, one of your chosen countries")
    else:
        parts['country'] = 0.55

    # Budget
    low = float(answers.get('question_5_budget_min') or 0)
    high = float(answers.get('question_5_budget_max') or 0) or 100000.0
    cost = _cost(uni.get('total_estimated_cost'))
    if cost is None:
        t, l = _cost(uni.get('tuition_fee_annual')), _cost(uni.get('living_cost_annual'))
        cost = (t or 0) + (l or 0) if (t or l) else None
    if cost is None:
        parts['budget'] = 0.4
    elif cost <= high:
        parts['budget'] = 1.0 if cost >= low else 0.85 + 0.15 * (cost / low if low else 1)
        reasons.append(f"About ${cost:,.0f} a year, inside your ${high:,.0f} budget")
    else:
        over = (cost - high) / high
        parts['budget'] = max(0.0, 1 - over * 2)
        if over < 0.25:
            reasons.append(f"Slightly over budget, ${cost - high:,.0f} a year more than you planned")

    # Field of study
    course = str(uni.get('course') or '')
    parts['field'], label = _field_fit(answers.get('question_3_preferred_stream'), course, uni.get('program_level'))
    if label and parts['field'] >= 0.6:
        reasons.append(f"{course or 'Course'} fits your interest in {label}")

    # Study level
    parts['level'] = _level_fit(answers.get('question_2_study_level'), uni.get('program_level'), course)

    # Academic fit: your marks against the stated minimum
    mine, need = _gpa_on_four(answers.get('question_7_admission_readiness')), _gpa_on_four(uni.get('cgpa'))
    if mine is None:
        parts['academics'] = 0.5
    elif need is None:
        parts['academics'] = 0.6
    else:
        gap = mine - need
        parts['academics'] = 1.0 if gap >= 0.5 else 0.85 if gap >= 0 else 0.5 if gap >= -0.3 else 0.15
        if gap >= 0:
            reasons.append('Your marks meet the usual entry requirement')

    # English
    mine_e, need_e = _ielts_from(answers.get('question_8_language_proficiency')), _required_ielts(uni.get('ielts'))
    if need_e is None:
        parts['english'] = 0.7
    elif mine_e is None:
        parts['english'] = 0.35
    else:
        gap = mine_e - need_e
        parts['english'] = 1.0 if gap >= 0 else 0.6 if gap >= -0.5 else 0.2
        if gap >= 0:
            reasons.append(f"Your English score covers the IELTS {need_e:.1f} they ask for")

    # Scholarships
    count = len(_list(uni.get('scholarships')))
    interest = str(answers.get('question_11_scholarship_interest') or '').lower()
    wants = interest == 'yes' or answers.get('question_11_scholarship_need') in (1, True, '1')
    parts['scholarship'] = min(1.0, 0.35 + 0.2 * count) if wants else (min(1.0, 0.45 + 0.1 * count) if count else 0.4)
    if wants and count:
        reasons.append(f"{count} scholarship{'s' if count != 1 else ''} listed")

    score = sum(WEIGHTS[k] * parts[k] for k in WEIGHTS)
    return round(min(100.0, score), 1), reasons[:3]


# interest keyword -> the OpenAlex research fields that measure it
OPENALEX_FIELDS = {
    ("computer", "software", "informatics", "artificial", "cyber", "programming", "data science", "machine learning", "information technology"): {"Computer Science"},
    ("engineering", "mechanical", "civil", "electrical", "aerospace", "mechatronic", "chemical eng"): {"Engineering"},
    ("business", "commerce", "management", "mba", "accounting", "finance", "marketing", "economics", "entrepreneur"): {"Business, Management and Accounting", "Economics, Econometrics and Finance"},
    ("medicine", "medical", "nursing", "health", "pharmacy", "dental", "biomedical", "clinical"): {"Medicine", "Nursing", "Health Professions", "Dentistry", "Pharmacology, Toxicology and Pharmaceutics"},
    ("psychology", "counselling", "behaviour"): {"Psychology"},
    ("law", "legal", "justice", "criminology", "politic", "sociology", "social work", "education", "teaching"): {"Social Sciences"},
    ("art", "design", "creative", "media", "film", "music", "architecture", "communication", "humanities", "literature", "history", "language"): {"Arts and Humanities"},
    ("physics", "astronomy"): {"Physics and Astronomy"}, ("chemistry",): {"Chemistry"}, ("mathematics", "maths", "statistics"): {"Mathematics"},
    ("biology", "biotech", "genetics", "agricultur", "life science"): {"Biochemistry, Genetics and Molecular Biology", "Agricultural and Biological Sciences", "Immunology and Microbiology", "Neuroscience"},
    ("environment", "sustainab", "climate", "geology", "earth"): {"Environmental Science", "Earth and Planetary Sciences"},
}
# for the broad "Social Sciences" and "Computer Science" fields, narrow by subfield when the interest is specific
SUBFIELD_HINTS = {"law": "law", "legal": "law", "education": "education", "teaching": "education", "politic": "political", "sociology": "sociology", "data science": "artificial intelligence|information systems|computer", "machine learning": "artificial intelligence", "artificial": "artificial intelligence", "cyber": "security|computer networks|information systems"}


def _interest_matchers(wanted):
    """(research fields, extra words) that count as the student's interests. A university's work in these is measured from its topic counts."""
    fields, words, subs = set(), set(), []
    for interest in _list(wanted):
        low = interest.lower()
        matched = False
        for keys, fs in OPENALEX_FIELDS.items():
            if any(k in low for k in keys):
                fields |= fs
                matched = True
        for k, sub in SUBFIELD_HINTS.items():
            if k in low:
                subs.append(sub)
        if not matched:
            words.update(w for w in re.findall(r"[a-z]{4,}", low) if w not in ("science", "studies", "technology", "management"))
    return fields, words, subs


def field_hits(wanted, topics):
    """(papers in the student's interests, share of all the university's papers) from its OpenAlex topic counts."""
    fields, words, subs = _interest_matchers(wanted)
    total = sum(t["count"] for t in topics)
    if not (fields or words) or not total:
        return None
    sub_rx = re.compile("|".join(subs), re.I) if subs else None

    def hit(t):
        if t["field"] in fields:
            return not sub_rx or t["field"] not in ("Social Sciences", "Computer Science") or bool(sub_rx.search(t["subfield"] + " " + t["name"]))
        return any(w in f"{t['name']} {t['subfield']}".lower() for w in words)

    n = sum(t["count"] for t in topics if hit(t))
    return n, n / total


def rank_live(answers, universities, living_estimate):
    """Score every university in the student's chosen countries using only what open data tells us:
    how strong it is in the student's field (both how large its output is there and how much of its work it is),
    and whether estimated living costs fit the budget. Tuition, entry requirements and scholarships are not in open data,
    so they are left out rather than guessed. Scores run from 30 to 90: three known factors are not seven."""
    import math
    universities = [u for u in universities if u.get("papers", 0) >= 300]  # a research institute with a handful of papers is not a university to apply to
    hits = {u["id"]: field_hits(answers.get("question_3_preferred_stream"), u["topics"]) for u in universities}
    known = [h for h in hits.values() if h]
    best_hit = max([h[0] for h in known] or [0])
    best_share = max([h[1] for h in known] or [0])
    high = float(answers.get("question_5_budget_max") or 0) or 100000.0
    fit = None
    if living_estimate:
        fit = 1.0 if living_estimate <= 0.4 * high else max(0.0, 1 - (living_estimate - 0.4 * high) / (0.8 * high))
    out = []
    for u in universities:
        reasons = [f"In {u['country']}, one of your chosen countries"]
        h = hits[u["id"]]
        fs = None
        if h and best_hit:
            size = math.log1p(h[0]) / math.log1p(best_hit)
            share = h[1] / best_share if best_share else 0
            fs = 0.6 * size + 0.4 * min(1.0, share)
            if fs >= 0.55:
                reasons.append(f"Strong in your field: about {h[0]:,} papers there, {h[1] * 100:.0f}% of its output")
            elif h[0]:
                reasons.append(f"Some work in your field ({h[0]:,} papers)")
        blend = fs if fit is None else (fit if fs is None else 0.75 * fs + 0.25 * fit)
        score = 30 + 60 * (blend if blend is not None else 0.5)
        if living_estimate:
            reasons.append(f"Living costs about ${living_estimate:,.0f} a year (estimated)" + (", inside your budget" if fit and fit >= 0.9 else ""))
        reasons.append("Tuition is not published in open data")
        out.append((u, round(min(90.0, score), 1), reasons[:4]))
    out.sort(key=lambda x: (-x[1], -x[0]["citations"]))
    return out
