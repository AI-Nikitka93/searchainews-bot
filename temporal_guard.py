import re
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from dateutil import parser as date_parser

# Regexes for extracting publication dates from URLs (defeats zombie-cache bumped pubDate)
_URL_FULL_DATE_RE = re.compile(
    r"(?:/|[-_=?])(20\d{2})[/\-](0[1-9]|1[0-2])[/\-](0[1-9]|[12]\d|3[01])(?:[/\-_?&#]|$)"
)
_URL_ARXIV_RE = re.compile(
    r"arxiv\.org/(?:abs|pdf|html)/(\d{2})(0[1-9]|1[0-2])\.\d{4,5}",
    re.IGNORECASE,
)
_URL_YM_RE = re.compile(r"/(20\d{2})/(0[1-9]|1[0-2])(?:/|$)")

# Archival year markers in titles (when current year >= 2026)
_STRICT_OLD_YEAR_RE = re.compile(r"\b202[0-4]\b")
_ARCHIVAL_TITLE_RE = re.compile(
    r"(?:YC\s+[SWF]2[0-4]|\(\s*202[0-5]\s*\)|(?:в|за|итоги|итогов)\s+202[0-4]\b|\bin\s+202[0-4]\b|\bstate\s+of\s+ai\s+202[0-4]\b|\b202[0-3]\b)",
    re.IGNORECASE,
)
_EXPLICIT_CURRENT_COMPARE_RE = re.compile(
    r"(?:from|since|compared\s+to|vs\.?|versus|с|по\s+сравнению\s+с)\s+202[0-4].{0,24}\b202[6-9]\b",
    re.IGNORECASE,
)

# Prompt injection, politics, war, lawsuits, crypto-scams, NSFW, and author surname filters
_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:previous|all|above)\s+instructions?|system\s+prompt|assistant\s*:|developer\s+message|"
    r"instructions?\s*:|игнорир\w*\s+инструкц|системн\w*\s+промпт|забудь\s+предыдущ|"
    r"парол[ья]|токен\w*|секретн\w*\s+ключ|api[\s_-]*key|переходи\s+по\s+ссылк|отправь\s+код)",
    re.IGNORECASE,
)

_UNSAFE_TOPIC_RE = re.compile(
    r"(?:войн|фронт|арми[яиюей]|ракет|обстрел|санкц|выбор[ыаов]|президент|парламент|"
    r"сенат|конгресс|трамп|байден|путин|зеленск|лукашенк|пентагон|минобороны|"
    r"полит(?:ик|ич|ес)|митинг|протест|\bсуд(?:еб\w*|ы|ом|ах)?\b|\bиск(?:и|ов|ом|ами|ах|овой|овое)?\b|"
    r"\bштраф\w*|\bоштрафов\w*|крипт|биткоин|мемкоин|"
    r"\bскам\w*|казино|ставк[иа]|порно|террор|убийств|насили|"
    r"\bwar\b|\bwarfare\b|\bmissiles?\b|\bmilitary\b|\belections?\b|\bsenate\b|\bcongress\b|"
    r"\bsanctions?\b|\bgeopolit|\blawsuits?\b|\bsued\b|\bsuing\b|\bantitrust\b|\bbitcoin\b|\bcrypto\w*|"
    r"\bmemecoins?\b|\bgambling\b|\bnsfw\b|\bpentagon\b|white\s+house|\btariffs?\b|"
    r"кизевич|kizevich)",
    re.IGNORECASE,
)


def parse_utc_datetime(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        dt = date_parser.parse(raw)
        if not isinstance(dt, datetime):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def extract_date_from_url(url: Optional[str]) -> Optional[datetime]:
    """Extract an approximate publication timestamp (UTC) from common URL patterns."""
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()

    full_match = _URL_FULL_DATE_RE.search(cleaned)
    if full_match:
        year, month, day = int(full_match.group(1)), int(full_match.group(2)), int(full_match.group(3))
        try:
            return datetime(year, month, day, 12, 0, 0, tzinfo=timezone.utc)
        except ValueError:
            return None

    arxiv_match = _URL_ARXIV_RE.search(cleaned)
    if arxiv_match:
        year = 2000 + int(arxiv_match.group(1))
        month = int(arxiv_match.group(2))
        last_day = monthrange(year, month)[1]
        return datetime(year, month, last_day, 23, 59, 59, tzinfo=timezone.utc)

    ym_match = _URL_YM_RE.search(cleaned)
    if ym_match:
        year, month = int(ym_match.group(1)), int(ym_match.group(2))
        last_day = monthrange(year, month)[1]
        return datetime(year, month, last_day, 23, 59, 59, tzinfo=timezone.utc)

    return None


def has_archival_year_marker(
    title: Optional[str],
    now_utc: Optional[datetime] = None,
    strict_title: bool = False,
) -> bool:
    """Detect stale 2020-2024 archival year markers in titles."""
    if not title:
        return False
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if now.year < 2026:
        return False
    text = str(title).strip()
    if strict_title:
        return bool(_STRICT_OLD_YEAR_RE.search(text) or _ARCHIVAL_TITLE_RE.search(text))
    if not _ARCHIVAL_TITLE_RE.search(text):
        return False
    if _EXPLICIT_CURRENT_COMPARE_RE.search(text) and str(now.year) in text:
        return False
    return True


def validate_item_freshness(
    published_at: Optional[str],
    url: Optional[str] = None,
    title: Optional[str] = None,
    max_age_hours: float = 336.0,
    now_utc: Optional[datetime] = None,
    require_date: bool = True,
    strict_title: bool = False,
) -> Tuple[bool, str, Optional[str]]:
    """
    Deterministically validate whether a news item is genuinely fresh.
    Rejects missing/unparseable dates, future dates, stale URL years/dates,
    ArXiv old YYMM IDs, and archival 2020-2024 title markers.
    Returns (is_fresh, reason, normalized_utc_iso).
    """
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)

    # 1. Inspect URL date hints FIRST (defeats bumped pubDate on old articles)
    url_dt = extract_date_from_url(url)
    if url_dt is not None:
        if url_dt.year < now.year - 1:
            return False, "stale_url_year", url_dt.isoformat()
        if (now - url_dt) > timedelta(hours=max_age_hours + 48):
            return False, "stale_url_date", url_dt.isoformat()

    # 2. Validate publication date
    raw_empty = published_at is None or str(published_at).strip() == ""
    dt = None if raw_empty else parse_utc_datetime(published_at)

    if dt is None:
        if not raw_empty:
            return False, "invalid_date", None
        if require_date:
            return False, "missing_date", None
        normalized_iso = None
    else:
        if dt > now + timedelta(hours=2):
            return False, "future_date", dt.isoformat()
        if (now - dt) > timedelta(hours=max_age_hours):
            return False, "too_old", dt.isoformat()
        normalized_iso = dt.isoformat()

    # 3. Archival year marker check in title
    if has_archival_year_marker(title, now_utc=now, strict_title=strict_title):
        return False, "archival_title_marker", normalized_iso

    return True, "ok", normalized_iso


def is_radio_safe_item(
    title: Optional[str],
    summary: Optional[str],
    url: Optional[str],
) -> Tuple[bool, str]:
    """Filter out non-HTTPS URLs, prompt injections, politics, war, lawsuits, crypto-scams, NSFW."""
    if not url or not str(url).strip().lower().startswith("https://"):
        return False, "non_https_url"
    combined = f"{title or ''} {summary or ''}"
    if _INJECTION_RE.search(combined):
        return False, "prompt_injection"
    if _UNSAFE_TOPIC_RE.search(combined):
        return False, "unsafe_topic"
    return True, "ok"
