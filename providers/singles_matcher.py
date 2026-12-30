"""
Strict MTG single-card matcher and US-only store filter for Shopify Global Catalog
(Shop app) high-value singles discovery.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse

from card_utils import strip_variant_suffixes


@dataclass(frozen=True)
class SingleMatchResult:
    matched: bool
    score: float
    reason: str
    condition: str = "NM"
    finish: str = "nonfoil"


_NON_US_TLD_SUFFIXES = (
    ".ca",
    ".au",
    ".com.au",
    ".co.uk",
    ".uk",
    ".eu",
    ".de",
    ".fr",
    ".jp",
    ".sg",
    ".com.sg",
    ".nz",
)

_NON_US_MYSHOPIFY_TOKENS = (
    "-ca.",
    "-canada.",
    "-au.",
    "-aus.",
    "-uk.",
    "-eu.",
    "-singapore.",
    "-sg.",
    "-nz.",
)

_NON_US_STORE_KEYWORDS = (
    "401games",
    "401 games",
    "facetofacegames",
    "face to face games",
    "wizardstower",
    "kanatacg",
    "fusiongamingonline",
    "houseofcards.ca",
    "enterthebattlefield",
    "gameology",
    "greyogregames",
    "grey ogre games",
    "urbanempirecollectables",
    "urban empire collectables",
)

_ETCHED_RE = re.compile(r"\betched\b", re.IGNORECASE)
_FOIL_RE = re.compile(
    r"\b(?:foil|surge\s+foil|galaxy\s+foil|halo\s+foil|textured\s+foil|"
    r"rainbow\s+foil|confetti\s+foil|raised\s+foil|mana\s+foil|fracture\s+foil|"
    r"step[-\s]and[-\s]compleat)\b",
    re.IGNORECASE,
)

_COND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("DMG", re.compile(r"\b(?:damaged|dmg|poor)\b", re.IGNORECASE)),
    ("HP", re.compile(r"\b(?:heavy\s+play|heavily\s+played|hp)\b", re.IGNORECASE)),
    ("MP", re.compile(r"\b(?:moderate\s+play|moderately\s+played|medium\s+play|mp)\b", re.IGNORECASE)),
    ("LP", re.compile(r"\b(?:light\s+play|lightly\s+played|slightly\s+played|lp|sp|excellent)\b", re.IGNORECASE)),
    ("NM", re.compile(r"\b(?:near\s+mint|nm|mint)\b", re.IGNORECASE)),
)

_REJECT_SINGLE_TERMS: tuple[tuple[str, str], ...] = (
    (r"\bproxies\b", "proxy"),
    (r"\bproxy\b", "proxy"),
    (r"\borica\b", "proxy"),
    (r"\breplica\b", "proxy"),
    (r"\bcounterfeit\b", "proxy"),
    (r"\bcustom\s+card\b", "proxy"),
    (r"\bart\s+card\b", "art_card"),
    (r"\bart\s+series\b", "art_card"),
    (r"\btoken\b", "token"),
    (r"\bplaymat\b", "accessory"),
    (r"\bsleeves?\b", "accessory"),
    (r"\bdeck\s+box\b", "accessory"),
    (r"\bbinder\b", "accessory"),
    (r"\bportfolio\b", "accessory"),
    (r"\bbooster\b", "sealed"),
    (r"\bbundle\b", "sealed"),
    (r"\bretail\s+tin\b", "sealed"),
    (r"\btin\b", "sealed"),
    (r"\bstarter\s+kit\b", "sealed"),
    (r"\bgift\s+box\b", "sealed"),
    (r"\bscene\s+box\b", "sealed"),
    (r"\bcollector\s+box\b", "sealed"),
    (r"\bcommander\s+deck\b", "sealed"),
    (r"\bprecon\b", "sealed"),
    (r"\bdisplay\b", "sealed"),
    (r"\bcase\b", "sealed"),
    (r"\bpack\b", "sealed"),
    (r"\blot\s+of\b", "lot"),
    (r"\bpsa\b", "graded"),
    (r"\bbgs\b", "graded"),
    (r"\bcgc\b", "graded"),
    (r"\bgraded\b", "graded"),
    (r"\bslab\b", "graded"),
    (r"\boversized\b", "non_playable"),
    (r"\bthick\b", "non_playable"),
    (r"\bdisplay\s+commander\b", "non_playable"),
    (r"\bgold\s+border\b", "non_playable"),
    (r"\bworld\s+championship\b", "non_playable"),
    (r"\b30th\s+anniversary\b", "non_playable"),
    (r"\bcollector'?s?\s+edition\b", "non_playable"),
    (r"\bjapanese\b", "foreign"),
    (r"\bjpn\b", "foreign"),
    (r"\bjp\b", "foreign"),
    (r"\bforeign\b", "foreign"),
    (r"\bitalian\b", "foreign"),
    (r"\bgerman\b", "foreign"),
    (r"\bfrench\b", "foreign"),
    (r"\bspanish\b", "foreign"),
    (r"\bkorean\b", "foreign"),
    (r"\bchinese\b", "foreign"),
    (r"\brussian\b", "foreign"),
    (r"\bportuguese\b", "foreign"),
)

_LEADING_PREFIX_RE = re.compile(
    r"^(?:(?:magic\s*:?\s*the\s+gathering|mtg|tcg|singles?|non[-\s]?foil|etched|foil|"
    r"near\s+mint|nm|light\s+play|lp|moderate\s+play|medium\s+play|mp|heavy\s+play|hp|"
    r"mint|universes\s+beyond)\b[\s\-|:/]*)+",
    re.IGNORECASE,
)

_METADATA_FOLLOW_TOKENS = frozenset({
    "nm", "lp", "mp", "hp", "sp", "dmg",
    "near", "mint", "light", "lightly", "moderate", "moderately",
    "medium", "heavy", "heavily", "played", "play", "damaged", "excellent",
    "foil", "etched", "nonfoil", "non", "surge", "galaxy", "halo", "textured",
    "rainbow", "confetti", "raised", "mana", "fracture", "step", "compleat",
    "borderless", "showcase", "extended", "art", "retro", "frame", "promo",
    "promotional", "full", "alt", "alternate", "mtg", "tcg", "magic", "the",
    "gathering", "bundle", "edition", "prerelease", "stamped", "english", "en",
    "single", "card", "regular", "normal", "standard", "classic", "modern",
    "commander", "variant", "special", "guest", "serial", "serialized",
    "phyrexian", "scroll", "scrolls", "poster", "anime", "sketch", "textless",
})

_BUNDLE_SUFFIX_RE = re.compile(r"\bbundle\b", re.IGNORECASE)
_PACK_SUFFIX_RE = re.compile(r"\bpromo\s+pack\b", re.IGNORECASE)


def _extract_host(url_or_domain: str) -> str:
    raw = (url_or_domain or "").strip().lower()
    if not raw:
        return ""
    if "://" in raw:
        host = urlparse(raw).hostname or ""
    else:
        host = raw.split("/")[0].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    s = ascii_only.lower().replace("’", "'").replace("`", "'")
    s = s.replace("'", "")
    # Preserve // as a token separator while normalizing other punctuation to spaces
    s = re.sub(r"//", " // ", s)
    s = re.sub(r"[^a-z0-9/\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _normalize_cn(cn: Optional[str]) -> str:
    raw = str(cn or "").strip().lower()
    if not raw:
        return ""
    m = re.match(r"^0*(\d+[a-z]*)$", raw)
    if m:
        return m.group(1)
    return raw.lstrip("0") or "0"


def is_non_us_shopify_store(
    *,
    shop_domain: str = "",
    shop_url: str = "",
    shop_name: str = "",
) -> bool:
    """Returns True if the Shopify store appears to be outside the United States."""
    hosts = [h for h in (_extract_host(shop_domain), _extract_host(shop_url)) if h]
    name_low = (shop_name or "").strip().lower()

    for host in hosts:
        for suffix in _NON_US_TLD_SUFFIXES:
            if host.endswith(suffix):
                return True
        if ".myshopify.com" in host:
            for token in _NON_US_MYSHOPIFY_TOKENS:
                if token in host:
                    return True
        for kw in _NON_US_STORE_KEYWORDS:
            if kw in host:
                return True

    for kw in _NON_US_STORE_KEYWORDS:
        if kw in name_low:
            return True
    return False


def extract_single_finish(title: str, handle: str = "") -> str:
    """Detects finish ('etched', 'foil', or 'nonfoil') from a Shopify listing title/handle."""
    combined = f"{title or ''} {handle or ''}".replace("-", " ")
    if _ETCHED_RE.search(combined):
        return "etched"
    if _FOIL_RE.search(combined):
        return "foil"
    return "nonfoil"


def extract_single_condition(title: str, handle: str = "") -> str:
    """Detects condition ('NM', 'LP', 'MP', 'HP', or 'DMG') from a Shopify title (handle fallback)."""
    for source in (title or "", (handle or "").replace("-", " ")):
        if not source.strip():
            continue
        for label, pattern in _COND_PATTERNS:
            if pattern.search(source):
                return label
    return "NM"


def build_single_search_query(
    card_name: str,
    *,
    set_code: Optional[str] = None,
    set_name: Optional[str] = None,
    is_any_version: bool = True,
) -> str:
    """Builds a Shopify Global Catalog search query for an MTG single card."""
    clean_name = strip_variant_suffixes(card_name or "", strip_all_parens=True) or (card_name or "").strip()
    if not clean_name:
        return ""
    parts = [clean_name]
    if not is_any_version:
        if set_name and set_name.strip():
            parts.append(set_name.strip())
        elif set_code and set_code.strip():
            parts.append(set_code.strip().upper())
    parts.append("Magic the Gathering")
    return " ".join(parts)


def _segment_matches_card_name(
    raw_segment: str,
    norm_targets: list[str],
    *,
    set_code_low: str = "",
) -> bool:
    seg = (raw_segment or "").strip()
    if not seg:
        return False

    # Strip leading noise prefixes repeatedly (handles e.g. "FOIL NM MTG ...")
    seg = _LEADING_PREFIX_RE.sub("", seg).strip()
    if not seg:
        return False

    # Preserve delimiter boundary after stripping prefixes
    # Try matching against each target name (full name, front face)
    seg_norm_full = _normalize_text(seg)
    for target in norm_targets:
        if not target:
            continue
        if seg_norm_full == target:
            return True

        # Check raw segment with optional trailing metadata starting at a delimiter
        # e.g., "Rhystic Study [Prophecy]", "The One Ring (Borderless)", "Sheoldred, the Apocalypse 107/281 DMU NM"
        if seg_norm_full.startswith(target + " "):
            remainder = seg_norm_full[len(target) + 1:].strip()
            if not remainder:
                return True
            first_token = remainder.split(" ", 1)[0]
            # Allowed immediately after the card name:
            # - collector number (digits, digits/digits, alphanumeric promo like 107p or 436)
            # - set code
            # - known condition/finish/variant/metadata keyword
            if re.match(r"^(?:\d+[a-z]?)(?:/\d+)?$", first_token):
                return True
            if set_code_low and first_token == set_code_low:
                return True
            if first_token in _METADATA_FOLLOW_TOKENS:
                return True

            # Also check if raw delimiter occurred immediately after card name
            # (e.g. "Rhystic Study [Commander's Arsenal]" where first token is "commanders")
            # Re-match target word tokens inside raw segment allowing punctuation between them
            target_tokens = [re.escape(tok) for tok in target.split(" ") if tok]
            if target_tokens:
                pat = r"^" + r"[^a-z0-9]+".join(target_tokens) + r"(?P<after>.*)$"
                # Normalize accents on raw segment without dropping delimiters like '[' or '('
                raw_ascii = "".join(
                    ch for ch in unicodedata.normalize("NFKD", seg)
                    if not unicodedata.combining(ch)
                ).lower().replace("'", "").replace("’", "")
                m = re.match(pat, raw_ascii)
                if m:
                    after = m.group("after")
                    if not after or re.match(r"^\s*[\[\(\|\-—/,#:]", after):
                        return True
    return False


def _extract_collector_numbers(text: str) -> set[str]:
    """Extracts explicit collector numbers from a Shopify title/handle."""
    nums: set[str] = set()
    if not text:
        return nums
    # Pattern 1: "107/281"
    for m in re.finditer(r"\b0*(\d+[a-z]*)\s*/\s*\d+\b", text, re.IGNORECASE):
        nums.add(_normalize_cn(m.group(1)))
    # Pattern 2: "#436"
    for m in re.finditer(r"#\s*0*(\d+[a-z]*)\b", text, re.IGNORECASE):
        nums.add(_normalize_cn(m.group(1)))
    # Pattern 3: "(DMU-436)" or "(UMP-451)" or "dmu-436"
    for m in re.finditer(r"\b[a-z0-9]{3,5}[-_\s]0*(\d{2,4}[a-z]?)\b", text, re.IGNORECASE):
        val = m.group(1)
        # Skip common years like 2024/2025/2026 unless preceded by set code
        if val not in ("2020", "2021", "2022", "2023", "2024", "2025", "2026"):
            nums.add(_normalize_cn(val))
    return nums


def match_single_offer(
    title: str,
    handle: str,
    target_name: str,
    *,
    set_code: Optional[str] = None,
    set_name: Optional[str] = None,
    collector_number: Optional[str] = None,
    finish: str = "nonfoil",
    is_any_version: bool = True,
    allow_hp: bool = False,
) -> SingleMatchResult:
    """Strictly validates a Shopify Global Catalog single-card listing against a target MTG card."""
    raw_title = (title or "").strip()
    raw_handle = (handle or "").strip()
    if not raw_title or not (target_name or "").strip():
        return SingleMatchResult(False, 0.0, "empty_input")

    combined = f"{raw_title} {raw_handle.replace('-', ' ')}"
    combined_low = combined.lower()
    target_low = (target_name or "").lower()

    # 1. Hard-reject proxies, sealed, accessories, graded slabs, non-playable, and foreign listings
    for pattern, reason in _REJECT_SINGLE_TERMS:
        if reason == "sealed" and pattern == r"\bbundle\b":
            # Allow "LTR Bundle" foil promo single cards (e.g. "(LTR Bundle)" / "Bundle Foil")
            # unless it's actually a sealed bundle box/kit
            if _BUNDLE_SUFFIX_RE.search(combined_low) and not re.search(
                r"\b(?:bundle\s+(?:box|pack|case|sealed)|fat\s+pack|gift\s+bundle|compleat\s+bundle)\b",
                combined_low,
            ):
                if re.search(r"\b(?:foil|borderless|promo|promotional|extended|showcase|singles?)\b", combined_low):
                    continue
        if reason == "sealed" and pattern == r"\bpack\b":
            # Allow "(Promo Pack)" single card printings
            if _PACK_SUFFIX_RE.search(combined_low) and not re.search(r"\bbooster\s+pack\b", combined_low):
                continue
        if re.search(pattern, combined_low, re.IGNORECASE) and not re.search(pattern, target_low, re.IGNORECASE):
            return SingleMatchResult(False, 0.0, reason)

    # 2. Strict card-name boundary check
    clean_target = strip_variant_suffixes(target_name, strip_all_parens=True) or target_name
    norm_target = _normalize_text(clean_target)
    norm_targets = [norm_target]
    if " // " in norm_target:
        front = norm_target.split(" // ", 1)[0].strip()
        if front:
            norm_targets.append(front)

    set_code_low = (set_code or "").strip().lower()
    segments = [raw_title]
    segments.extend(re.split(r"\s+(?:\||-)\s+", raw_title))

    name_matched = any(
        _segment_matches_card_name(seg, norm_targets, set_code_low=set_code_low)
        for seg in segments
    )
    if not name_matched:
        return SingleMatchResult(False, 0.0, "different_card_name")

    # 3. Condition check
    cond = extract_single_condition(raw_title, raw_handle)
    if cond == "DMG":
        return SingleMatchResult(False, 0.0, "condition_dmg", condition=cond)
    if cond == "HP" and not allow_hp:
        return SingleMatchResult(False, 0.0, "condition_hp", condition=cond)

    # 4. Finish check
    detected_finish = extract_single_finish(raw_title, raw_handle)
    req_finish = (finish or "nonfoil").strip().lower()
    if req_finish == "nonfoil" and detected_finish != "nonfoil":
        return SingleMatchResult(False, 0.0, "finish_mismatch", condition=cond, finish=detected_finish)
    if req_finish == "foil" and detected_finish != "foil":
        return SingleMatchResult(False, 0.0, "finish_mismatch", condition=cond, finish=detected_finish)
    if req_finish == "etched" and detected_finish != "etched":
        return SingleMatchResult(False, 0.0, "finish_mismatch", condition=cond, finish=detected_finish)

    score = 1.0
    if cond == "NM":
        score += 0.25
    elif cond == "LP":
        score += 0.15

    # 5. Specific printing check (when not tracking Any Version)
    if not is_any_version:
        set_name_norm = _normalize_text(set_name or "")
        combined_norm = _normalize_text(combined)
        set_ok = False
        if set_code_low or set_name_norm:
            if set_code_low and re.search(rf"\b{re.escape(set_code_low)}\b", combined_low):
                set_ok = True
                score += 0.3
            if set_name_norm and set_name_norm in combined_norm:
                set_ok = True
                score += 0.3
            if not set_ok:
                return SingleMatchResult(False, 0.0, "wrong_set", condition=cond, finish=detected_finish)

        cn_target = _normalize_cn(collector_number)
        if cn_target:
            found_cns = _extract_collector_numbers(combined)
            if cn_target in found_cns:
                score += 0.4
            elif found_cns:
                return SingleMatchResult(False, 0.0, "wrong_collector_number", condition=cond, finish=detected_finish)

    return SingleMatchResult(
        matched=True,
        score=round(score, 3),
        reason="matched",
        condition=cond,
        finish=detected_finish,
    )
