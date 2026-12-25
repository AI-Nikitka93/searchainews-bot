import argparse
from contextlib import closing
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from temporal_guard import (
    is_radio_safe_item,
    parse_utc_datetime,
    validate_item_freshness,
)

LOG = logging.getLogger("export_radio_feed")
MAX_OUTPUT_BYTES = 64 * 1024
CYRILLIC_RE = re.compile(r"[А-ЯЁа-яё]")
LETTER_RE = re.compile(r"[A-Za-zА-ЯЁа-яё]")


def is_mostly_russian(text: str, min_ratio: float = 0.65) -> bool:
    if not text:
        return False
    letters = len(LETTER_RE.findall(text))
    if letters < 12:
        return False
    cyrillic = len(CYRILLIC_RE.findall(text))
    return (cyrillic / letters) >= min_ratio
TRUSTED_FALLBACK_SOURCES = {
    "habr_ai_hub", "habr_ml_hub", "habr_nlp_hub", "habr_data_mining_hub", "habr_bigdata_hub",
    "habr_company_yandex", "habr_company_sber", "habr_company_vk", "habr_company_tbank", "habr_company_just_ai",
    "openai_news", "openai_blog", "deepmind_blog", "anthropic_news", "anthropic_research", "claude_blog",
    "huggingface_blog", "hf_daily_papers", "hf_daily_papers_community", "google_blog_ai", "google_blog_ai_tech",
    "google_research_blog", "microsoft_ai_blog", "microsoft_research_blog", "aws_ml_blog", "apple_ml_research",
    "nvidia_blog", "nvidia_dev_blog", "vllm_blog", "ollama_blog", "together_ai_blog", "qwen_blog", "cohere_blog",
    "mistral_ai_news", "langchain_blog", "llamaindex_blog", "ai2_research", "bair_blog", "latent_space",
    "import_ai", "interconnects_ai", "ahead_of_ai", "turing_post", "aisi_blog", "tldr_ai", "mit_news_ai",
    "mit_news_ml", "mit_tech_review", "ieee_spectrum_ai", "ars_technica_ai", "wired_ai", "techcrunch_feed",
}
STOPWORDS = {
    "a", "an", "the", "and", "or", "for", "of", "to", "in", "on", "with", "by", "from", "at", "is", "are",
    "new", "ai", "how", "why", "what", "в", "на", "и", "с", "для", "от", "по", "о", "как", "что",
}


def load_config(path: Path) -> Dict[str, Any]:
    resolved = path if path.is_absolute() else ROOT / path
    with resolved.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def trim_clean(value: Optional[str], max_chars: int) -> str:
    if not value:
        return ""
    text = re.sub(r"<[^>]+>", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    last_dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if last_dot >= max_chars // 2:
        return cut[: last_dot + 1].strip()
    return cut.rsplit(" ", 1)[0].rstrip(",:;—-") + "…"


def title_tokens(title: str) -> Set[str]:
    norm = re.sub(r"[^a-z0-9а-яё]+", " ", title.lower()).strip()
    return {tok for tok in norm.split() if len(tok) >= 2 and tok not in STOPWORDS}


def jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, len(a | b))


def parse_entities(entities_json: Optional[str]) -> List[str]:
    if not entities_json:
        return []
    try:
        parsed = json.loads(entities_json)
        if isinstance(parsed, list):
            return [str(x).strip()[:40] for x in parsed if str(x).strip()][:8]
    except (ValueError, TypeError):
        pass
    return []


def build_radio_feed(
    db_path: str,
    sources_map: Dict[str, Dict[str, Any]],
    max_age_hours: float = 36.0,
    limit: int = 12,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not Path(db_path).exists():
        LOG.warning("Database %s does not exist; returning empty radio feed.", db_path)
        return {
            "schemaVersion": 1,
            "generatedAt": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "windowHours": int(max_age_hours),
            "items": [],
        }

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
        entities_col = "entities_json" if "entities_json" in cols else "NULL AS entities_json"
        rows = conn.execute(
            f"""
            SELECT source_id, title, url, published_at, raw_summary,
                   impact_score, impact_rationale, {entities_col}
            FROM items
            WHERE published_at IS NOT NULL
              AND url IS NOT NULL
              AND title IS NOT NULL
            ORDER BY published_at DESC
            LIMIT 400
            """
        ).fetchall()

    candidates: List[Tuple[float, Dict[str, Any], Set[str]]] = []
    rejected_counts: Dict[str, int] = {}

    def reject(reason: str) -> None:
        rejected_counts[reason] = rejected_counts.get(reason, 0) + 1

    for row in rows:
        source_id = str(row["source_id"] or "")
        title = trim_clean(row["title"], 160)
        url = str(row["url"] or "").strip()
        published_at = row["published_at"]
        raw_summary = trim_clean(row["raw_summary"], 260)
        impact_rationale = trim_clean(row["impact_rationale"], 320)
        impact_score_raw = row["impact_score"]
        impact_score: Optional[int] = None
        if impact_score_raw is not None:
            try:
                impact_score = int(round(float(impact_score_raw)))
            except (ValueError, TypeError):
                impact_score = None

        src_meta = sources_map.get(source_id, {})
        tier = int(src_meta.get("tier", 3))
        source_name = str(src_meta.get("name", source_id))[:80]

        fresh, reason, norm_iso = validate_item_freshness(
            published_at=published_at,
            url=url,
            title=title,
            max_age_hours=max_age_hours,
            now_utc=now,
            require_date=True,
            strict_title=True,
        )
        if not fresh or not norm_iso:
            reject(reason)
            continue

        pub_dt = parse_utc_datetime(norm_iso)
        if pub_dt is None:
            reject("invalid_date")
            continue
        age_hours = max(0.0, (now - pub_dt).total_seconds() / 3600.0)

        safe_text = f"{impact_rationale} {raw_summary}"
        safe, safe_reason = is_radio_safe_item(title, safe_text, url)
        if not safe:
            reject(safe_reason)
            continue

        has_good_ru = (
            impact_score is not None
            and impact_score >= 3
            and len(impact_rationale) >= 40
            and is_mostly_russian(impact_rationale)
        )
        # Skip items LLM explicitly rated as low-signal noise (1-2).
        if impact_score is not None and impact_score < 3:
            reject("low_score")
            continue

        is_russian_source = (
            source_id.startswith("habr_")
            and bool(CYRILLIC_RE.search(title))
            and len(raw_summary) >= 35
            and is_mostly_russian(raw_summary)
        )
        has_trusted_fallback = (
            (tier <= 2 or source_id in TRUSTED_FALLBACK_SOURCES or is_russian_source)
            and age_hours <= max_age_hours
            and len(title) >= 12
            and len(raw_summary) >= 30
        )

        if not has_good_ru and not has_trusted_fallback:
            reject("low_score_or_unscored")
            continue

        scored = has_good_ru
        summary_ru = impact_rationale if scored else (raw_summary if is_russian_source else "")
        has_ru_text = bool(summary_ru and CYRILLIC_RE.search(summary_ru))
        base_score = float(impact_score if scored and impact_score is not None else 2.5)
        rank = (
            (10.0 if scored else (4.0 if has_ru_text else 0.0))
            + base_score
            + (0.8 if tier == 1 else (0.3 if tier == 2 else 0.0))
            + (0.6 if age_hours <= 3.0 else (0.3 if age_hours <= 12.0 else 0.0))
        )
        breaking = bool((impact_score or 0) >= 5 and age_hours <= 3.0 and tier <= 2)
        item_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]

        item = {
            "id": item_id,
            "sourceId": source_id,
            "sourceName": source_name,
            "tier": tier,
            "title": title,
            "summaryRu": summary_ru,
            "summaryRaw": raw_summary,
            "url": url,
            "publishedAt": pub_dt.replace(microsecond=0).isoformat(),
            "impactScore": impact_score if scored else None,
            "scored": scored,
            "breaking": breaking,
            "entities": parse_entities(row["entities_json"]),
        }
        candidates.append((rank, item, title_tokens(title)))

    candidates.sort(key=lambda entry: (entry[0], entry[1]["publishedAt"]), reverse=True)

    selected: List[Dict[str, Any]] = []
    seen_tokens: List[Set[str]] = []
    per_source: Dict[str, int] = {}
    seen_urls: Set[str] = set()

    for _, item, toks in candidates:
        if len(selected) >= limit:
            break
        if item["url"] in seen_urls:
            continue
        sid = item["sourceId"]
        if per_source.get(sid, 0) >= 2:
            continue
        if toks and any(jaccard(toks, prev) >= 0.55 for prev in seen_tokens):
            continue
        selected.append(item)
        seen_urls.add(item["url"])
        seen_tokens.append(toks)
        per_source[sid] = per_source.get(sid, 0) + 1

    LOG.info(
        "Exported %d radio news items (checked=%d, rejected=%s)",
        len(selected),
        len(rows),
        rejected_counts,
    )

    payload: Dict[str, Any] = {
        "schemaVersion": 1,
        "generatedAt": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "windowHours": int(max_age_hours),
        "items": selected,
    }
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    while len(encoded) > MAX_OUTPUT_BYTES and payload["items"]:
        payload["items"].pop()
        encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Export fresh, radio-safe AI news JSON for Nikitka FM.")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--db-path", default="")
    parser.add_argument("--output", required=True)
    parser.add_argument("--max-age-hours", type=float, default=36.0)
    parser.add_argument("--limit", type=int, default=12)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

    config = load_config(Path(args.config))
    db_path = args.db_path or os.path.expandvars(str(config.get("db_path", "")))
    if not db_path:
        LOG.error("db_path missing in config.yaml")
        return 1

    sources_map: Dict[str, Dict[str, Any]] = {}
    for src in config.get("sources", []):
        if isinstance(src, dict) and src.get("id"):
            sources_map[str(src["id"])] = {
                "name": src.get("name", src["id"]),
                "tier": int(src.get("tier", 3)),
            }

    payload = build_radio_feed(
        db_path=db_path,
        sources_map=sources_map,
        max_age_hours=args.max_age_hours,
        limit=args.limit,
    )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(out_path)
    LOG.info("Wrote %s (%d items, %d bytes)", out_path, len(payload["items"]), out_path.stat().st_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
