"""
Get Some Game MTG Provider (Singles & Sealed).

Queries Get Some Game's TCGplayer Pro Storefront JSON API:
    POST https://getsomegame.tcgplayerpro.com/api/catalog/search
    GET  https://getsomegame.tcgplayerpro.com/api/inventory/skus?productIds=...
    GET  https://getsomegame.tcgplayerpro.com/api/catalog/products/{productId}

Product IDs on TCGplayer Pro storefronts are canonical TCGplayer Product IDs,
enabling exact-printing lookups for specific Scryfall printings (via
`tcgplayer_id` / `tcgplayer_etched_id`) and sealed watchlist products (via
`tcgplayer_product_id`), as well as fast catalog search for Any-Version singles.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
import urllib.parse
from typing import Any, Optional

import requests

from .sealed_matcher import match_sealed

logger = logging.getLogger(__name__)

GSG_BASE_URL = "https://getsomegame.tcgplayerpro.com"
GSG_SEARCH_URL = f"{GSG_BASE_URL}/api/catalog/search"
GSG_SKUS_URL = f"{GSG_BASE_URL}/api/inventory/skus"
GSG_PRODUCT_URL = f"{GSG_BASE_URL}/api/catalog/products"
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
    "bundle",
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
    "unopened": ("Unopened", 0),
}


def _safe_float(val: Any) -> float:
    try:
        num = float(val)
        return round(max(0.0, num), 2)
    except (TypeError, ValueError):
        return 0.0


def _safe_int(val: Any) -> int:
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", text).encode("ASCII", "ignore").decode("utf-8")
    cleaned = re.sub(r"[^\w\s]", " ", norm.lower())
    return " ".join(cleaned.split())


def _extract_base_name(title: str) -> str:
    """Strips bracketed set tags and parenthetical variant/number tags (e.g. 'Sol Ring (249)' -> 'Sol Ring')."""
    t = re.sub(r"\[.*?\]", "", title or "")
    t = re.sub(r"\(.*?\)", "", t)
    return t.strip()


def _extract_paren_number(title: str) -> str:
    """Extracts a numeric collector number from parentheticals like 'Sol Ring (249)' or 'Command Tower (0485)'."""
    for m in re.findall(r"\(([^)]+)\)", title or ""):
        clean = m.strip().lstrip("#").strip()
        if re.fullmatch(r"\d+[a-z]?", clean, re.IGNORECASE):
            return clean.lower().lstrip("0") or clean.lower()
    return ""


def _normalize_condition(label: str) -> tuple[str, int]:
    low = (label or "").strip().lower()
    for key, mapped in _COND_MAP.items():
        if key in low:
            return mapped
    return ("NM", 0)


def _sets_equivalent(doc_set: str, target_set_name: str) -> bool:
    """
    Matches TCGplayer set names against Scryfall set names, handling ordering
    differences such as 'Commander: Bloomburrow' vs 'Bloomburrow Commander'
    and 'The Hobbit: Eternal-Legal' vs 'The Hobbit Eternal'.
    """
    n_doc = _normalize_text(doc_set)
    n_target = _normalize_text(target_set_name)
    if not n_doc or not n_target:
        return False
    if n_target in n_doc or n_doc in n_target:
        return True

    # Normalize Commander / Eternal / Eternal-Legal / Universes Beyond prefix/suffix differences
    base_doc = re.sub(r"\b(commander|eternal legal|eternal|universes beyond)\b", "", n_doc).strip()
    base_doc = " ".join(base_doc.split())
    base_target = re.sub(r"\b(commander|eternal legal|eternal|universes beyond)\b", "", n_target).strip()
    base_target = " ".join(base_target.split())
    if base_doc and base_target and (base_doc == base_target or base_doc in base_target or base_target in base_doc):
        doc_is_cmd = any(k in n_doc for k in ("commander", "eternal"))
        target_is_cmd = any(k in n_target for k in ("commander", "eternal"))
        is_ub_commander_only = ("universes beyond" in n_doc) != ("universes beyond" in n_target) and base_doc == base_target
        if doc_is_cmd == target_is_cmd or is_ub_commander_only:
            return True
    return False


def _build_product_url(item: dict[str, Any], fallback_url: str) -> str:
    pid = item.get("id")
    line_slug = (item.get("productLineUrlName") or "magic").strip("/")
    set_slug = (item.get("setUrlName") or "").strip("/")
    prod_slug = (item.get("productUrlName") or "").strip("/")
    if pid and set_slug and prod_slug:
        return f"{GSG_BASE_URL}/catalog/{line_slug}/{set_slug}/{prod_slug}/{pid}"
    return fallback_url


class GetSomeGameProvider:
    """Live stock and price scanner targeting Get Some Game (TCGplayer Pro storefront)."""

    _shared_lock = threading.Lock()
    _shared_search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
    _shared_sku_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
    _shared_product_cache: dict[int, tuple[float, dict[str, Any]]] = {}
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
        self._local_search_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._local_sku_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        self._local_product_cache: dict[int, tuple[float, dict[str, Any]]] = {}

    @classmethod
    def clear_shared_cache(cls) -> None:
        with cls._shared_lock:
            cls._shared_search_cache.clear()
            cls._shared_sku_cache.clear()
            cls._shared_product_cache.clear()

    def _create_session(self) -> requests.Session:
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "Origin": GSG_BASE_URL,
            "Referer": f"{GSG_BASE_URL}/",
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
        with GetSomeGameProvider._rate_lock:
            now = time.monotonic()
            gap = now - GetSomeGameProvider._last_req_ts
            if gap < self._MIN_INTERVAL:
                time.sleep(self._MIN_INTERVAL - gap)
            GetSomeGameProvider._last_req_ts = time.monotonic()

    @staticmethod
    def _build_search_url(query: str) -> str:
        return (
            f"{GSG_BASE_URL}/search/products"
            f"?productLineName=Magic%3A+The+Gathering&q={urllib.parse.quote_plus(query or '')}"
        )

    def _empty_result(
        self,
        card_name: str,
        *,
        condition: str = "NM",
        search_url: Optional[str] = None,
    ) -> dict[str, Any]:
        url = search_url or self._build_search_url(card_name)
        return {
            "vendor_name": "Get Some Game",
            "price": 0.0,
            "condition": condition,
            "in_stock": False,
            "qty_retail": 0,
            "product_url": url,
            "search_url": url,
        }

    def _search_catalog(
        self,
        query: str,
        *,
        product_types: Optional[list[str]] = None,
        size: int = 50,
        timeout: float = 8.0,
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        """Queries POST /api/catalog/search (returns only in-stock items by default)."""
        clean_q = (query or "").strip()
        if not clean_q:
            return []

        pt_key = ",".join(sorted(product_types)) if product_types else "*"
        cache_key = f"{pt_key}|{size}|{clean_q.lower()}"
        lock = self._shared_lock if self._use_shared_cache else self._local_lock
        cache = self._shared_search_cache if self._use_shared_cache else self._local_search_cache
        now = time.monotonic()

        if not force_refresh:
            with lock:
                hit = cache.get(cache_key)
                if hit and (now - hit[0]) < self.cache_ttl_seconds:
                    return list(hit[1])

        filters: dict[str, Any] = {}
        if product_types:
            filters["productTypeName"] = list(product_types)

        payload = {
            "query": clean_q,
            "context": {"productLineName": "Magic: The Gathering"},
            "filters": filters,
            "from": 0,
            "size": max(1, min(50, int(size))),
            "sort": None,
        }

        items: list[dict[str, Any]] = []
        for attempt in range(2):
            try:
                self._pace_request()
                resp = self.session.post(GSG_SEARCH_URL, json=payload, timeout=max(1.0, float(timeout)))
                if resp.status_code == 200:
                    data = resp.json() or {}
                    raw_items = (data.get("products") or {}).get("items") or []
                    if isinstance(raw_items, list):
                        items = [it for it in raw_items if isinstance(it, dict)]
                    break
                if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(0.6)
                    continue
                logger.debug("Get Some Game catalog search HTTP %s for '%s'", resp.status_code, clean_q)
                break
            except Exception as exc:
                logger.debug("Get Some Game catalog search error for '%s' (attempt %d): %s", clean_q, attempt + 1, exc)
                if attempt == 0:
                    time.sleep(0.3)

        with lock:
            if len(cache) >= 1500:
                for old_k in list(cache.keys())[:300]:
                    cache.pop(old_k, None)
            cache[cache_key] = (time.monotonic(), items)

        return list(items)

    def _fetch_skus_batch(
        self,
        product_ids: list[int],
        *,
        timeout: float = 8.0,
        force_refresh: bool = False,
    ) -> dict[int, list[dict[str, Any]]]:
        """Batch-fetches live SKUs via GET /api/inventory/skus?productIds=... with TTL caching."""
        clean_ids = [int(pid) for pid in dict.fromkeys(product_ids) if pid]
        if not clean_ids:
            return {}

        lock = self._shared_lock if self._use_shared_cache else self._local_lock
        cache = self._shared_sku_cache if self._use_shared_cache else self._local_sku_cache
        now = time.monotonic()

        result: dict[int, list[dict[str, Any]]] = {}
        missing: list[int] = []
        if not force_refresh:
            with lock:
                for pid in clean_ids:
                    hit = cache.get(pid)
                    if hit and (now - hit[0]) < self.cache_ttl_seconds:
                        result[pid] = list(hit[1])
                    else:
                        missing.append(pid)
        else:
            missing = list(clean_ids)

        for chunk_start in range(0, len(missing), 25):
            chunk = missing[chunk_start:chunk_start + 25]
            ids_param = ",".join(str(pid) for pid in chunk)
            url = f"{GSG_SKUS_URL}?productIds={ids_param}"
            fetched_map: dict[int, list[dict[str, Any]]] = {pid: [] for pid in chunk}
            fetched_ok = False
            for attempt in range(2):
                try:
                    self._pace_request()
                    resp = self.session.get(url, timeout=max(1.0, float(timeout)))
                    if resp.status_code == 200:
                        data = resp.json() or []
                        if isinstance(data, list):
                            for entry in data:
                                if not isinstance(entry, dict):
                                    continue
                                pid = _safe_int(entry.get("productId"))
                                skus = entry.get("skus") or []
                                if pid and isinstance(skus, list):
                                    fetched_map[pid] = [sk for sk in skus if isinstance(sk, dict)]
                        fetched_ok = True
                        break
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt == 0:
                        time.sleep(0.6)
                        continue
                    logger.debug("Get Some Game SKU fetch HTTP %s for %s", resp.status_code, ids_param)
                    break
                except Exception as exc:
                    logger.debug("Get Some Game SKU fetch error for %s: %s", ids_param, exc)
                    if attempt == 0:
                        time.sleep(0.3)

            if fetched_ok:
                ts = time.monotonic()
                with lock:
                    if len(cache) >= 3000:
                        for old_k in list(cache.keys())[:500]:
                            cache.pop(old_k, None)
                    for pid, skus in fetched_map.items():
                        cache[pid] = (ts, skus)
            for pid, skus in fetched_map.items():
                result[pid] = list(skus)

        return result

    def _get_product_detail(
        self,
        product_id: int,
        *,
        timeout: float = 8.0,
    ) -> Optional[dict[str, Any]]:
        """Fetches product metadata (including URL slugs & collector number) from /api/catalog/products/{id}."""
        pid = _safe_int(product_id)
        if not pid:
            return None

        lock = self._shared_lock if self._use_shared_cache else self._local_lock
        cache = self._shared_product_cache if self._use_shared_cache else self._local_product_cache
        now = time.monotonic()

        with lock:
            hit = cache.get(pid)
            if hit and (now - hit[0]) < self.cache_ttl_seconds:
                return dict(hit[1])

        try:
            self._pace_request()
            resp = self.session.get(f"{GSG_PRODUCT_URL}/{pid}", timeout=max(1.0, float(timeout)))
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict) and data.get("id"):
                    with lock:
                        if len(cache) >= 2000:
                            for old_k in list(cache.keys())[:400]:
                                cache.pop(old_k, None)
                        cache[pid] = (time.monotonic(), data)
                    return dict(data)
        except Exception as exc:
            logger.debug("Get Some Game product detail error for %s: %s", pid, exc)
        return None

    @staticmethod
    def _is_card_name_match(product_name: str, target_card_name: str) -> bool:
        norm_target = _normalize_text(target_card_name)
        if not norm_target or not product_name:
            return False

        norm_raw = _normalize_text(product_name)
        for jt in _JUNK_TERMS:
            jt_norm = _normalize_text(jt)
            if re.search(r"\b" + re.escape(jt_norm) + r"\b", norm_raw):
                if not re.search(r"\b" + re.escape(jt_norm) + r"\b", norm_target):
                    return False

        base = _extract_base_name(product_name)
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

    @staticmethod
    def _select_best_sku(
        skus: list[dict[str, Any]],
        *,
        finish: str = "nonfoil",
        wants_japanese: bool = False,
        is_sealed: bool = False,
    ) -> Optional[dict[str, Any]]:
        """
        Picks the lowest-priced in-stock SKU matching language and finish constraints.
        Tie-breaks by best condition (NM < LP < MP < HP < Damaged).
        """
        finish_clean = (finish or "nonfoil").strip().lower()
        if is_sealed or finish_clean in ("any", "sealed", ""):
            target_foil: Optional[bool] = None
        elif finish_clean in ("foil", "etched"):
            target_foil = True
        else:
            target_foil = False

        matches: list[tuple[float, int, str, int, bool]] = []
        for sk in skus or []:
            if not isinstance(sk, dict):
                continue
            qty = _safe_int(sk.get("quantity"))
            price = _safe_float(sk.get("price"))
            if qty <= 0 or price <= 0:
                continue

            lang = (sk.get("languageName") or "English").strip().lower()
            if lang and lang != "english":
                if not (wants_japanese and "japanese" in lang):
                    continue

            is_foil = bool(sk.get("isFoil", False))
            if target_foil is not None and is_foil != target_foil:
                continue

            cond_label, cond_rank = _normalize_condition(str(sk.get("conditionName") or ("Unopened" if is_sealed else "Near Mint")))
            if is_sealed:
                cond_label = "Unopened"
            elif is_foil and finish_clean == "any":
                cond_label = f"{cond_label} Foil"

            matches.append((price, cond_rank, cond_label, qty, is_foil))

        if not matches:
            return None

        matches.sort(key=lambda r: (r[0], r[1]))
        best = matches[0]
        return {
            "price": best[0],
            "condition": best[2],
            "in_stock": True,
            "qty_retail": best[3],
            "is_foil": best[4],
        }

    def search_card(
        self,
        card_name: str,
        *,
        set_name: Optional[str] = None,
        set_code: Optional[str] = None,
        collector_number: Optional[str] = None,
        finish: str = "nonfoil",
        is_any_version: bool = False,
        tcgplayer_id: Optional[int] = None,
        fast_mode: bool = False,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """
        Searches Get Some Game inventory for a single MTG card.
        Returns a normalized VendorPrice-compatible dict (with in_stock=False when OOS).
        """
        if not card_name or not card_name.strip():
            return self._empty_result(card_name or "")

        base_input = _extract_base_name(card_name) or card_name
        clean_name = unicodedata.normalize("NFKD", base_input).encode("ASCII", "ignore").decode("utf-8").strip()
        primary_name = clean_name.split(" // ")[0].strip()
        search_url = self._build_search_url(primary_name or clean_name)

        eff_timeout = min(timeout, 5.0) if fast_mode else timeout
        target_set_name = (set_name or "").strip()
        target_set_code = (set_code or "").strip().lower()
        target_cn = str(collector_number or "").strip().lower().lstrip("0")
        wants_japanese = any(
            k in (card_name or "").lower() or k in target_set_name.lower()
            for k in ("japanese", "jpn")
        )
        specific_mode = (not is_any_version) and bool(tcgplayer_id or target_set_code or target_set_name or target_cn)

        # Fast exact-printing path: TCGplayer Pro product IDs match Scryfall's tcgplayer_id directly
        if specific_mode and tcgplayer_id:
            pid = _safe_int(tcgplayer_id)
            if pid:
                sku_map = self._fetch_skus_batch([pid], timeout=eff_timeout)
                best_sku = self._select_best_sku(
                    sku_map.get(pid, []),
                    finish=finish,
                    wants_japanese=wants_japanese,
                    is_sealed=False,
                )
                if best_sku:
                    detail = self._get_product_detail(pid, timeout=eff_timeout)
                    product_url = _build_product_url(detail, search_url) if detail else search_url
                    return {
                        "vendor_name": "Get Some Game",
                        "price": best_sku["price"],
                        "condition": best_sku["condition"],
                        "in_stock": True,
                        "qty_retail": best_sku["qty_retail"],
                        "product_url": product_url,
                        "search_url": search_url,
                        "edition": (detail or {}).get("setName") or target_set_name or "",
                    }
                return self._empty_result(card_name, search_url=search_url)

        # Catalog search path (in-stock items only)
        raw_items = self._search_catalog(
            primary_name or clean_name,
            product_types=["Cards"],
            size=25 if fast_mode else 50,
            timeout=eff_timeout,
        )
        if not raw_items:
            return self._empty_result(card_name, search_url=search_url)

        name_matched: list[dict[str, Any]] = []
        for it in raw_items:
            p_name = str(it.get("name") or "")
            if not (
                self._is_card_name_match(p_name, base_input)
                or self._is_card_name_match(p_name, primary_name)
                or self._is_card_name_match(p_name, card_name)
            ):
                continue
            if not wants_japanese and any(k in p_name.lower() for k in ("(jp", "japanese", "[jpn]")):
                continue
            if is_any_version and any(
                k in p_name.lower() for k in ("serialized", "oversized", "world championship", "gold-bordered")
            ):
                continue
            name_matched.append(it)

        if not name_matched:
            return self._empty_result(card_name, search_url=search_url)

        candidates = name_matched
        if specific_mode:
            # Filter strictly by set name when specified
            if target_set_name:
                set_matched = [
                    it for it in candidates
                    if _sets_equivalent(str(it.get("setName") or ""), target_set_name)
                ]
                if not set_matched:
                    return self._empty_result(card_name, search_url=search_url)
                candidates = set_matched

            # Narrow by collector number if provided
            if target_cn and len(candidates) > 0:
                cn_direct = []
                cn_unknown = []
                for it in candidates:
                    paren_cn = _extract_paren_number(str(it.get("name") or ""))
                    if paren_cn:
                        if paren_cn == target_cn:
                            cn_direct.append(it)
                    else:
                        cn_unknown.append(it)

                if cn_direct:
                    candidates = cn_direct
                elif cn_unknown and (len(cn_unknown) <= 4 or not fast_mode):
                    # Verify collector number via /api/catalog/products/{id} customAttributes["#"]
                    verified = []
                    for it in cn_unknown[:6]:
                        det = self._get_product_detail(_safe_int(it.get("id")), timeout=eff_timeout)
                        det_cn = str(((det or {}).get("customAttributes") or {}).get("#") or "").strip().lower().lstrip("0")
                        if det_cn == target_cn:
                            verified.append(it)
                    if verified:
                        candidates = verified
                    elif not target_set_name:
                        return self._empty_result(card_name, search_url=search_url)
                    else:
                        # Specific collector_number did not match any verified in-stock printing in this set
                        return self._empty_result(card_name, search_url=search_url)

        # Sort candidates by lowestPrice ascending so we inspect cheapest printings first
        candidates.sort(key=lambda it: _safe_float(it.get("lowestPrice")) or 999999.0)
        probe_list = candidates[: (10 if fast_mode else 25)]
        pids = [_safe_int(it.get("id")) for it in probe_list if _safe_int(it.get("id"))]
        sku_map = self._fetch_skus_batch(pids, timeout=eff_timeout)

        best_offer: Optional[tuple[float, int, dict[str, Any], dict[str, Any]]] = None
        for it in probe_list:
            pid = _safe_int(it.get("id"))
            best_sku = self._select_best_sku(
                sku_map.get(pid, []),
                finish=finish,
                wants_japanese=wants_japanese,
                is_sealed=False,
            )
            if not best_sku:
                continue
            _, cond_rank = _normalize_condition(best_sku["condition"])
            score = (best_sku["price"], cond_rank)
            if best_offer is None or score < (best_offer[0], best_offer[1]):
                best_offer = (best_sku["price"], cond_rank, it, best_sku)

        if best_offer is None:
            return self._empty_result(card_name, search_url=search_url)

        _, _, best_item, best_sku = best_offer
        return {
            "vendor_name": "Get Some Game",
            "price": best_sku["price"],
            "condition": best_sku["condition"],
            "in_stock": True,
            "qty_retail": best_sku["qty_retail"],
            "product_url": _build_product_url(best_item, search_url),
            "search_url": search_url,
            "edition": str(best_item.get("setName") or ""),
        }

    def find_offer(
        self,
        item_name: str,
        *,
        tcgplayer_product_id: Optional[int] = None,
        force_refresh: bool = False,
        timeout: float = 10.0,
    ) -> Optional[dict[str, Any]]:
        """
        Finds a matching sealed MTG product on Get Some Game.
        When `tcgplayer_product_id` is provided, checks exact SKU inventory directly.
        """
        if not item_name or not item_name.strip():
            return None

        kw = re.sub(r"\s+-\s+", " ", item_name.strip())
        kw = re.sub(r"\s+", " ", kw).strip()
        search_url = self._build_search_url(kw)

        # Direct exact match by TCGplayer Product ID
        if tcgplayer_product_id:
            pid = _safe_int(tcgplayer_product_id)
            if pid:
                sku_map = self._fetch_skus_batch([pid], timeout=timeout, force_refresh=force_refresh)
                best_sku = self._select_best_sku(
                    sku_map.get(pid, []),
                    finish="sealed",
                    is_sealed=True,
                )
                if best_sku:
                    detail = self._get_product_detail(pid, timeout=timeout)
                    product_url = _build_product_url(detail, search_url) if detail else search_url
                    return {
                        "vendor_name": "Get Some Game",
                        "price": best_sku["price"],
                        "condition": "Unopened",
                        "in_stock": True,
                        "qty_retail": best_sku["qty_retail"],
                        "product_url": product_url,
                        "search_url": search_url,
                        "matched_title": (detail or {}).get("name") or item_name,
                    }
                return self._empty_result(item_name, condition="Unopened", search_url=search_url)

        # Fallback: catalog search for non-Card MTG products
        raw_items = self._search_catalog(
            kw,
            product_types=None,
            size=24,
            timeout=timeout,
            force_refresh=force_refresh,
        )
        if not raw_items:
            return None

        scored: list[tuple[float, dict[str, Any]]] = []
        for it in raw_items:
            title = str(it.get("name") or "")
            if not title:
                continue
            edition = str(it.get("setName") or "")
            m = match_sealed(title, item_name, listing_edition=edition)
            if m.matched:
                scored.append((m.score, it))

        if not scored:
            return None

        scored.sort(key=lambda pair: pair[0], reverse=True)
        top_items = [pair[1] for pair in scored[:10]]
        pids = [_safe_int(it.get("id")) for it in top_items if _safe_int(it.get("id"))]
        sku_map = self._fetch_skus_batch(pids, timeout=timeout, force_refresh=force_refresh)

        best_sealed: Optional[tuple[float, float, dict[str, Any], dict[str, Any]]] = None
        for score_val, it in scored[:10]:
            pid = _safe_int(it.get("id"))
            best_sku = self._select_best_sku(sku_map.get(pid, []), finish="sealed", is_sealed=True)
            if not best_sku:
                continue
            rank = (score_val, -best_sku["price"])
            if best_sealed is None or rank > (best_sealed[0], best_sealed[1]):
                best_sealed = (score_val, -best_sku["price"], it, best_sku)

        if best_sealed is None:
            return None

        _, _, best_item, best_sku = best_sealed
        return {
            "vendor_name": "Get Some Game",
            "price": best_sku["price"],
            "condition": "Unopened",
            "in_stock": True,
            "qty_retail": best_sku["qty_retail"],
            "product_url": _build_product_url(best_item, search_url),
            "search_url": search_url,
            "matched_title": str(best_item.get("name") or item_name),
        }
