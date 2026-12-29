"""
Twist of Fate Games MTG Singles Provider.

Queries Twist of Fate Games' Shopify predictive search endpoint:
    GET https://www.twistoffategames.com/search/suggest.json

Each printing, finish, and condition on Twist of Fate Games is a standalone
Shopify product whose `body` HTML contains `Printing and card details` in either:
  1. `<ul><li><strong>Key:</strong> Value</li>...</ul>`
  2. `<dl><dt>Key</dt><dd>Value</dd>...</dl>`
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
import unicodedata
import urllib.parse
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

TOF_BASE_URL = "https://www.twistoffategames.com"
TOF_COLLECTION_URL = f"{TOF_BASE_URL}/collections/magic-singles"
TOF_SUGGEST_URL = f"{TOF_BASE_URL}/search/suggest.json"
DEFAULT_CACHE_TTL_SECONDS = 600  # 10 minutes
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

_JUNK_TERMS = (
    "art card",
    "art series",
    "artist card",
    "token",
    "emblem",
    "helper card",
    "checklist",
    "playmat",
    "sleeve",
    "sleeves",
    "deck box",
    "binder",
    "booster pack",
    "booster box",
    "collector booster",
    "play booster",
    "bundle",
    "display",
    "case",
    "secret lair",
    "portfolio",
)

_COND_MAP = {
    "near mint": ("NM", 0),
    "nm": ("NM", 0),
    "lightly played": ("LP", 1),
    "lp": ("LP", 1),
    "played": ("LP", 1),
    "moderately played": ("MP", 2),
    "mp": ("MP", 2),
    "heavily played": ("HP", 3),
    "hp": ("HP", 3),
    "damaged": ("Damaged", 4),
    "dmg": ("Damaged", 4),
}


def _safe_float(val: Any) -> float:
    try:
        num = float(val)
        return round(max(0.0, num), 2)
    except (TypeError, ValueError):
        return 0.0


def _strip_html_tags(raw: str) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", raw)
    cleaned = html.unescape(cleaned)
    return " ".join(cleaned.split()).strip()


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", text).encode("ASCII", "ignore").decode("utf-8")
    cleaned = re.sub(r"[^\w\s]", " ", norm.lower())
    return " ".join(cleaned.split())


def _extract_base_name(title: str) -> str:
    """Strips bracketed set tags and parenthetical variant/treatment tags."""
    t = re.sub(r"\[.*?\]", "", title or "")
    t = re.sub(r"\(.*?\)", "", t)
    return t.strip()


def _normalize_collector_number(cn: str) -> str:
    """Normalizes collector numbers by stripping leading '#' and zeros and lowercasing."""
    clean = str(cn or "").strip().lstrip("#").strip().lower()
    if not clean:
        return ""
    stripped = clean.lstrip("0")
    return stripped or "0"


def _normalize_condition(label: str) -> tuple[str, int]:
    low = (label or "").strip().lower()
    for key, mapped in _COND_MAP.items():
        if key in low:
            return mapped
    return ("NM", 0)


def _parse_card_details_from_body(body_html: str) -> dict[str, str]:
    """
    Extracts normalized lowercase-keyed metadata (set, collector number, finish,
    condition, language, etc.) from Twist of Fate Games' `body` HTML.
    Supports both <ul><li><strong>Key:</strong> Value</li></ul> and <dl><dt>Key</dt><dd>Value</dd></dl>.
    """
    details: dict[str, str] = {}
    if not body_html:
        return details

    # Format 1: <li><strong>Key:</strong> Value</li>
    for li_match in re.finditer(r"<li\b[^>]*>(.*?)</li>", body_html, re.IGNORECASE | re.DOTALL):
        li_inner = li_match.group(1)
        strong_m = re.search(r"<strong\b[^>]*>(.*?)</strong>(.*)", li_inner, re.IGNORECASE | re.DOTALL)
        if not strong_m:
            continue
        key = _strip_html_tags(strong_m.group(1)).rstrip(":").strip().lower()
        val = _strip_html_tags(strong_m.group(2))
        if key and val:
            details[key] = val

    # Format 2: <dt>Key</dt><dd>Value</dd>
    for dt_match in re.finditer(
        r"<dt\b[^>]*>(.*?)</dt>\s*<dd\b[^>]*>(.*?)</dd>",
        body_html,
        re.IGNORECASE | re.DOTALL,
    ):
        key = _strip_html_tags(dt_match.group(1)).rstrip(":").strip().lower()
        val = _strip_html_tags(dt_match.group(2))
        if key and val and key not in details:
            details[key] = val

    return details


def _classify_finish(finish_str: str, title: str = "") -> str:
    """Classifies a product finish into 'nonfoil', 'foil', or 'etched'."""
    fin_low = (finish_str or "").strip().lower()
    title_low = (title or "").strip().lower()

    if "etched" in fin_low or "foil etched" in title_low or "etched foil" in title_low:
        return "etched"
    if "nonfoil" in fin_low or "non-foil" in fin_low or "normal" in fin_low:
        return "nonfoil"
    if "foil" in fin_low:
        return "foil"
    if any(tok in title_low for tok in ("(surge foil)", "(rainbow foil)", "(galaxy foil)", "(halo foil)", "(foil)")):
        return "foil"
    return "nonfoil"


def _sets_equivalent(doc_set: str, target_set_name: str, target_set_code: str = "") -> bool:
    """
    Matches Twist of Fate Games set names against Scryfall set names/codes,
    handling ordering/prefix differences such as 'Commander: Bloomburrow' vs
    'Bloomburrow Commander', 'Universes Beyond: ...', and 'Eternal-Legal' vs 'Eternal'.
    """
    n_doc = _normalize_text(doc_set)
    n_target = _normalize_text(target_set_name)
    code_low = (target_set_code or "").strip().lower()

    if n_doc and n_target:
        if n_target in n_doc or n_doc in n_target:
            return True

        base_doc = re.sub(r"\b(commander|eternal legal|eternal|universes beyond)\b", "", n_doc).strip()
        base_doc = " ".join(base_doc.split())
        base_target = re.sub(r"\b(commander|eternal legal|eternal|universes beyond)\b", "", n_target).strip()
        base_target = " ".join(base_target.split())
        if base_doc and base_target and (
            base_doc == base_target or base_doc in base_target or base_target in base_doc
        ):
            doc_is_cmd = any(k in n_doc for k in ("commander", "eternal"))
            target_is_cmd = any(k in n_target for k in ("commander", "eternal"))
            is_ub_only_diff = (
                ("universes beyond" in n_doc) != ("universes beyond" in n_target)
                and base_doc == base_target
            )
            if doc_is_cmd == target_is_cmd or is_ub_only_diff:
                return True

    if code_low and n_doc:
        allowed_codes = {code_low}
        if len(code_low) >= 4 and code_low.startswith("p"):
            allowed_codes.add(code_low[1:])
        if n_doc in allowed_codes:
            return True

    return False


def _is_mtg_single_product(prod: dict[str, Any]) -> bool:
    """Returns True if the suggest.json product is an MTG single (not sealed/merch)."""
    ptype = (prod.get("type") or "").strip().lower()
    if ptype:
        return ptype == "magic: the gathering"
    body = (prod.get("body") or "").lower()
    return "printing and card details" in body


def _build_product_url(prod: dict[str, Any], fallback_url: str) -> str:
    handle = (prod.get("handle") or "").strip().strip("/")
    if handle:
        return f"{TOF_BASE_URL}/products/{handle}"
    raw_url = (prod.get("url") or "").strip()
    if raw_url:
        clean_path = raw_url.split("?", 1)[0]
        if clean_path.startswith("http"):
            return clean_path
        if not clean_path.startswith("/"):
            clean_path = "/" + clean_path
        return f"{TOF_BASE_URL}{clean_path}"
    return fallback_url


class TwistOfFateGamesProvider:
    """Live stock and price scanner targeting Twist of Fate Games (Shopify storefront)."""

    _shared_lock = threading.Lock()
    _shared_suggest_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
    _rate_lock = threading.Lock()
    _last_req_ts: float = 0.0
    _MIN_INTERVAL: float = 0.12

    def __init__(
        self,
        session: Optional[Any] = None,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        use_shared_cache: bool = True,
    ):
        self._custom_session = session
        self._thread_local = threading.local()
        self.cache_ttl_seconds = float(cache_ttl_seconds)
        self._use_shared_cache = bool(use_shared_cache)
        self._local_lock = threading.Lock()
        self._local_suggest_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @classmethod
    def clear_shared_cache(cls) -> None:
        with cls._shared_lock:
            cls._shared_suggest_cache.clear()

    def _create_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "en-US,en;q=0.9",
        })
        return sess

    @property
    def session(self):
        if self._custom_session is not None:
            return self._custom_session
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = self._create_session()
            self._thread_local.session = sess
        return sess

    @session.setter
    def session(self, value):
        self._custom_session = value

    def _pace_request(self) -> None:
        if self._custom_session is not None:
            return
        with TwistOfFateGamesProvider._rate_lock:
            now = time.monotonic()
            gap = now - TwistOfFateGamesProvider._last_req_ts
            if gap < self._MIN_INTERVAL:
                time.sleep(self._MIN_INTERVAL - gap)
            TwistOfFateGamesProvider._last_req_ts = time.monotonic()

    @staticmethod
    def _build_search_url(query: str) -> str:
        clean_q = (query or "").strip()
        if not clean_q:
            return TOF_COLLECTION_URL
        return f"{TOF_BASE_URL}/search?q={urllib.parse.quote_plus(clean_q)}&type=product"

    def _empty_result(
        self,
        card_name: str,
        *,
        condition: str = "NM",
        search_url: Optional[str] = None,
    ) -> dict[str, Any]:
        url = search_url or self._build_search_url(card_name)
        return {
            "vendor_name": "Twist of Fate Games",
            "price": 0.0,
            "condition": condition,
            "in_stock": False,
            "qty_retail": 0,
            "product_url": url,
            "search_url": url,
        }

    def _fetch_suggest(
        self,
        query: str,
        *,
        fields: str = "title",
        unavailable: str = "hide",
        limit: int = 10,
        timeout: float = 8.0,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        clean_q = (query or "").strip()
        if not clean_q:
            return []

        cache_key = f"{fields}|{unavailable}|{limit}|{clean_q.lower()}"
        lock = self._shared_lock if self._use_shared_cache else self._local_lock
        cache = self._shared_suggest_cache if self._use_shared_cache else self._local_suggest_cache
        now = time.monotonic()

        if not force_refresh:
            with lock:
                hit = cache.get(cache_key)
                if hit and (now - hit[0]) < self.cache_ttl_seconds:
                    return list(hit[1])

        url = (
            f"{TOF_SUGGEST_URL}"
            f"?q={urllib.parse.quote_plus(clean_q)}"
            f"&resources[type]=product"
            f"&resources[limit]={max(1, min(10, int(limit)))}"
            f"&resources[options][fields]={urllib.parse.quote(fields)}"
            f"&resources[options][unavailable_products]={urllib.parse.quote(unavailable)}"
        )

        items: list[dict[str, Any]] = []
        for attempt in range(2):
            try:
                self._pace_request()
                resp = self.session.get(url, timeout=max(1.0, float(timeout)))
                if resp.status_code == 200:
                    data = resp.json() or {}
                    raw_items = ((data.get("resources") or {}).get("results") or {}).get("products") or []
                    if isinstance(raw_items, list):
                        items = [it for it in raw_items if isinstance(it, dict)]
                    break
                if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(0.6)
                    continue
                logger.debug("Twist of Fate Games suggest HTTP %s for '%s'", resp.status_code, clean_q)
                break
            except Exception as exc:
                logger.debug(
                    "Twist of Fate Games suggest error for '%s' (attempt %d): %s",
                    clean_q,
                    attempt + 1,
                    exc,
                )
                if attempt == 0:
                    time.sleep(0.3)

        with lock:
            if len(cache) >= 1500:
                for old_k in list(cache.keys())[:300]:
                    cache.pop(old_k, None)
            cache[cache_key] = (time.monotonic(), items)

        return list(items)

    @staticmethod
    def _is_card_name_match(product_title: str, target_card_name: str) -> bool:
        norm_target = _normalize_text(target_card_name)
        if not norm_target or not product_title:
            return False

        norm_raw = _normalize_text(product_title)
        for jt in _JUNK_TERMS:
            jt_norm = _normalize_text(jt)
            if re.search(r"\b" + re.escape(jt_norm) + r"\b", norm_raw):
                if not re.search(r"\b" + re.escape(jt_norm) + r"\b", norm_target):
                    return False

        base = _extract_base_name(product_title)
        if not base:
            return False
        norm_base = _normalize_text(base)

        if norm_base == norm_target:
            return True

        # Universes Beyond / Alt-name forms: 'Zidane Tribal - Ragavan, Nimble Pilferer'
        if any(sep in base for sep in (" - ", " — ", " – ")):
            parts = [_normalize_text(p) for p in re.split(r"\s+[-—–]\s+", base) if p.strip()]
            if norm_target in parts:
                return True

        # Double-faced / Split / Adventure cards
        doc_faces = [_normalize_text(f) for f in re.split(r"/+", base) if f.strip()]
        if norm_target in doc_faces:
            return True

        if "//" in target_card_name or "/" in target_card_name:
            target_faces = [_normalize_text(f) for f in re.split(r"/+", target_card_name) if f.strip()]
            if target_faces == doc_faces:
                return True
            if target_faces and doc_faces and doc_faces[0] == target_faces[0]:
                return True

        return False

    def search_card(
        self,
        card_name: str,
        *,
        set_name: Optional[str] = None,
        set_code: Optional[str] = None,
        collector_number: Optional[str] = None,
        finish: str = "nonfoil",
        is_any_version: bool = False,
        fast_mode: bool = False,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """
        Searches Twist of Fate Games inventory for a single MTG card.
        Returns a normalized VendorPrice-compatible dict (with in_stock=False when OOS).
        """
        if not card_name or not card_name.strip():
            return self._empty_result(card_name or "")

        base_input = _extract_base_name(card_name) or card_name
        clean_name = unicodedata.normalize("NFKD", base_input).encode("ASCII", "ignore").decode("utf-8").strip()
        primary_name = clean_name.split(" // ")[0].strip()
        raw_primary_accented = base_input.split(" // ")[0].strip()
        search_url = self._build_search_url(primary_name or clean_name)

        eff_timeout = min(timeout, 5.0) if fast_mode else timeout
        target_set_name = (set_name or "").strip()
        target_set_code = (set_code or "").strip().lower()
        if target_set_code == "any":
            target_set_code = ""
        target_cn = _normalize_collector_number(collector_number or "")
        finish_clean = (finish or "nonfoil").strip().lower()
        wants_japanese = any(
            k in (card_name or "").lower() or k in target_set_name.lower()
            for k in ("japanese", "jpn")
        )
        specific_mode = (not is_any_version) and bool(target_set_name or target_set_code or target_cn)

        collected: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        def _add_items(items: list[dict[str, Any]]) -> None:
            for item in items:
                key = str(item.get("handle") or item.get("id") or "")
                if key and key not in seen_keys:
                    seen_keys.add(key)
                    collected.append(item)

        # Query 1: Title search for in-stock products
        q1_items = self._fetch_suggest(
            primary_name or clean_name,
            fields="title",
            unavailable="hide",
            limit=10,
            timeout=eff_timeout,
        )
        _add_items(q1_items)

        def _name_matches(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                p for p in items
                if _is_mtg_single_product(p)
                and (
                    self._is_card_name_match(p.get("title", ""), base_input)
                    or self._is_card_name_match(p.get("title", ""), primary_name)
                    or self._is_card_name_match(p.get("title", ""), card_name)
                )
            ]

        matched_so_far = _name_matches(collected)
        if not matched_so_far and raw_primary_accented and raw_primary_accented != primary_name:
            _add_items(
                self._fetch_suggest(
                    raw_primary_accented,
                    fields="title",
                    unavailable="hide",
                    limit=10,
                    timeout=eff_timeout,
                )
            )
            matched_so_far = _name_matches(collected)

        # Specific printing fallback: query title+body with set name / collector number
        if specific_mode:
            has_set_hit = False
            has_set_cn_hit = False
            for p in matched_so_far:
                det = _parse_card_details_from_body(p.get("body", ""))
                set_ok = (not target_set_name and not target_set_code) or _sets_equivalent(
                    det.get("set", ""), target_set_name, target_set_code
                )
                if set_ok:
                    has_set_hit = True
                    p_cn = _normalize_collector_number(det.get("collector number", ""))
                    if not target_cn or p_cn == target_cn:
                        has_set_cn_hit = True
                        break

            if (not has_set_hit or len(q1_items) >= 10) and target_set_name:
                _add_items(
                    self._fetch_suggest(
                        f"{primary_name} {target_set_name}",
                        fields="title,body",
                        unavailable="hide",
                        limit=10,
                        timeout=eff_timeout,
                    )
                )
                matched_so_far = _name_matches(collected)
                for p in matched_so_far:
                    det = _parse_card_details_from_body(p.get("body", ""))
                    set_ok = (not target_set_name and not target_set_code) or _sets_equivalent(
                        det.get("set", ""), target_set_name, target_set_code
                    )
                    p_cn = _normalize_collector_number(det.get("collector number", ""))
                    if set_ok and (not target_cn or p_cn == target_cn):
                        has_set_cn_hit = True
                        break

            if not has_set_cn_hit and target_cn:
                _add_items(
                    self._fetch_suggest(
                        f"{primary_name} {target_cn}",
                        fields="title,body",
                        unavailable="hide",
                        limit=10,
                        timeout=eff_timeout,
                    )
                )
                matched_so_far = _name_matches(collected)

        # Supplementary finish / treatment query when cap was hit or finish not yet found
        explicit_treatment = next(
            (
                kw for kw in ("Borderless", "Showcase", "Extended Art", "Retro", "Surge Foil", "Foil Etched")
                if kw.lower() in card_name.lower()
            ),
            None,
        )
        need_finish_supp = False
        if finish_clean in ("foil", "etched"):
            has_fin = any(
                _classify_finish(
                    _parse_card_details_from_body(p.get("body", "")).get("finish", ""),
                    p.get("title", ""),
                ) == finish_clean
                for p in matched_so_far
            )
            if not has_fin or len(q1_items) >= 10:
                need_finish_supp = True

        if explicit_treatment or need_finish_supp:
            extra_term = explicit_treatment or ("Etched" if finish_clean == "etched" else "Foil")
            _add_items(
                self._fetch_suggest(
                    f"{primary_name} {extra_term}",
                    fields="title,body",
                    unavailable="hide",
                    limit=10,
                    timeout=eff_timeout,
                )
            )

        if not collected:
            return self._empty_result(card_name, search_url=search_url)

        candidates: list[tuple[float, int, str, str, dict[str, Any]]] = []
        for prod in collected:
            if not _is_mtg_single_product(prod):
                continue
            if not bool(prod.get("available", False)):
                continue
            price = _safe_float(prod.get("price") or prod.get("price_min"))
            if price <= 0:
                continue

            title = str(prod.get("title") or "")
            if not (
                self._is_card_name_match(title, base_input)
                or self._is_card_name_match(title, primary_name)
                or self._is_card_name_match(title, card_name)
            ):
                continue

            details = _parse_card_details_from_body(prod.get("body") or "")
            lang = (details.get("language") or "English").strip().lower()
            is_jp_title = any(k in title.lower() for k in ("(jp", "japanese", "[jpn]"))
            if not wants_japanese:
                if (lang and lang != "english") or is_jp_title:
                    continue

            if is_any_version and any(
                k in title.lower() for k in ("serialized", "oversized", "world championship", "gold-bordered")
            ):
                continue

            doc_set = details.get("set", "")
            doc_cn = _normalize_collector_number(details.get("collector number", ""))
            if specific_mode:
                if (target_set_name or target_set_code) and not _sets_equivalent(doc_set, target_set_name, target_set_code):
                    continue
                if target_cn:
                    if doc_cn != target_cn:
                        # Allow promo suffix match (e.g. '83p' vs '83') only if base digits match and promo indicated
                        base_target_cn = target_cn.rstrip("ps")
                        base_doc_cn = doc_cn.rstrip("ps")
                        is_promo_target = target_cn.endswith(("p", "s"))
                        is_promo_doc = "promo" in doc_set.lower() or "prerelease" in doc_set.lower() or "promo" in title.lower()
                        if not (is_promo_target and is_promo_doc and base_target_cn and base_target_cn == base_doc_cn):
                            continue

            prod_finish = _classify_finish(details.get("finish", ""), title)
            if finish_clean == "nonfoil" and prod_finish != "nonfoil":
                continue
            elif finish_clean == "foil" and prod_finish != "foil":
                continue
            elif finish_clean == "etched" and prod_finish != "etched":
                continue

            cond_label, cond_rank = _normalize_condition(details.get("condition", "Near Mint"))
            if finish_clean in ("any", ""):
                if prod_finish == "foil":
                    cond_label = f"{cond_label} Foil"
                elif prod_finish == "etched":
                    cond_label = f"{cond_label} Etched"

            candidates.append((price, cond_rank, cond_label, doc_set, prod))

        if not candidates:
            return self._empty_result(card_name, search_url=search_url)

        candidates.sort(key=lambda c: (c[0], c[1]))
        best_price, _, best_cond, best_set, best_prod = candidates[0]
        return {
            "vendor_name": "Twist of Fate Games",
            "price": best_price,
            "condition": best_cond,
            "in_stock": True,
            "qty_retail": 1,
            "product_url": _build_product_url(best_prod, search_url),
            "search_url": search_url,
            "edition": best_set,
        }
