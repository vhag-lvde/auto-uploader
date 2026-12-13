"""
Release Quality Ranking, Language Detection & Clean `[ AF ]` Filename Formatter
=============================================================================
Shared pure logic for planning `360p -> 480p -> 720p -> 1080p` sequential downloads
per language and prioritizing higher-quality sources (`BluRay > WEB-DL > WEBRip > HDRip > DVDRip > HDTC > CAM`).
"""

import re

_CANONICAL_LANG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Hindi", re.compile(r"\b(?:hindi|hin)\b", re.IGNORECASE)),
    ("Tamil", re.compile(r"\b(?:tamil|tam)\b", re.IGNORECASE)),
    ("Telugu", re.compile(r"\b(?:telugu|tel)\b", re.IGNORECASE)),
    ("Malayalam", re.compile(r"\b(?:malayalam|mal)\b", re.IGNORECASE)),
    ("Kannada", re.compile(r"\b(?:kannada|kan)\b", re.IGNORECASE)),
    ("English", re.compile(r"\b(?:english|eng)\b", re.IGNORECASE)),
    ("Punjabi", re.compile(r"\b(?:punjabi|pun)\b", re.IGNORECASE)),
    ("Bengali", re.compile(r"\b(?:bengali|ben)\b", re.IGNORECASE)),
    ("Marathi", re.compile(r"\b(?:marathi|mar)\b", re.IGNORECASE)),
    ("Korean", re.compile(r"\b(?:korean|kor)\b", re.IGNORECASE)),
    ("Japanese", re.compile(r"\b(?:japanese|jap)\b", re.IGNORECASE)),
    ("Chinese", re.compile(r"\b(?:chinese|chi)\b", re.IGNORECASE)),
    ("Urdu", re.compile(r"\burdu\b", re.IGNORECASE)),
]

_LANG_PRIORITY_ORDER = {
    "Hindi": 0,
    "Dual Audio": 1,
    "Tamil": 2,
    "Telugu": 3,
    "Malayalam": 4,
    "Kannada": 5,
    "English": 6,
    "Punjabi": 7,
    "Bengali": 8,
    "Marathi": 9,
}

_SITE_WATERMARK_RE = re.compile(
    r"(?:^|[\s._\-\[\(]+)(?:"
    r"(?:www\.)?1?tamilmv(?:\.[a-z0-9]+)*|"
    r"1?vegamovie[sz]?(?:\.(?:tw|tv|to|cv|nl|lease|in|com|org|net)|[\s._-]*tv)?|"
    r"hdhub4u(?:\.[a-z0-9]+)*|"
    r"cinevood(?:\.[a-z0-9]+)*"
    r")(?=$|[\s._\-\]\)]+)",
    re.IGNORECASE,
)


def extract_languages_from_text(text: str | None) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    cleaned = re.sub(r"[._+|/\\-]+", " ", text)
    for canonical, pat in _CANONICAL_LANG_PATTERNS:
        if pat.search(cleaned) and canonical not in found:
            found.append(canonical)
    if not found and re.search(r"\bdual\s+audio\b", cleaned, re.IGNORECASE):
        found.append("Dual Audio")
    return found


def detect_source_quality(text: str | None) -> tuple[int, str]:
    t = (text or "").lower()
    if re.search(r"\b(?:bluray|blu-ray|bdrip|brrip|remux)\b", t):
        return (70, "BDRip" if "bdrip" in t else "BluRay")
    if re.search(r"\b(?:true\s*web-?dl|web-?dl)\b", t):
        return (60, "WEB-DL")
    if re.search(r"\bweb-?rip\b", t):
        return (50, "WEBRip")
    if re.search(r"\bhd-?rip\b", t):
        return (40, "HDRip")
    if re.search(r"\bdvd-?rip\b", t):
        return (30, "DVDRip")
    if re.search(r"\b(?:hq-?hdtc|hdtc|telecine|tc)\b", t):
        return (22, "HDTC")
    if re.search(r"\b(?:hdts|telesync|ts)\b", t):
        return (20, "HDTS")
    if re.search(r"\b(?:predvd|dvdscr|screener)\b", t):
        return (18, "PreDVD")
    if re.search(r"\b(?:hdcam|camrip|cam)\b", t):
        return (10, "CAMRip")
    return (35, "")


def detect_resolution_info(text: str | None) -> tuple[int, str]:
    t = (text or "").lower()
    if re.search(r"\b360p\b", t):
        return (1, "360p")
    if re.search(r"\b480p\b", t):
        return (2, "480p")
    if re.search(r"\b720p\b", t):
        return (3, "720p")
    if re.search(r"\b1080p\b", t):
        return (4, "1080p")
    if re.search(r"\b(?:1440p|2k)\b", t):
        return (5, "2K")
    if re.search(r"\b(?:2160p|4k|uhd)\b", t):
        return (6, "4K")
    return (3, "HD")


def max_quality_to_rank(max_quality: str | None) -> int:
    q = (max_quality or "1080p").strip().lower()
    if q in {"360p", "360"}:
        return 1
    if q in {"480p", "480"}:
        return 2
    if q in {"720p", "720"}:
        return 3
    if q in {"2k", "1440p", "1440"}:
        return 5
    if q in {"4k", "2160p", "2160", "uhd"}:
        return 6
    return 4


def estimate_size_mb(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(GB|GiB|MB|MiB)\b", text, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    return val * 1024.0 if m.group(2).lower().startswith("g") else val


def extract_btih_hash(magnet_uri: str | None) -> str | None:
    if not magnet_uri:
        return None
    m = re.search(r"xt=urn:btih:([a-zA-Z0-9]+)", magnet_uri, re.IGNORECASE)
    return m.group(1).lower() if m else None


def format_af_release_name(
    raw_name: str | None,
    fallback_langs: list[str] | None = None,
) -> str:
    text = (raw_name or "").strip()
    if not text:
        return "[ AF ] Movie.mkv"

    text = re.sub(r"\.torrent$", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^\[\s*af\s*\]\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^\s*(?:www\.)?1tamilmv\.[a-z0-9]+\s*[-–|:]\s*", "", text, flags=re.IGNORECASE)

    ext = ""
    m_ext = re.search(r"(\.(?:mkv|mp4|avi|mov|webm|m4v|ts|zip|rar|7z))$", text, re.IGNORECASE)
    if m_ext:
        ext = m_ext.group(1).lower()
        stem = text[: m_ext.start()]
    else:
        stem = text

    stem = _SITE_WATERMARK_RE.sub(" ", stem)
    stem = re.sub(r"\[\s*\]|\(\s*\)", " ", stem)
    stem = re.sub(r"\b([Hx])\.(26[45])\b", r"\1_DOT_\2", stem, flags=re.IGNORECASE)
    stem = re.sub(r"(?<!\d)(\d{1,2})\.(\d)(?!\d)", r"\1_DOT_\2", stem)
    stem = stem.replace(".", " ").replace("_", " ")
    stem = stem.replace("_DOT_", ".")
    stem = re.sub(r"\s*[-–]+\s*$", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" -–|_.")
    stem = re.sub(r"(?<!\()\b((?:19|20)\d{2})\b(?!\))", r"(\1)", stem)

    clean_fallback = [l for l in (fallback_langs or []) if l and l != "Dual Audio"]
    existing_langs = [l for l in extract_languages_from_text(stem) if l != "Dual Audio"]
    if not existing_langs and clean_fallback:
        lang_tag = " + ".join(clean_fallback[:3])
        stem = re.sub(r"\b(?:DUAL|MULTI)(?:\s+AUDIO)?\b", "", stem, flags=re.IGNORECASE)
        stem = re.sub(r"\s+", " ", stem).strip()
        if re.search(r"\(\d{4}\)", stem):
            stem = re.sub(r"(\(\d{4}\))", rf"\1 {lang_tag}", stem, count=1)
        elif re.search(r"\b(?:360p|480p|720p|1080p|2K|4K|WEB-?DL|WEBRip|HDRip|HDTC|HDTS|BluRay|BDRip|DVDRip|CAMRip)\b", stem, re.IGNORECASE):
            stem = re.sub(
                r"(\b(?:360p|480p|720p|1080p|2K|4K|WEB-?DL|WEBRip|HDRip|HDTC|HDTS|BluRay|BDRip|DVDRip|CAMRip)\b)",
                rf"{lang_tag} \1",
                stem,
                count=1,
                flags=re.IGNORECASE,
            )
        else:
            stem = f"{stem} {lang_tag}"

    stem = re.sub(r"\s+", " ", stem).strip(" -–|_.")
    return f"[ AF ] {stem}{ext}"


def plan_topic_slots(
    topic_title: str,
    qualities: list[dict],
    max_file_mb: int = 2000,
    max_quality: str = "1080p",
    target_languages: list[str] | None = None,
) -> list[dict]:
    """
    Organize a 1TamilMV topic's torrent/magnet entries into ordered `(lang_bucket, resolution)`
    slots in `360p -> 480p -> 720p -> 1080p (..2K)` sequence, ranking higher-tier sources first.
    """
    max_res_rank = max_quality_to_rank(max_quality)
    req_langs = []
    for raw_l in target_languages or []:
        req_langs.extend(extract_languages_from_text(raw_l) or [raw_l.strip().title()])

    candidates: list[dict] = []
    for item in qualities or []:
        uri = item.get("magnet") or item.get("torrent_url")
        if not uri:
            continue
        q_text = item.get("quality") or ""
        meta = f"{topic_title} {q_text}"
        est_mb = estimate_size_mb(q_text)
        if max_file_mb > 0 and est_mb is not None and est_mb > max_file_mb:
            continue

        res_rank, res_label = detect_resolution_info(q_text or topic_title)
        if res_rank > max_res_rank:
            continue

        src_tier, src_label = detect_source_quality(meta)
        langs = extract_languages_from_text(q_text) or extract_languages_from_text(topic_title)
        if req_langs:
            if not set(req_langs).intersection(langs):
                continue

        candidates.append(
            {
                "url": uri,
                "magnet": item.get("magnet"),
                "torrent_url": item.get("torrent_url"),
                "btih": extract_btih_hash(item.get("magnet")),
                "post_title": topic_title,
                "heading": q_text,
                "quality": res_label,
                "res_rank": res_rank,
                "source_tier": src_tier,
                "source_label": src_label,
                "langs": langs,
                "est_mb": est_mb,
                "audio_clean": 1 if re.search(r"\b(?:org|dd\+?5\.1|true)\b", meta, re.I) else 0,
            }
        )

    if not candidates:
        return []

    grouped: dict[tuple[str, int], list[dict]] = {}
    res_label_map: dict[int, str] = {}
    for c in candidates:
        bucket = " + ".join(c["langs"]) if c["langs"] else "Default"
        grouped.setdefault((bucket, c["res_rank"]), []).append(c)
        res_label_map[c["res_rank"]] = c["quality"]

    buckets = sorted(
        {b for b, _ in grouped.keys()},
        key=lambda b: (
            min(_LANG_PRIORITY_ORDER.get(part.strip(), 50) for part in b.split("+")),
            b,
        ),
    )

    slots: list[dict] = []
    for bucket in buckets:
        for rr in sorted(r for b, r in grouped.keys() if b == bucket):
            slot_cands = grouped[(bucket, rr)]
            slot_cands.sort(key=lambda x: (x["source_tier"], x["audio_clean"]), reverse=True)
            slots.append(
                {
                    "lang_bucket": bucket,
                    "resolution": res_label_map.get(rr, "HD"),
                    "res_rank": rr,
                    "candidates": slot_cands,
                }
            )

    return slots
