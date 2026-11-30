"""
Card name normalization, Unicode accent stripping, mojibake repair, and flexible matching utilities for Chimaera MTG.
"""

import html
import re
import unicodedata
from functools import lru_cache
from typing import Dict, FrozenSet, List, Optional, Set, Tuple


TCG_VARIANT_SUFFIXES: Tuple[str, ...] = (
    "(Borderless)",
    "(Showcase)",
    "(Extended Art)",
    "(Retro Frame)",
    "(Showcase Scrolls)",
    "(Borderless Poster)",
    "(Borderless Alternate Art)",
    "(Borderless Manga)",
    "(Surge Foil)",
    "(Foil Etched)",
    "(Rainbow Foil)",
    "(Ripple Foil)",
    "(Halo Foil)",
    "(Galaxy Foil)",
    "(Textured Foil)",
    "(Fracture Foil)",
    "(Raised Foil)",
    "(Mana Foil)",
    "(Serial Numbered)",
    "(JP Alternate Art)",
    "(Future Sight)",
    "(Borderless) (Surge Foil)",
    "(Showcase) (Surge Foil)",
    "(Extended Art) (Surge Foil)",
)

_TREATMENT_PAREN_MARKERS: Tuple[str, ...] = (
    "borderless",
    "showcase",
    "extended art",
    "retro",
    "full art",
    "alt art",
    "alternate art",
    "anime",
    "manga",
    "sketch",
    "poster",
    "promo",
    "prerelease",
    "buy-a-box",
    "foil",
    "etched",
    "serialized",
    "serial numbered",
    "japanese",
    "jp ",
    "future sight",
    "timeshifted",
    "scroll",
    "ring frame",
    "concept praetor",
    "phyrexian",
    "textless",
    "reversible",
    "double sided",
    "gold-stamped",
    "bundle",
)

_SHORT_CODE_OR_NUM_PAREN_RE = re.compile(r"^\s*#?[A-Za-z0-9/_-]{1,6}\s*$")


def fix_mojibake(text: Optional[str]) -> str:
    """
    Detects and repairs UTF-8 bytes mistakenly decoded as Latin-1 or CP1252.
    For example:
        'GlÃ³in the Mighty' -> 'Glóin the Mighty'
        'MjÃ¶lnir' -> 'Mjölnir'
        'DÃ¡in' -> 'Dáin'
    """
    if not text:
        return ""
    
    clean = str(text)
    # Check for common UTF-8 mojibake signatures (Ã, Â, â€, etc.)
    if any(marker in clean for marker in ("\u00c3", "\u00c2", "\u00e2\u20ac")):
        for enc in ("latin-1", "cp1252"):
            try:
                candidate = clean.encode(enc).decode("utf-8")
                # Ensure valid non-empty result
                if candidate and "\ufffd" not in candidate:
                    clean = candidate
                    break
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass

    return clean


@lru_cache(maxsize=32768)
def strip_accents(text: Optional[str]) -> str:
    """
    Removes diacritics / combining accents from a string using NFKD Unicode normalization.
    For example:
        'Glóin the Mighty' -> 'Gloin the Mighty'
        'Mjölnir, Hammer of Thor' -> 'Mjolnir, Hammer of Thor'
        'Dáin Ironfoot' -> 'Dain Ironfoot'
        'The Balrog, Flame of Udûn' -> 'The Balrog, Flame of Udun'
    """
    if not text:
        return ""
    clean = fix_mojibake(str(text))
    nfkd = unicodedata.normalize("NFKD", clean)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


@lru_cache(maxsize=32768)
def normalize_card_name(name: Optional[str], strip_diacritics: bool = False) -> str:
    """
    Cleans and standardizes a card name:
    - Repairs mojibake
    - Strips HTML tags and unescapes entities
    - Standardizes smart/curly quotes & apostrophes
    - Strips trailing foil or set annotations (e.g. *F*, *Etched*, (HOB) 99)
    - Normalizes double-faced card (DFC) slashes to standard ' // '
    - Optionally strips diacritics / accents
    """
    if not name:
        return ""

    clean = fix_mojibake(str(name))
    clean = re.sub(r"<[^>]+>", "", clean)
    clean = html.unescape(clean).strip("\"'").strip()

    # Standardize curly quotes and apostrophes
    clean = clean.replace("\u2019", "'").replace("\u2018", "'")
    clean = clean.replace("\u201C", '"').replace("\u201D", '"')
    clean = clean.replace("\u00B4", "'").replace("`", "'")

    # Strip trailing annotation asterisks (e.g. *F*, *Etched*)
    clean = re.sub(r"\s*\*.*?\*\s*$", "", clean)

    # Standardize Double-Faced Card (DFC) / Adventure slashes
    if "/" in clean:
        parts = [p.strip() for p in re.split(r"\s*/+\s*", clean) if p.strip()]
        if len(parts) >= 2:
            clean = " // ".join(parts)

    if strip_diacritics:
        clean = strip_accents(clean)

    return clean.strip().strip("\"'").strip()


@lru_cache(maxsize=32768)
def strip_variant_suffixes(name: Optional[str], strip_all_parens: bool = False) -> str:
    """
    Strips set brackets (e.g. '[The Hobbit]') and variant/treatment parentheticals
    (e.g. '(Borderless)', '(Showcase)', '(Extended Art)', '(0212)') from a card name.

    When strip_all_parens=False (default), parenthetical Universes Beyond/Within aliases
    like 'Hadoken (Lightning Bolt)' keep their alias parenthetical while known treatment,
    finish, frame, language, and collector-number parentheticals are removed.
    When strip_all_parens=True, all parenthetical segments are stripped.
    """
    if not name:
        return ""

    base = fix_mojibake(str(name))
    # Always strip bracketed set annotations such as '[The Hobbit: Eternal-Legal]'
    without_brackets = re.sub(r"\s*\[[^\]]*\]", "", base)

    if strip_all_parens:
        stripped = re.sub(r"\s*\([^)]*\)", "", without_brackets)
    else:
        def _replace_paren(match: re.Match) -> str:
            inner = (match.group(1) or "").strip()
            if not inner:
                return ""
            low = inner.lower()
            if _SHORT_CODE_OR_NUM_PAREN_RE.match(inner):
                return ""
            if any(marker in low for marker in _TREATMENT_PAREN_MARKERS):
                return ""
            return match.group(0)

        stripped = re.sub(r"\s*\(([^)]*)\)", _replace_paren, without_brackets)

    stripped = re.sub(r"\s+", " ", stripped).strip()
    norm = normalize_card_name(stripped)
    return norm if norm else normalize_card_name(base)


@lru_cache(maxsize=32768)
def card_identity_key(name: Optional[str]) -> str:
    """
    Produces a single canonical lowercase ASCII front-face key for grouping printings
    and matching across stores (folds accents, strips '[Set]' and '(Treatment)' tags):
        "Dáin's Company"               -> "dain's company"
        "Dain's Company (Borderless)"  -> "dain's company"
        "Glóin the Mighty // Easy..."  -> "gloin the mighty"
    """
    if not name:
        return ""
    stripped = strip_variant_suffixes(name, strip_all_parens=True)
    if not stripped:
        stripped = normalize_card_name(name)
    if not stripped:
        return ""
    front = stripped.split(" // ")[0].strip()
    return strip_accents(front).lower().strip()


def tcg_product_name_variants(
    name: Optional[str],
    include_treatments: bool = True,
    extra_aliases: Optional[Dict[str, str]] = None,
) -> List[str]:
    """
    Generates exact TCGplayer `filters.term.productName` strings for a card:
    - Unaccented ASCII front face (primary on TCGplayer, e.g. 'Dain Ironfoot')
    - Original accented front face if different (e.g. 'Dáin Ironfoot')
    - Optional cross-identity alias (e.g. Universes Within <-> Universes Beyond)
    - Standard TCGplayer treatment-suffixed product names ('... (Borderless)', '... (Showcase)', etc.)
    """
    if not name:
        return []

    stripped = strip_variant_suffixes(name, strip_all_parens=True)
    front = (stripped or normalize_card_name(name)).split(" // ")[0].strip()
    if not front:
        return []

    ascii_front = strip_accents(front).strip()
    seen: Set[str] = set()
    out: List[str] = []

    def _add(val: str) -> None:
        v = val.strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)

    # Put ASCII first because TCGplayer indexes cards without diacritics ('Dain Ironfoot')
    _add(ascii_front)
    if front != ascii_front:
        _add(front)

    ascii_bases: List[str] = [ascii_front] if ascii_front else [front]
    if extra_aliases:
        for lookup_k in (front.lower(), ascii_front.lower()):
            alias = extra_aliases.get(lookup_k)
            if alias:
                alias_clean = strip_accents(alias).strip()
                # Preserve proper title casing while keeping 'of'/'the' natural via title() fallback
                _add(alias.title())
                if alias_clean and alias_clean.title() not in ascii_bases:
                    ascii_bases.append(alias_clean.title())

    if include_treatments:
        for base in ascii_bases:
            for suffix in TCG_VARIANT_SUFFIXES:
                _add(f"{base} {suffix}")

    return out


@lru_cache(maxsize=32768)
def _get_card_match_keys_cached(card_name: Optional[str]) -> FrozenSet[str]:
    """Internal cached helper returning immutable canonical matching keys."""
    if not card_name:
        return frozenset()

    clean = normalize_card_name(card_name)
    if not clean:
        return frozenset()

    keys = set()

    for candidate in (clean, strip_variant_suffixes(clean)):
        if not candidate:
            continue
        # 1. Full name lowercase
        full_lower = candidate.lower()
        keys.add(full_lower)

        # 2. Full name ASCII unaccented
        full_ascii = strip_accents(full_lower)
        keys.add(full_ascii)

        # 3. Front face (before ' // ')
        if " // " in candidate:
            front_clean = candidate.split(" // ")[0].strip()
            front_lower = front_clean.lower()
            keys.add(front_lower)
            keys.add(strip_accents(front_lower))

    return frozenset(keys)


def get_card_match_keys(card_name: Optional[str]) -> Set[str]:
    """
    Generates all canonical matching keys for a card name:
    1. Lowercase original (with accents)
    2. Lowercase unaccented (ASCII-folded)
    3. Lowercase front face (if DFC / adventure)
    4. Lowercase unaccented front face
    
    Returns a mutable Set[str] copy backed by internal LRU cache.
    """
    return set(_get_card_match_keys_cached(card_name))


def card_names_match(name1: Optional[str], name2: Optional[str]) -> bool:
    """
    Determines if two card names refer to the same card, accounting for:
    - Diacritics/accents (e.g. 'Glóin the Mighty' vs 'Gloin the Mighty')
    - Double-faced/Adventure cards vs front face (e.g. 'Glóin the Mighty // Easy Pickings' vs 'Gloin the Mighty')
    - Mojibake (e.g. 'GlÃ³in the Mighty' vs 'Glóin the Mighty')
    - Case sensitivity and surrounding whitespace
    """
    if not name1 or not name2:
        return False

    keys1 = get_card_match_keys(name1)
    keys2 = get_card_match_keys(name2)
    return bool(keys1.intersection(keys2))
