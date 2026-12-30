"""
ManaPool MTG Provider (Singles & Sealed).

Uses ManaPool's official public JSON price feeds:
    GET https://manapool.com/api/v1/prices/singles
    GET https://manapool.com/api/v1/prices/sealed

All monetary values in ManaPool's API are integer USD cents. Both feeds are
cached in memory (30 min TTL + ETag / Last-Modified conditional GETs) and
indexed by Scryfall ID, TCGplayer Product ID, and normalized card name.
"""

from __future__ import annotations

import gc
import logging
import re
import threading
import time
import unicodedata
import urllib.parse
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Optional

import requests

from card_utils import strip_variant_suffixes
from .sealed_matcher import match_sealed

logger = logging.getLogger(__name__)

MANAPOOL_SINGLES_URL = "https://manapool.com/api/v1/prices/singles"
MANAPOOL_SEALED_URL = "https://manapool.com/api/v1/prices/sealed"
MANAPOOL_BASE_URL = "https://manapool.com"
DEFAULT_CACHE_TTL_SECONDS = 1800  # 30 minutes

_NON_PLAYABLE_SET_CODES = frozenset({
    "30A", "CEI", "CED",
    "WC97", "WC98", "WC99", "WC00", "WC01", "WC02", "WC03", "WC04",
    "OVNT", "OARC", "OPCA", "OE01", "OHOP", "PCEL", "PHTR",
})

_NON_PLAYABLE_PROMO_TYPES = frozenset({
    "thick",
    "playtest",
    "memorabilia",
    "tourney",
    "art_series",
})

_COND_RANK = {"NM": 0, "LP": 1, "MP": 2}


def _cents_to_dollars(val: Any) -> float:
    """Converts integer/numeric USD cents to rounded USD dollars, or 0.0 if invalid."""
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        cents = float(val)
    except (TypeError, ValueError):
        return 0.0
    if cents <= 0:
        return 0.0
    return round(cents / 100.0, 2)


def _safe_int(val: Any) -> int:
    if val is None or isinstance(val, bool):
        return 0
    try:
        return max(0, int(val))
    except (TypeError, ValueError):
        return 0


def _safe_opt_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = int(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _normalize_card_name(name: str) -> str:
    """Normalizes card names (strip diacritics, lowercase, normalize quotes/whitespace)."""
    if not name:
        return ""
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    s = ascii_only.lower().replace("’", "'").replace("`", "'")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _normalize_collector_number(cn: Optional[str]) -> str:
    raw = str(cn or "").strip().lower()
    if not raw:
        return ""
    return raw.lstrip("0") or "0"


@dataclass(frozen=True)
class _ManaPoolSingle:
    name: str
    set_code: str
    number: str
    scryfall_id: str
    scryfall_ids: tuple[str, ...]
    tcgplayer_product_id: Optional[int]
    available_quantity: int
    is_oversized: bool
    promo_types: frozenset[str]
    url: str
    nm_price: float
    lp_price: float
    any_price: float
    nm_foil_price: float
    lp_foil_price: float
    any_foil_price: float
    nm_etched_price: float
    lp_etched_price: float
    any_etched_price: float
    market_price: float
    market_foil_price: float


def _parse_single_entry(raw: dict[str, Any]) -> Optional[_ManaPoolSingle]:
    name = str(raw.get("name") or "").strip()
    if not name:
        return None

    sf_main = str(raw.get("scryfall_id") or "").strip().lower()
    sf_list_raw = raw.get("scryfall_ids")
    sf_list: list[str] = []
    seen_sf: set[str] = set()
    if sf_main:
        seen_sf.add(sf_main)
        sf_list.append(sf_main)
    if isinstance(sf_list_raw, list):
        for sid in sf_list_raw:
            s_clean = str(sid or "").strip().lower()
            if s_clean and s_clean not in seen_sf:
                seen_sf.add(s_clean)
                sf_list.append(s_clean)

    promos_raw = raw.get("promo_types")
    promos = frozenset(
        str(p).strip().lower() for p in promos_raw if str(p).strip()
    ) if isinstance(promos_raw, list) else frozenset()

    return _ManaPoolSingle(
        name=name,
        set_code=str(raw.get("set_code") or "").strip().upper(),
        number=str(raw.get("number") or "").strip(),
        scryfall_id=sf_main,
        scryfall_ids=tuple(sf_list),
        tcgplayer_product_id=_safe_opt_int(raw.get("tcgplayer_product_id")),
        available_quantity=_safe_int(raw.get("available_quantity")),
        is_oversized=bool(raw.get("is_oversized", False)),
        promo_types=promos,
        url=str(raw.get("url") or "").strip(),
        nm_price=_cents_to_dollars(raw.get("price_cents_nm")),
        lp_price=_cents_to_dollars(raw.get("price_cents_lp_plus")),
        any_price=_cents_to_dollars(raw.get("price_cents")),
        nm_foil_price=_cents_to_dollars(raw.get("price_cents_nm_foil")),
        lp_foil_price=_cents_to_dollars(raw.get("price_cents_lp_plus_foil")),
        any_foil_price=_cents_to_dollars(raw.get("price_cents_foil")),
        nm_etched_price=_cents_to_dollars(raw.get("price_cents_nm_etched")),
        lp_etched_price=_cents_to_dollars(raw.get("price_cents_lp_plus_etched")),
        any_etched_price=_cents_to_dollars(raw.get("price_cents_etched")),
        market_price=_cents_to_dollars(raw.get("price_market")),
        market_foil_price=_cents_to_dollars(raw.get("price_market_foil")),
    )


def _is_non_playable(entry: _ManaPoolSingle) -> bool:
    if entry.is_oversized:
        return True
    if entry.set_code in _NON_PLAYABLE_SET_CODES:
        return True
    if entry.promo_types & _NON_PLAYABLE_PROMO_TYPES:
        return True
    return False


def _best_price_for_finish(entry: _ManaPoolSingle, finish: str) -> Optional[tuple[float, str]]:
    """Returns (price_usd, condition_label) for the requested finish, or None."""
    f = (finish or "nonfoil").strip().lower()
    if f == "nonfoil":
        tiers = (
            (entry.nm_price, "NM"),
            (entry.lp_price, "LP"),
            (entry.any_price, "MP"),
        )
        for p, cond in tiers:
            if p > 0:
                return p, cond
        return None

    if f == "foil":
        tiers = (
            (entry.nm_foil_price, "NM"),
            (entry.lp_foil_price, "LP"),
            (entry.any_foil_price, "MP"),
        )
        for p, cond in tiers:
            if p > 0:
                return p, cond
        return None

    if f == "etched":
        tiers = (
            (entry.nm_etched_price, "NM"),
            (entry.lp_etched_price, "LP"),
            (entry.any_etched_price, "MP"),
        )
        for p, cond in tiers:
            if p > 0:
                return p, cond
        return None

    # "any" or "": best across nonfoil, foil, and etched
    options: list[tuple[float, str]] = []
    for sub_finish in ("nonfoil", "foil", "etched"):
        res = _best_price_for_finish(entry, sub_finish)
        if res is not None:
            options.append(res)
    if not options:
        return None
    options.sort(key=lambda pair: (pair[0], _COND_RANK.get(pair[1], 9)))
    return options[0]


class ManaPoolProvider:
    """Fetches, caches, and queries ManaPool's public singles and sealed price feeds."""

    _shared_singles_lock = threading.Lock()
    _shared_by_scryfall: dict[str, list[_ManaPoolSingle]] = {}
    _shared_by_tcg_pid: dict[int, list[_ManaPoolSingle]] = {}
    _shared_by_name: dict[str, list[_ManaPoolSingle]] = {}
    _shared_singles_fetched_at: float = 0.0
    _shared_singles_etag: Optional[str] = None
    _shared_singles_last_modified: Optional[str] = None

    _shared_sealed_lock = threading.Lock()
    _shared_sealed_items: list[dict[str, Any]] = []
    _shared_sealed_by_tcg_pid: dict[int, list[dict[str, Any]]] = {}
    _shared_sealed_fetched_at: float = 0.0
    _shared_sealed_etag: Optional[str] = None
    _shared_sealed_last_modified: Optional[str] = None

    def __init__(
        self,
        session: Optional[requests.Session] = None,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        use_shared_cache: bool = True,
    ):
        self.session = session or requests.Session()
        self.session.headers.setdefault(
            "User-Agent",
            "Chimera-MTG-Tracker/1.0 (+https://github.com/chimera-mtg)",
        )
        self.session.headers.setdefault("Accept", "application/json")
        self.session.headers.setdefault("Accept-Encoding", "gzip, deflate")
        self.cache_ttl_seconds = max(0, int(cache_ttl_seconds))
        self.use_shared_cache = bool(use_shared_cache and session is None)

        self._inst_singles_lock = threading.Lock()
        self._inst_by_scryfall: dict[str, list[_ManaPoolSingle]] = {}
        self._inst_by_tcg_pid: dict[int, list[_ManaPoolSingle]] = {}
        self._inst_by_name: dict[str, list[_ManaPoolSingle]] = {}
        self._inst_singles_fetched_at: float = 0.0
        self._inst_singles_etag: Optional[str] = None
        self._inst_singles_last_modified: Optional[str] = None

        self._inst_sealed_lock = threading.Lock()
        self._inst_sealed_items: list[dict[str, Any]] = []
        self._inst_sealed_by_tcg_pid: dict[int, list[dict[str, Any]]] = {}
        self._inst_sealed_fetched_at: float = 0.0
        self._inst_sealed_etag: Optional[str] = None
        self._inst_sealed_last_modified: Optional[str] = None

    @classmethod
    def clear_shared_cache(cls) -> None:
        with cls._shared_singles_lock:
            cls._shared_by_scryfall = {}
            cls._shared_by_tcg_pid = {}
            cls._shared_by_name = {}
            cls._shared_singles_fetched_at = 0.0
            cls._shared_singles_etag = None
            cls._shared_singles_last_modified = None
        with cls._shared_sealed_lock:
            cls._shared_sealed_items = []
            cls._shared_sealed_by_tcg_pid = {}
            cls._shared_sealed_fetched_at = 0.0
            cls._shared_sealed_etag = None
            cls._shared_sealed_last_modified = None

    def _get_singles_indexes(
        self,
        force_refresh: bool = False,
        timeout: float = 25.0,
    ) -> tuple[
        dict[str, list[_ManaPoolSingle]],
        dict[int, list[_ManaPoolSingle]],
        dict[str, list[_ManaPoolSingle]],
    ]:
        lock = self._shared_singles_lock if self.use_shared_cache else self._inst_singles_lock
        now = time.time()

        with lock:
            if self.use_shared_cache:
                by_sf = self._shared_by_scryfall
                by_pid = self._shared_by_tcg_pid
                by_name = self._shared_by_name
                fetched_at = self._shared_singles_fetched_at
                etag = self._shared_singles_etag
                last_mod = self._shared_singles_last_modified
            else:
                by_sf = self._inst_by_scryfall
                by_pid = self._inst_by_tcg_pid
                by_name = self._inst_by_name
                fetched_at = self._inst_singles_fetched_at
                etag = self._inst_singles_etag
                last_mod = self._inst_singles_last_modified

            if not force_refresh and by_name and (now - fetched_at) < self.cache_ttl_seconds:
                return by_sf, by_pid, by_name

            headers: dict[str, str] = {}
            if not force_refresh and by_name:
                if etag:
                    headers["If-None-Match"] = etag
                if last_mod:
                    headers["If-Modified-Since"] = last_mod

            try:
                resp = self.session.get(
                    MANAPOOL_SINGLES_URL,
                    headers=headers,
                    timeout=timeout,
                )
                if resp.status_code == 304 and by_name:
                    if self.use_shared_cache:
                        type(self)._shared_singles_fetched_at = time.time()
                    else:
                        self._inst_singles_fetched_at = time.time()
                    return by_sf, by_pid, by_name

                resp.raise_for_status()
                payload = resp.json()
                data = payload.get("data") if isinstance(payload, dict) else None

                if isinstance(data, list):
                    new_by_sf: dict[str, list[_ManaPoolSingle]] = defaultdict(list)
                    new_by_pid: dict[int, list[_ManaPoolSingle]] = defaultdict(list)
                    new_by_name: dict[str, list[_ManaPoolSingle]] = defaultdict(list)

                    for raw in data:
                        if not isinstance(raw, dict):
                            continue
                        entry = _parse_single_entry(raw)
                        if not entry:
                            continue
                        for sid in entry.scryfall_ids:
                            new_by_sf[sid].append(entry)
                        if entry.tcgplayer_product_id is not None:
                            new_by_pid[entry.tcgplayer_product_id].append(entry)
                        norm_name = _normalize_card_name(entry.name)
                        if norm_name:
                            new_by_name[norm_name].append(entry)
                            if " // " in norm_name:
                                front = norm_name.split(" // ", 1)[0].strip()
                                if front:
                                    new_by_name[front].append(entry)

                    new_etag = resp.headers.get("ETag") or etag
                    new_last_mod = resp.headers.get("Last-Modified") or last_mod
                    now_ts = time.time()

                    by_sf_out = dict(new_by_sf)
                    by_pid_out = dict(new_by_pid)
                    by_name_out = dict(new_by_name)

                    if self.use_shared_cache:
                        cls = type(self)
                        cls._shared_by_scryfall = by_sf_out
                        cls._shared_by_tcg_pid = by_pid_out
                        cls._shared_by_name = by_name_out
                        cls._shared_singles_fetched_at = now_ts
                        cls._shared_singles_etag = new_etag
                        cls._shared_singles_last_modified = new_last_mod
                    else:
                        self._inst_by_scryfall = by_sf_out
                        self._inst_by_tcg_pid = by_pid_out
                        self._inst_by_name = by_name_out
                        self._inst_singles_fetched_at = now_ts
                        self._inst_singles_etag = new_etag
                        self._inst_singles_last_modified = new_last_mod

                    entry_count = len(data)
                    del payload, data, new_by_sf, new_by_pid, new_by_name
                    gc.collect()
                    logger.info(f"ManaPool singles pricelist indexed: {entry_count} entries.")
                    return by_sf_out, by_pid_out, by_name_out
            except Exception as exc:
                logger.warning(f"Failed to fetch ManaPool singles pricelist: {exc}")

            return by_sf, by_pid, by_name

    def _get_sealed_index(
        self,
        force_refresh: bool = False,
        timeout: float = 20.0,
    ) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]:
        lock = self._shared_sealed_lock if self.use_shared_cache else self._inst_sealed_lock
        now = time.time()

        with lock:
            if self.use_shared_cache:
                items = self._shared_sealed_items
                by_pid = self._shared_sealed_by_tcg_pid
                fetched_at = self._shared_sealed_fetched_at
                etag = self._shared_sealed_etag
                last_mod = self._shared_sealed_last_modified
            else:
                items = self._inst_sealed_items
                by_pid = self._inst_sealed_by_tcg_pid
                fetched_at = self._inst_sealed_fetched_at
                etag = self._inst_sealed_etag
                last_mod = self._inst_sealed_last_modified

            if not force_refresh and items and (now - fetched_at) < self.cache_ttl_seconds:
                return items, by_pid

            headers: dict[str, str] = {}
            if not force_refresh and items:
                if etag:
                    headers["If-None-Match"] = etag
                if last_mod:
                    headers["If-Modified-Since"] = last_mod

            try:
                resp = self.session.get(
                    MANAPOOL_SEALED_URL,
                    headers=headers,
                    timeout=timeout,
                )
                if resp.status_code == 304 and items:
                    if self.use_shared_cache:
                        type(self)._shared_sealed_fetched_at = time.time()
                    else:
                        self._inst_sealed_fetched_at = time.time()
                    return items, by_pid

                resp.raise_for_status()
                payload = resp.json()
                data = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(data, list):
                    clean_items: list[dict[str, Any]] = []
                    new_by_pid: dict[int, list[dict[str, Any]]] = defaultdict(list)
                    for raw in data:
                        if not isinstance(raw, dict):
                            continue
                        clean_items.append(raw)
                        pid = _safe_opt_int(raw.get("tcgplayer_product_id"))
                        if pid is not None:
                            new_by_pid[pid].append(raw)

                    by_pid_out = dict(new_by_pid)
                    new_etag = resp.headers.get("ETag") or etag
                    new_last_mod = resp.headers.get("Last-Modified") or last_mod
                    now_ts = time.time()

                    if self.use_shared_cache:
                        cls = type(self)
                        cls._shared_sealed_items = clean_items
                        cls._shared_sealed_by_tcg_pid = by_pid_out
                        cls._shared_sealed_fetched_at = now_ts
                        cls._shared_sealed_etag = new_etag
                        cls._shared_sealed_last_modified = new_last_mod
                    else:
                        self._inst_sealed_items = clean_items
                        self._inst_sealed_by_tcg_pid = by_pid_out
                        self._inst_sealed_fetched_at = now_ts
                        self._inst_sealed_etag = new_etag
                        self._inst_sealed_last_modified = new_last_mod

                    logger.info(f"ManaPool sealed pricelist refreshed: {len(clean_items)} products.")
                    return clean_items, by_pid_out
            except Exception as exc:
                logger.warning(f"Failed to fetch ManaPool sealed pricelist: {exc}")

            return items, by_pid

    def _lookup_by_name(
        self,
        card_name: str,
        by_name: dict[str, list[_ManaPoolSingle]],
    ) -> list[_ManaPoolSingle]:
        stripped_card_name = strip_variant_suffixes(card_name, strip_all_parens=True) or card_name
        norm = _normalize_card_name(card_name)
        hits = list(by_name.get(norm, []))
        if not hits and stripped_card_name != card_name:
            norm_stripped = _normalize_card_name(stripped_card_name)
            hits = list(by_name.get(norm_stripped, []))
            norm = norm_stripped
        if not hits and " // " in norm:
            front = norm.split(" // ", 1)[0].strip()
            hits = list(by_name.get(front, []))
        return hits

    def search_card(
        self,
        card_name: str,
        *,
        scryfall_id: Optional[str] = None,
        tcgplayer_product_id: Optional[int] = None,
        set_code: Optional[str] = None,
        collector_number: Optional[str] = None,
        finish: str = "nonfoil",
        is_any_version: bool = False,
        timeout: float = 25.0,
    ) -> Optional[dict[str, Any]]:
        """
        Looks up a single MTG card in ManaPool's cached singles pricelist.
        Returns a VendorPrice-compatible dict, or None if not found.
        """
        if not card_name or not card_name.strip():
            return None

        by_sf, by_pid, by_name = self._get_singles_indexes(timeout=timeout)
        if not by_name and not by_sf:
            return None

        candidates: list[_ManaPoolSingle] = []
        sf_clean = str(scryfall_id or "").strip().lower()
        pid_clean = _safe_opt_int(tcgplayer_product_id)
        sc_clean = str(set_code or "").strip().upper()
        cn_clean = _normalize_collector_number(collector_number)

        if not is_any_version and (sf_clean or pid_clean is not None or sc_clean):
            if sf_clean:
                candidates = list(by_sf.get(sf_clean, []))
            if not candidates and pid_clean is not None:
                candidates = list(by_pid.get(pid_clean, []))
            if not candidates and sc_clean:
                name_hits = self._lookup_by_name(card_name, by_name)
                sc_hits = [e for e in name_hits if e.set_code == sc_clean]
                if cn_clean:
                    cn_hits = [
                        e for e in sc_hits
                        if _normalize_collector_number(e.number) == cn_clean
                    ]
                    candidates = cn_hits if cn_hits else []
                else:
                    candidates = sc_hits
            if not candidates:
                return None
        else:
            candidates = self._lookup_by_name(card_name, by_name)
            if not candidates:
                return None
            playable = [e for e in candidates if not _is_non_playable(e)]
            if playable:
                candidates = playable

            low_input = card_name.lower()
            for kw, url_kw, promo_kw in (
                ("borderless", "borderless", "borderless"),
                ("showcase", "showcase", "showcase"),
                ("extended art", "extended-art", "extendedart"),
                ("retro", "retro", "retro"),
            ):
                if kw in low_input:
                    filtered = [
                        e for e in candidates
                        if url_kw in e.url.lower()
                        or promo_kw in e.promo_types
                        or kw in e.promo_types
                    ]
                    if filtered:
                        candidates = filtered
                    break

        scored: list[tuple[float, int, int, _ManaPoolSingle, str]] = []
        for entry in candidates:
            if entry.available_quantity <= 0:
                continue
            price_cond = _best_price_for_finish(entry, finish)
            if price_cond is None:
                continue
            price, cond = price_cond
            if price <= 0:
                continue
            scored.append((
                price,
                _COND_RANK.get(cond, 9),
                -entry.available_quantity,
                entry,
                cond,
            ))

        if not scored:
            return None

        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        best_price, _, _, best_entry, best_cond = scored[0]
        search_url = f"{MANAPOOL_BASE_URL}/cards?q={urllib.parse.quote_plus(card_name)}"

        return {
            "vendor_name": "ManaPool",
            "price": float(best_price),
            "condition": best_cond,
            "in_stock": bool(best_entry.available_quantity > 0 and best_price > 0),
            "qty_retail": int(best_entry.available_quantity),
            "product_url": best_entry.url or search_url,
            "search_url": search_url,
            "edition": best_entry.set_code,
        }

    def find_offer(
        self,
        item_name: str,
        *,
        tcgplayer_product_id: Optional[int] = None,
        force_refresh: bool = False,
        timeout: float = 20.0,
    ) -> Optional[dict[str, Any]]:
        """
        Finds the best matching sealed product on ManaPool for `item_name`.
        Returns a VendorPrice-compatible dict, or None if no product matches.
        """
        if not item_name or not item_name.strip():
            return None

        items, by_pid = self._get_sealed_index(force_refresh=force_refresh, timeout=timeout)
        if not items:
            return None

        search_url = f"{MANAPOOL_BASE_URL}/cards?q={urllib.parse.quote_plus(item_name)}"
        pid_clean = _safe_opt_int(tcgplayer_product_id)

        best: Optional[dict[str, Any]] = None

        # 1. Exact TCGplayer Product ID lookup
        if pid_clean is not None and pid_clean in by_pid:
            pid_hits = list(by_pid[pid_clean])
            en_hits = [h for h in pid_hits if str(h.get("language_id") or "EN").upper() == "EN"]
            pool = en_hits or pid_hits
            in_stock_pool = [
                h for h in pool
                if _safe_int(h.get("available_quantity")) > 0 and _cents_to_dollars(h.get("low_price")) > 0
            ]
            if in_stock_pool:
                in_stock_pool.sort(key=lambda h: _cents_to_dollars(h.get("low_price")))
                best = in_stock_pool[0]
            else:
                pool.sort(key=lambda h: _cents_to_dollars(h.get("low_price")) or 999999.0)
                best = pool[0] if pool else None

        # 2. Title matching fallback via sealed_matcher
        if best is None:
            candidates: list[tuple[int, float, int, float, dict[str, Any]]] = []
            for entry in items:
                title = str(entry.get("name") or "").strip()
                if not title:
                    continue
                set_code = str(entry.get("set_code") or "").strip()
                res = match_sealed(title, item_name, listing_edition=set_code)
                if not res.matched:
                    continue
                lang_rank = 1 if str(entry.get("language_id") or "EN").upper() == "EN" else 0
                price = _cents_to_dollars(entry.get("low_price"))
                qty = _safe_int(entry.get("available_quantity"))
                in_stock_rank = 1 if (qty > 0 and price > 0) else 0
                candidates.append((
                    lang_rank,
                    res.score,
                    in_stock_rank,
                    -price if price > 0 else -999999.0,
                    entry,
                ))

            if not candidates:
                return None

            candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]), reverse=True)
            best = candidates[0][4]

        price = _cents_to_dollars(best.get("low_price"))
        qty = _safe_int(best.get("available_quantity"))
        in_stock = qty > 0 and price > 0
        product_url = str(best.get("url") or "").strip() or MANAPOOL_BASE_URL

        return {
            "vendor_name": "ManaPool",
            "price": price,
            "condition": "Unopened",
            "in_stock": in_stock,
            "qty_retail": qty,
            "product_url": product_url,
            "search_url": search_url,
            "matched_title": str(best.get("name") or ""),
            "matched_edition": str(best.get("set_code") or ""),
        }
