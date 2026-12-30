"""
Watchlist Tag Buyout Optimizer for Chimaera.

Finds the lowest-landed-cost way to buy out all active singles under a chosen
Watchlist tag across:
  1. Single dedicated retailers (Card Kingdom, Star City Games, CoolStuffInc, Mighty Meeple)
  2. Multiple TCGplayer sellers + TCGplayer Direct (with $5 / $50 free-shipping rules)
  3. Hybrid combinations of dedicated retailers + TCGplayer sellers
"""

from __future__ import annotations

import copy
import logging
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from card_utils import (
    card_identity_key,
    strip_variant_suffixes,
    tcg_product_name_variants,
)
from providers.tcgplayer_lots import (
    TCG_MP_SEARCH_URL,
    TCG_PRODUCT_LISTINGS_URL,
    TCGplayerLotProvider,
    UNIVERSES_WITHIN_ALIASES,
    _is_specific_version_item,
    _item_slot_key,
    _listing_matches_finish,
    _normalize_finish,
    _product_matches_specific_version,
    _safe_int_pid,
    is_reskin_tcg_product,
)
from tcgplayer_parser import extract_parenthetical_alias

logger = logging.getLogger(__name__)

DEDICATED_STORES: Tuple[str, ...] = (
    "Card Kingdom",
    "Star City Games",
    "CoolStuffInc",
    "Mighty Meeple",
    "Get Some Game",
    "Twist of Fate Games",
    "ManaPool",
)

DEFAULT_STORE_SHIPPING: Dict[str, Dict[str, Any]] = {
    "Card Kingdom": {
        "enabled": True,
        "shipping": 4.99,
        "free_threshold": 50.00,
        "store_url": "https://www.cardkingdom.com",
        "mass_entry_url": "https://www.cardkingdom.com/builder",
    },
    "Star City Games": {
        "enabled": True,
        "shipping": 3.99,
        "free_threshold": 75.00,
        "store_url": "https://starcitygames.com",
        "mass_entry_url": "https://starcitygames.com/mass-entry/",
    },
    "CoolStuffInc": {
        "enabled": True,
        "shipping": 1.99,
        "free_threshold": 150.00,
        "store_url": "https://www.coolstuffinc.com",
        "mass_entry_url": "https://www.coolstuffinc.com/main_deckBuilder.php",
    },
    "Mighty Meeple": {
        "enabled": True,
        "shipping": 4.99,
        "free_threshold": 50.00,
        "store_url": "https://mightymeeple.com",
        "mass_entry_url": "https://mightymeeple.com",
    },
    "Get Some Game": {
        "enabled": True,
        "shipping": 4.99,
        "free_threshold": 50.00,
        "store_url": "https://getsomegame.tcgplayerpro.com",
        "mass_entry_url": "https://getsomegame.tcgplayerpro.com",
    },
    "Twist of Fate Games": {
        "enabled": True,
        "shipping": 4.99,
        "free_threshold": 200.00,
        "store_url": "https://www.twistoffategames.com/collections/magic-singles",
        "mass_entry_url": "https://www.twistoffategames.com/collections/magic-singles",
    },
    "ManaPool": {
        "enabled": True,
        "shipping": 4.99,
        "free_threshold": 60.00,
        "store_url": "https://manapool.com",
        "mass_entry_url": "https://manapool.com/add-deck",
    },
}

DEFAULT_TCG_DIRECT_SHIPPING: Dict[str, Any] = {
    "enabled": True,
    "shipping": 5.00,
    "free_threshold": 50.00,
}

DEFAULT_TCG_FREE_SHIP_THRESHOLD: float = 5.00
TCG_DIRECT_VENDOR_ID: str = "tcg_direct"

CONSOLIDATION_PENALTIES: Dict[str, float] = {
    "balanced": 1.50,   # Default: only add an extra package if it saves > $1.50 landed
    "tight": 3.50,      # Strong consolidation: only split if saving > $3.50/pkg
    "fewest": 1000.0,   # Minimize package count first, then lowest landed cost
    "cheapest": 0.0,    # Pure lowest landed dollar total (no package penalty)
}


def _seller_sales_bonus(sales_str: str) -> float:
    s = str(sales_str or "").replace(",", "").strip().rstrip("+")
    try:
        val = int(float(s))
    except (TypeError, ValueError):
        return 0.0
    if val >= 50000:
        return 6.0
    if val >= 25000:
        return 4.5
    if val >= 10000:
        return 3.5
    if val >= 5000:
        return 2.0
    if val >= 1000:
        return 1.0
    return 0.0


@dataclass
class Offer:
    slot_idx: int
    price: float
    condition: str = "NM"
    printing: str = "Normal"
    product_name: str = ""
    set_name: str = ""
    buy_url: str = ""
    store_search_url: str = ""
    shipping_price: float = 0.0
    is_direct_eligible: bool = False
    price_warning: bool = False
    product_id: Optional[int] = None
    language_abbr: str = "EN"


@dataclass
class VendorProfile:
    vendor_id: str
    vendor_name: str
    vendor_type: str  # "dedicated" | "tcg_seller" | "tcg_direct"
    base_shipping: float
    free_threshold: float
    tcg_free_threshold: float = DEFAULT_TCG_FREE_SHIP_THRESHOLD
    store_url: str = ""
    mass_entry_url: str = ""
    seller_key: str = ""
    seller_rating: Optional[float] = None
    seller_sales: str = ""
    direct_seller: bool = False
    gold_seller: bool = False
    offers: Dict[int, Offer] = field(default_factory=dict)
    mask: int = 0

    def calc_shipping(self, subtotal: float) -> float:
        if subtotal <= 0.0:
            return 0.0
        if self.vendor_type == "tcg_seller":
            if (
                self.base_shipping <= 1.99
                and self.tcg_free_threshold > 0
                and subtotal >= self.tcg_free_threshold - 1e-9
            ):
                return 0.0
            return round(self.base_shipping, 2)
        if self.free_threshold > 0 and subtotal >= self.free_threshold - 1e-9:
            return 0.0
        return round(self.base_shipping, 2)

    def effective_free_threshold(self) -> float:
        if self.vendor_type == "tcg_seller":
            if self.base_shipping <= 1.99 and self.tcg_free_threshold > 0:
                return self.tcg_free_threshold
            return 0.0
        return self.free_threshold


def _build_mass_entry_text(cards: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for c in cards:
        raw = str(c.get("cleanName") or c.get("name") or "").strip()
        clean = raw.split(" // ")[0].strip() if " // " in raw else raw
        if clean:
            lines.append(f"1 {clean}")
    return "\n".join(lines)


def _classify_strategy_type(vendors: List[VendorProfile]) -> str:
    if not vendors:
        return "none"
    types = {v.vendor_type for v in vendors}
    if types == {"dedicated"}:
        return "single_dedicated" if len(vendors) == 1 else "multi_dedicated"
    if types.issubset({"tcg_seller", "tcg_direct"}):
        return "tcgplayer_single" if len(vendors) == 1 else "tcgplayer_multi"
    return "hybrid_combo"


def _strategy_label(strategy_type: str) -> str:
    return {
        "single_dedicated": "Single Dedicated Store",
        "multi_dedicated": "Multi-Store Dedicated",
        "tcgplayer_single": "Single TCGplayer Store",
        "tcgplayer_multi": "Multi-Seller TCGplayer",
        "hybrid_combo": "Hybrid Combo (Dedicated + TCGplayer)",
    }.get(strategy_type, "Custom Plan")


class TagBuyoutOptimizer:
    """
    Finds the optimal way to buy out all active singles under a Watchlist tag
    across dedicated MTG retailers and live TCGplayer marketplace sellers.
    """

    def __init__(
        self,
        lot_provider: Optional[TCGplayerLotProvider] = None,
        deal_engine: Optional[Any] = None,
        scryfall_provider: Optional[Any] = None,
    ):
        self.lot_provider = lot_provider or TCGplayerLotProvider(scryfall_provider=scryfall_provider)
        self.deal_engine = deal_engine
        self.scryfall_provider = scryfall_provider or getattr(self.lot_provider, "scryfall_provider", None)

    @staticmethod
    def normalize_dedicated_config(
        overrides: Optional[Dict[str, Dict[str, Any]]] = None,
        include_dedicated_sites: bool = True,
    ) -> Dict[str, Dict[str, Any]]:
        cfg = copy.deepcopy(DEFAULT_STORE_SHIPPING)
        if not include_dedicated_sites:
            for store in cfg.values():
                store["enabled"] = False
            return cfg

        if isinstance(overrides, dict):
            for raw_name, raw_vals in overrides.items():
                if not isinstance(raw_vals, dict):
                    continue
                matched_name = next(
                    (s for s in DEDICATED_STORES if s.lower() == str(raw_name).strip().lower()),
                    None,
                )
                if not matched_name:
                    continue
                if "enabled" in raw_vals:
                    cfg[matched_name]["enabled"] = bool(raw_vals["enabled"])
                if "shipping" in raw_vals and raw_vals["shipping"] is not None:
                    try:
                        cfg[matched_name]["shipping"] = round(max(0.0, float(raw_vals["shipping"])), 2)
                    except (TypeError, ValueError):
                        pass
                if "free_threshold" in raw_vals and raw_vals["free_threshold"] is not None:
                    try:
                        cfg[matched_name]["free_threshold"] = round(max(0.0, float(raw_vals["free_threshold"])), 2)
                    except (TypeError, ValueError):
                        pass
        return cfg

    @staticmethod
    def _filter_tag_items(
        watchlist_items: List[Any],
        tag: str,
        exclude_owned: bool = False,
    ) -> Tuple[List[Any], int, int]:
        tag_clean = (tag or "").strip()
        tag_low = tag_clean.lower()
        is_untagged = tag_low == "__untagged__"

        target_items: List[Any] = []
        skipped_sealed = 0
        skipped_owned = 0

        for item in watchlist_items:
            if not getattr(item, "is_active", True):
                continue
            item_tag = (getattr(item, "tag", None) or "").strip()
            if is_untagged:
                if item_tag:
                    continue
            else:
                if item_tag.lower() != tag_low:
                    continue

            if bool(getattr(item, "is_sealed", False)):
                skipped_sealed += 1
                continue

            if exclude_owned and bool(getattr(item, "in_binder", False)):
                skipped_owned += 1
                continue

            if not (getattr(item, "name", None) or "").strip():
                continue

            target_items.append(item)

        return target_items, skipped_sealed, skipped_owned

    @staticmethod
    def _get_item_vendor_price(item: Any, store_name: str) -> Any:
        getter = getattr(item, "get_vendor_price", None)
        if callable(getter):
            return getter(store_name)
        for vp in getattr(item, "vendor_prices", []) or []:
            if (getattr(vp, "vendor_name", "") or "").strip().lower() == store_name.lower():
                return vp
        return None

    def _gather_dedicated_offers(
        self,
        target_items: List[Any],
        store_cfg: Dict[str, Dict[str, Any]],
        *,
        live_refresh: bool = False,
        persist_vendor_callback: Optional[Callable[[Any, str, Dict[str, Any]], None]] = None,
    ) -> Tuple[List[VendorProfile], Dict[str, Any]]:
        enabled_stores = [s for s in DEDICATED_STORES if store_cfg.get(s, {}).get("enabled", True)]
        if not enabled_stores:
            return [], {"mode": "disabled", "oldest_quote_at": None, "newest_quote_at": None, "missing_quotes": 0}

        vendors: Dict[str, VendorProfile] = {}
        for s_name in enabled_stores:
            sc = store_cfg[s_name]
            vendors[s_name] = VendorProfile(
                vendor_id=f"dedicated:{s_name}",
                vendor_name=s_name,
                vendor_type="dedicated",
                base_shipping=float(sc["shipping"]),
                free_threshold=float(sc["free_threshold"]),
                store_url=sc["store_url"],
                mass_entry_url=sc["mass_entry_url"],
            )

        oldest_dt = None
        newest_dt = None
        missing_quotes = 0
        pending_persist: List[Tuple[Any, str, Dict[str, Any]]] = []

        if live_refresh and self.deal_engine is not None:
            set_name_cache: Dict[str, Optional[str]] = {}

            def _resolve_set_name(item: Any) -> Optional[str]:
                if _is_specific_version_item(item):
                    sc = str(getattr(item, "set_code", "") or "").strip().upper()
                    if sc and sc not in set_name_cache:
                        try:
                            set_name_cache[sc] = (
                                self.scryfall_provider.get_set_name(sc)
                                if self.scryfall_provider
                                else None
                            )
                        except Exception:
                            set_name_cache[sc] = None
                    return set_name_cache.get(sc)
                return None

            def _query_one(slot_idx: int, item: Any, store_name: str) -> Tuple[int, str, Optional[Dict[str, Any]]]:
                name = getattr(item, "name", "")
                is_any = not _is_specific_version_item(item)
                sc = None if is_any else getattr(item, "set_code", None)
                cn = None if is_any else getattr(item, "collector_number", None)
                fin = getattr(item, "finish", None) or "nonfoil"
                sf_id = getattr(item, "scryfall_id", None)
                s_name = _resolve_set_name(item)

                try:
                    if store_name == "Card Kingdom":
                        res = self.deal_engine.cardkingdom_singles.search_card(
                            card_name=name,
                            scryfall_id=sf_id,
                            finish=fin,
                            is_any_version=is_any,
                            timeout=15.0,
                        )
                    elif store_name == "Star City Games":
                        res = self.deal_engine.starcitygames.search_card(
                            card_name=name,
                            set_name=s_name,
                            set_code=sc,
                            collector_number=cn,
                            finish=fin,
                            is_any_version=is_any,
                            fast_mode=True,
                            timeout=6.0,
                        )
                    elif store_name == "CoolStuffInc":
                        res = self.deal_engine.coolstuffinc.search_card(
                            card_name=name,
                            set_name=s_name,
                            set_code=sc,
                            collector_number=cn,
                            finish=fin,
                            is_any_version=is_any,
                            fast_mode=True,
                            timeout=6.0,
                        )
                    elif store_name == "Mighty Meeple":
                        res = self.deal_engine.mightymeeple.search_card(
                            card_name=name,
                            set_name=s_name,
                            set_code=sc,
                            collector_number=cn,
                            finish=fin,
                            fast_mode=True,
                            max_seconds=5.0,
                        )
                    elif store_name == "Get Some Game":
                        res = self.deal_engine.getsomegame.search_card(
                            card_name=name,
                            set_name=s_name,
                            set_code=sc,
                            collector_number=cn,
                            finish=fin,
                            is_any_version=is_any,
                            fast_mode=True,
                            timeout=6.0,
                        )
                    elif store_name == "Twist of Fate Games":
                        res = self.deal_engine.twistoffategames.search_card(
                            card_name=name,
                            set_name=s_name,
                            set_code=sc,
                            collector_number=cn,
                            finish=fin,
                            is_any_version=is_any,
                            fast_mode=True,
                            timeout=6.0,
                        )
                    elif store_name == "ManaPool":
                        res = self.deal_engine.manapool.search_card(
                            card_name=name,
                            scryfall_id=sf_id,
                            set_code=sc,
                            collector_number=cn,
                            finish=fin,
                            is_any_version=is_any,
                            timeout=15.0,
                        )
                    else:
                        res = None
                    return slot_idx, store_name, res
                except Exception as exc:
                    logger.debug("Live refresh error for %s at %s: %s", name, store_name, exc)
                    return slot_idx, store_name, None

            tasks = [
                (idx, item, s_name)
                for idx, item in enumerate(target_items)
                for s_name in enabled_stores
            ]
            with ThreadPoolExecutor(max_workers=6) as executor:
                futs = [executor.submit(_query_one, idx, it, s_name) for idx, it, s_name in tasks]
                for fut in as_completed(futs):
                    try:
                        slot_idx, s_name, res = fut.result()
                    except Exception:
                        continue
                    item = target_items[slot_idx]
                    if isinstance(res, dict) and res.get("vendor_name"):
                        pending_persist.append((item, s_name, res))
                        if res.get("in_stock") and float(res.get("price") or 0.0) > 0:
                            price = round(float(res["price"]), 2)
                            vendors[s_name].offers[slot_idx] = Offer(
                                slot_idx=slot_idx,
                                price=price,
                                condition=str(res.get("condition") or "NM"),
                                printing="Foil" if (getattr(item, "finish", "") or "").lower() in ("foil", "etched") else "Normal",
                                product_name=getattr(item, "name", ""),
                                set_name=str(res.get("edition") or ""),
                                buy_url=str(res.get("product_url") or res.get("search_url") or store_cfg[s_name]["store_url"]),
                                store_search_url=str(res.get("search_url") or store_cfg[s_name]["store_url"]),
                            )
            if persist_vendor_callback is not None:
                for item, s_name, res in pending_persist:
                    try:
                        persist_vendor_callback(item, s_name, res)
                    except Exception as cb_err:
                        logger.debug("Persist vendor callback error for %s: %s", s_name, cb_err)
        else:
            for slot_idx, item in enumerate(target_items):
                for s_name in enabled_stores:
                    vp = self._get_item_vendor_price(item, s_name)
                    if vp is None:
                        missing_quotes += 1
                        continue
                    lc = getattr(vp, "last_checked", None)
                    if lc is not None:
                        if oldest_dt is None or lc < oldest_dt:
                            oldest_dt = lc
                        if newest_dt is None or lc > newest_dt:
                            newest_dt = lc
                    if getattr(vp, "in_stock", False) and float(getattr(vp, "price", 0.0) or 0.0) > 0:
                        price = round(float(vp.price), 2)
                        vendors[s_name].offers[slot_idx] = Offer(
                            slot_idx=slot_idx,
                            price=price,
                            condition=str(getattr(vp, "condition", None) or "NM"),
                            printing="Foil" if (getattr(item, "finish", "") or "").lower() in ("foil", "etched") else "Normal",
                            product_name=getattr(item, "name", ""),
                            buy_url=str(getattr(vp, "product_url", None) or getattr(vp, "search_url", None) or store_cfg[s_name]["store_url"]),
                            store_search_url=str(getattr(vp, "search_url", None) or store_cfg[s_name]["store_url"]),
                        )

        for v in vendors.values():
            mask = 0
            for s_idx in v.offers:
                mask |= (1 << s_idx)
            v.mask = mask

        meta = {
            "mode": "live" if (live_refresh and self.deal_engine is not None) else "cached",
            "oldest_quote_at": oldest_dt.isoformat() if oldest_dt else None,
            "newest_quote_at": newest_dt.isoformat() if newest_dt else None,
            "missing_quotes": missing_quotes,
        }
        return list(vendors.values()), meta

    def _is_within_guardrail(
        self,
        price: float,
        market_price: Optional[float],
        target_price: Optional[float],
        tolerance_mode: str,
        baseline_market: Optional[float],
    ) -> bool:
        if price <= 0:
            return False
        if tolerance_mode == "no_cap":
            return True

        eff_mkt = market_price
        if baseline_market and baseline_market > 0:
            if eff_mkt and eff_mkt > 0:
                if eff_mkt > baseline_market * 1.5:
                    eff_mkt = baseline_market
            else:
                eff_mkt = baseline_market

        if target_price and target_price > 0 and price <= target_price:
            return True

        if tolerance_mode == "smart_50":
            if not eff_mkt or eff_mkt <= 0:
                return True
            ceiling = max(round(eff_mkt * 1.50, 2), round(eff_mkt + 0.50, 2))
            return price <= ceiling

        qualifies, _, _ = self.lot_provider.evaluate_listing_decent_price(
            listing_price=price,
            market_price=market_price,
            target_price=target_price,
            tolerance_mode=tolerance_mode,
            baseline_cheapest_market=baseline_market,
        )
        return qualifies

    def _gather_tcgplayer_offers(
        self,
        target_items: List[Any],
        *,
        include_tcgplayer: bool = True,
        include_tcg_direct: bool = True,
        tcg_direct_shipping: float = 5.00,
        tcg_direct_free_threshold: float = 50.00,
        tcg_free_ship_threshold: float = 5.00,
        allow_mp: bool = False,
        english_only: bool = True,
        price_tolerance_mode: str = "smart_50",
        max_tcg_sellers: int = 20,
        saved_seller_keys: Optional[List[str]] = None,
    ) -> Tuple[List[VendorProfile], Dict[str, Any]]:
        if not include_tcgplayer and not include_tcg_direct:
            return [], {"sellers_discovered": 0, "sellers_deep_checked": 0}

        deadline = time.monotonic() + 28.0
        version_specs = self.lot_provider._resolve_specific_version_specs(target_items)

        slot_by_key: Dict[str, int] = {}
        any_slots_by_norm: Dict[str, List[int]] = {}
        query_card_names: List[str] = []
        seen_query_names: Set[str] = set()
        specific_pids: List[int] = []
        seen_pids: Set[int] = set()

        for idx, item in enumerate(target_items):
            sk = _item_slot_key(item)
            slot_by_key[sk] = idx
            spec = version_specs.get(sk)
            nm = getattr(item, "name", "")
            if spec:
                pids = spec.get("product_ids") or set()
                for pid in pids:
                    if pid is not None and pid not in seen_pids:
                        seen_pids.add(pid)
                        specific_pids.append(pid)
                if not pids:
                    q_nm = spec.get("flavor_name") or nm
                    if q_nm and q_nm not in seen_query_names:
                        seen_query_names.add(q_nm)
                        query_card_names.append(q_nm)
            else:
                norm = card_identity_key(nm)
                if norm:
                    any_slots_by_norm.setdefault(norm, []).append(idx)
                if nm and nm not in seen_query_names:
                    seen_query_names.add(nm)
                    query_card_names.append(nm)

        term_filter: Dict[str, Any] = {"sellerStatus": "Live", "channelId": 0}
        if english_only:
            term_filter["language"] = ["English"]

        seller_meta: Dict[str, Dict[str, Any]] = {}
        raw_key_by_norm: Dict[str, str] = {}
        for saved_k in saved_seller_keys or []:
            raw_sk = str(saved_k or "").strip()
            if raw_sk:
                raw_key_by_norm.setdefault(raw_sk.lower(), raw_sk)
        seller_sub_thresh_shipping: Dict[str, List[float]] = {}
        seller_pos_shipping: Dict[str, List[float]] = {}
        # (vendor_key_lower, slot_idx) -> Offer
        qualifying_offers: Dict[Tuple[str, int], Offer] = {}
        fallback_offers: Dict[Tuple[str, int], Offer] = {}
        direct_qualifying: Dict[int, Offer] = {}
        direct_fallback: Dict[int, Offer] = {}
        # Track printings per slot sorted by Python lowest price for Stage A.2
        slot_printings: Dict[int, Dict[int, Tuple[float, Dict[str, Any]]]] = {}
        slot_matched_sellers: Dict[int, Set[str]] = {i: set() for i in range(len(target_items))}

        def _match_product_to_slots(prod: Dict[str, Any]) -> List[int]:
            matched: List[int] = []
            for sk, spec in version_specs.items():
                if _product_matches_specific_version(prod, spec):
                    matched.append(slot_by_key[sk])

            if not is_reskin_tcg_product(prod):
                prod_name = prod.get("productName", "")
                norm_name = card_identity_key(prod_name)
                if norm_name and norm_name in any_slots_by_norm:
                    matched.extend(any_slots_by_norm[norm_name])
                else:
                    paren = extract_parenthetical_alias(prod_name)
                    paren_key = card_identity_key(paren) if paren else ""
                    if paren_key and paren_key in any_slots_by_norm:
                        matched.extend(any_slots_by_norm[paren_key])
                    else:
                        for cand_k in (norm_name, paren_key):
                            if not cand_k:
                                continue
                            alias = UNIVERSES_WITHIN_ALIASES.get(cand_k)
                            alias_k = card_identity_key(alias) if alias else ""
                            if alias_k and alias_k in any_slots_by_norm:
                                matched.extend(any_slots_by_norm[alias_k])
                                break
            return list(dict.fromkeys(matched))

        def _ingest_listings(prod: Dict[str, Any], listings: List[Dict[str, Any]], matched_slots: List[int]) -> None:
            p_id_int = _safe_int_pid(prod.get("productId"))
            p_name = str(prod.get("productName") or "").strip()
            s_name = str(prod.get("setName") or "").strip()
            prod_mkt = prod.get("marketPrice")
            try:
                prod_mkt_f = float(prod_mkt) if prod_mkt is not None else None
            except (TypeError, ValueError):
                prod_mkt_f = None

            prod_low = prod.get("lowestPrice")
            try:
                prod_low_f = float(prod_low) if prod_low is not None and float(prod_low) > 0 else None
            except (TypeError, ValueError):
                prod_low_f = None

            stripped = strip_variant_suffixes(p_name, strip_all_parens=True) or p_name
            clean_name = stripped.split(" // ")[0].strip()

            for slot_idx in matched_slots:
                item = target_items[slot_idx]
                sk = _item_slot_key(item)
                spec = version_specs.get(sk)
                is_specific = bool(spec)
                desired_finish = spec["finish"] if spec else _normalize_finish(item)
                t_price = getattr(item, "target_price", None)
                baseline_mkt = None if is_specific else (
                    getattr(item, "lowest_in_stock_price", None) or getattr(item, "market_price", None)
                )
                eval_mkt = (prod_mkt_f or getattr(item, "market_price", None)) if is_specific else prod_mkt_f

                if p_id_int is not None:
                    # Estimate lowest price for sorting printings in Python
                    eff_low = prod_low_f
                    if eff_low is None and listings:
                        pos_p = []
                        for _l in listings:
                            try:
                                _pv = float(_l.get("price") or 0.0)
                                if _pv > 0:
                                    pos_p.append(_pv)
                            except (TypeError, ValueError):
                                pass
                        if pos_p:
                            eff_low = min(pos_p)
                    if eff_low is not None or listings:
                        rank_p = eff_low if eff_low is not None else 999999.0
                        pm = slot_printings.setdefault(slot_idx, {})
                        prev_p = pm.get(p_id_int)
                        if prev_p is None or rank_p < prev_p[0]:
                            pm[p_id_int] = (rank_p, prod)

                for lst in listings:
                    raw_s_key = str(lst.get("sellerKey") or "").strip()
                    if not raw_s_key:
                        continue
                    s_key = raw_s_key.lower()
                    raw_key_by_norm[s_key] = raw_s_key

                    if english_only:
                        lang = lst.get("language", "English") or "English"
                        lang_abbr = (lst.get("languageAbbreviation") or "EN").upper()
                        if str(lang).strip().lower() != "english" or lang_abbr != "EN":
                            continue
                    cond = str(lst.get("condition") or "Near Mint")
                    if not allow_mp and cond in ("Moderately Played", "Heavily Played", "Damaged"):
                        continue
                    if is_specific or desired_finish in ("foil", "etched"):
                        if not _listing_matches_finish(lst, prod, desired_finish):
                            continue
                    try:
                        price = round(float(lst.get("price") or 0.0), 2)
                    except (TypeError, ValueError):
                        continue
                    if price <= 0:
                        continue

                    raw_ship_val = lst.get("shippingPrice")
                    if raw_ship_val is None:
                        raw_ship_val = lst.get("sellerShippingPrice")
                    ship_float: Optional[float] = None
                    if raw_ship_val is not None:
                        try:
                            ship_float = round(max(0.0, float(raw_ship_val)), 2)
                        except (TypeError, ValueError):
                            ship_float = None

                    if s_key not in seller_meta:
                        seller_meta[s_key] = {
                            "sellerKey": s_key,
                            "rawSellerKey": raw_s_key,
                            "sellerName": str(lst.get("sellerName") or f"Seller {raw_s_key}").strip(),
                            "sellerRating": lst.get("sellerRating"),
                            "sellerSales": str(lst.get("sellerSales") or "").strip(),
                            "directSeller": bool(lst.get("directSeller")),
                            "goldSeller": bool(lst.get("goldSeller")),
                        }
                    else:
                        seller_meta[s_key]["rawSellerKey"] = raw_s_key

                    # Avoid $0.00 shipping illusion from missing fields or >=$5 free-ship cards
                    if ship_float is not None:
                        if price < tcg_free_ship_threshold:
                            seller_sub_thresh_shipping.setdefault(s_key, []).append(ship_float)
                        if ship_float > 0.0:
                            seller_pos_shipping.setdefault(s_key, []).append(ship_float)

                    direct_inv = lst.get("directInventory")
                    is_direct = (
                        (direct_inv is not None and int(direct_inv or 0) > 0)
                        or (direct_inv is None and bool(lst.get("directSeller")))
                    )

                    qualifies = self._is_within_guardrail(
                        price=price,
                        market_price=eval_mkt,
                        target_price=t_price,
                        tolerance_mode=price_tolerance_mode,
                        baseline_market=baseline_mkt,
                    )

                    offer = Offer(
                        slot_idx=slot_idx,
                        price=price,
                        condition=cond,
                        printing=str(lst.get("printing") or "Normal"),
                        product_name=p_name or getattr(item, "name", ""),
                        set_name=s_name,
                        buy_url=f"https://www.tcgplayer.com/product/{p_id_int}?seller={raw_s_key}&page=1" if p_id_int else f"https://www.tcgplayer.com/search/magic/product?seller={raw_s_key}&q={urllib.parse.quote_plus(clean_name)}&view=grid",
                        store_search_url=f"https://www.tcgplayer.com/search/magic/product?seller={raw_s_key}&q={urllib.parse.quote_plus(clean_name)}&view=grid",
                        shipping_price=ship_float if ship_float is not None else 0.0,
                        is_direct_eligible=is_direct,
                        price_warning=not qualifies,
                        product_id=p_id_int,
                    )

                    if include_tcgplayer:
                        pair = (s_key, slot_idx)
                        target_dict = qualifying_offers if qualifies else fallback_offers
                        prev = target_dict.get(pair)
                        if prev is None or offer.price < prev.price:
                            target_dict[pair] = offer
                        if qualifies:
                            slot_matched_sellers[slot_idx].add(s_key)

                    if include_tcg_direct and is_direct:
                        d_dict = direct_qualifying if qualifies else direct_fallback
                        prev_d = d_dict.get(slot_idx)
                        if prev_d is None or offer.price < prev_d.price:
                            d_offer = copy.copy(offer)
                            d_offer.buy_url = f"https://www.tcgplayer.com/product/{p_id_int}?Direct=true&page=1" if p_id_int else "https://www.tcgplayer.com"
                            d_dict[slot_idx] = d_offer

        # Stage A: Small-batch / per-card concurrent search so popular cards don't truncate others
        def _search_batch(search_term: Dict[str, Any], size: int = 25, max_pages: int = 1) -> List[Dict[str, Any]]:
            found: List[Dict[str, Any]] = []
            for page_idx in range(max_pages):
                if time.monotonic() >= deadline - 4.0:
                    break
                offset = page_idx * size
                payload = {
                    "algorithm": "sales_dismax",
                    "from": offset,
                    "size": size,
                    "filters": {"term": search_term, "range": {}, "match": {}},
                    "listingSearch": {
                        "context": {"cart": {}},
                        "filters": {
                            "term": term_filter,
                            "range": {"quantity": {"gte": 1}},
                            "exclude": {"channelExclusion": 0},
                        },
                    },
                    "context": {"cart": {}, "shippingCountry": "US"},
                    "settings": {"useFuzzySearch": False, "didYouMean": {}},
                    "sort": {"field": "price", "order": "asc"},
                }
                data = self.lot_provider._post_json(TCG_MP_SEARCH_URL, payload)
                if not data or not data.get("results"):
                    break
                res0 = data["results"][0]
                page_prods = res0.get("results", []) or []
                found.extend(page_prods)
                total_res = int(res0.get("totalResults") or 0)
                if len(page_prods) < size or (offset + len(page_prods)) >= total_res:
                    break
            return found

        stage_a_tasks: List[Tuple[Dict[str, Any], int, int]] = []
        if len(query_card_names) <= 35:
            for nm in query_card_names:
                terms = list(dict.fromkeys(
                    tcg_product_name_variants(nm, include_treatments=True, extra_aliases=UNIVERSES_WITHIN_ALIASES)
                ))
                if terms:
                    stage_a_tasks.append(({"productLineName": ["magic"], "productTypeName": ["Cards"], "productName": terms}, 25, 1))
        else:
            for i in range(0, len(query_card_names), 3):
                chunk = query_card_names[i : i + 3]
                terms = []
                seen_t: Set[str] = set()
                for nm in chunk:
                    for t in tcg_product_name_variants(nm, include_treatments=True, extra_aliases=UNIVERSES_WITHIN_ALIASES):
                        if t not in seen_t:
                            seen_t.add(t)
                            terms.append(t)
                if terms:
                    stage_a_tasks.append(({"productLineName": ["magic"], "productTypeName": ["Cards"], "productName": terms}, 50, 2))

        for i in range(0, len(specific_pids), 25):
            pid_chunk = specific_pids[i : i + 25]
            if pid_chunk:
                stage_a_tasks.append(({"productLineName": ["magic"], "productTypeName": ["Cards"], "productId": pid_chunk}, 50, 2))

        if stage_a_tasks:
            with ThreadPoolExecutor(max_workers=6) as executor:
                futs = [executor.submit(_search_batch, term, sz, mp) for term, sz, mp in stage_a_tasks]
                for fut in as_completed(futs):
                    try:
                        prods = fut.result()
                    except Exception:
                        continue
                    for prod in prods:
                        slots = _match_product_to_slots(prod)
                        if slots:
                            _ingest_listings(prod, prod.get("listings") or [], slots)

        # Stage A.2: Fetch up to 50 live listings per card on cheapest in-stock printing(s)
        # to surface real mega-store consolidators (not just the top 3 preview listings).
        slot_order = sorted(
            range(len(target_items)),
            key=lambda s_idx: (len(slot_matched_sellers.get(s_idx, set())), -(float(getattr(target_items[s_idx], "market_price", 0.0) or 0.0))),
        )
        deep_pid_tasks: List[Tuple[int, Dict[str, Any], List[int]]] = []
        seen_deep_pids: Dict[int, List[int]] = {}
        for s_idx in slot_order[:30]:
            pm = slot_printings.get(s_idx) or {}
            if not pm:
                continue
            sorted_pr = sorted(pm.items(), key=lambda kv: kv[1][0])
            for pid, (_, prod_obj) in sorted_pr[:2]:
                if pid in seen_deep_pids:
                    if s_idx not in seen_deep_pids[pid]:
                        seen_deep_pids[pid].append(s_idx)
                else:
                    seen_deep_pids[pid] = [s_idx]
                    deep_pid_tasks.append((pid, prod_obj, seen_deep_pids[pid]))

        if deep_pid_tasks and time.monotonic() < deadline - 5.0:
            def _fetch_prod_listings(pid: int) -> Tuple[int, List[Dict[str, Any]]]:
                if time.monotonic() >= deadline - 4.0:
                    return pid, []
                l_payload = {
                    "filters": {
                        "term": term_filter,
                        "range": {"quantity": {"gte": 1}},
                        "exclude": {"channelExclusion": 0},
                    },
                    "context": {"cart": {}, "shippingCountry": "US"},
                    "sort": {"field": "price", "order": "asc"},
                    "size": 50,
                    "from": 0,
                }
                pdata = self.lot_provider._post_json(TCG_PRODUCT_LISTINGS_URL.format(product_id=pid), l_payload)
                res_list = ((pdata or {}).get("results") or [{}])[0].get("results", []) if pdata and pdata.get("results") else []
                return pid, res_list

            with ThreadPoolExecutor(max_workers=6) as executor:
                futs = {executor.submit(_fetch_prod_listings, pid): (prod_obj, slots) for pid, prod_obj, slots in deep_pid_tasks[:40]}
                for fut in as_completed(futs):
                    prod_obj, slots = futs[fut]
                    try:
                        pid, lsts = fut.result()
                    except Exception:
                        continue
                    if lsts:
                        _ingest_listings(prod_obj, lsts, slots)

        # Stage B: Deep inventory cross-check on top consolidator sellers (exact-case sellerKey!)
        sellers_deep_checked = 0
        if include_tcgplayer and (seller_meta or saved_seller_keys) and time.monotonic() < deadline - 2.0:
            saved_norm = {str(k or "").strip().lower() for k in (saved_seller_keys or []) if str(k or "").strip()}
            seller_scores: Dict[str, float] = {}
            all_cand_keys = set(seller_meta.keys()) | saved_norm
            for s_key in all_cand_keys:
                s_meta = seller_meta.get(s_key, {})
                covered_slots = [sl for (sk_pair, sl) in qualifying_offers if sk_pair == s_key]
                rare_bonus = sum(1.5 for sl in covered_slots if len(slot_matched_sellers.get(sl, set())) <= 4)
                sales_bonus = _seller_sales_bonus(s_meta.get("sellerSales", ""))
                direct_bonus = 2.0 if s_meta.get("directSeller") else 0.0
                saved_bonus = 3.0 if s_key in saved_norm else 0.0
                seller_scores[s_key] = len(covered_slots) * 5.0 + rare_bonus + sales_bonus + direct_bonus + saved_bonus

            ranked_norm_keys = [
                k for k, _ in sorted(seller_scores.items(), key=lambda kv: kv[1], reverse=True)
            ][: max(1, min(35, int(max_tcg_sellers)))]

            def _deep_scan_seller(s_key_norm: str) -> Tuple[str, List[Dict[str, Any]]]:
                if time.monotonic() >= deadline:
                    return s_key_norm, []
                # CRITICAL: TCGplayer sellerKey filter is case-sensitive!
                raw_sk = (
                    (seller_meta.get(s_key_norm) or {}).get("rawSellerKey")
                    or raw_key_by_norm.get(s_key_norm)
                    or s_key_norm
                )
                prods = self.lot_provider._query_seller_watchlist_inventory(
                    seller_key=raw_sk,
                    all_card_names=query_card_names,
                    english_only=english_only,
                    specific_product_ids=specific_pids or None,
                )
                return s_key_norm, prods or []

            with ThreadPoolExecutor(max_workers=5) as executor:
                futs = [executor.submit(_deep_scan_seller, sk) for sk in ranked_norm_keys]
                for fut in as_completed(futs):
                    try:
                        s_key_norm, prods = fut.result()
                    except Exception:
                        continue
                    if prods:
                        sellers_deep_checked += 1
                    for prod in prods:
                        slots = _match_product_to_slots(prod)
                        if slots:
                            _ingest_listings(prod, prod.get("listings") or [], slots)

        # Promote fallback offers ONLY for slots that have zero qualifying offers
        for s_idx in range(len(target_items)):
            has_qual = any(sl == s_idx for (_, sl) in qualifying_offers)
            if not has_qual:
                for (sk, sl), off in list(fallback_offers.items()):
                    if sl == s_idx:
                        qualifying_offers[(sk, sl)] = off
            if include_tcg_direct and s_idx not in direct_qualifying and s_idx in direct_fallback:
                direct_qualifying[s_idx] = direct_fallback[s_idx]

        # Build VendorProfile objects
        tcg_vendors: List[VendorProfile] = []
        if include_tcgplayer:
            by_seller: Dict[str, Dict[int, Offer]] = {}
            for (s_key, s_idx), off in qualifying_offers.items():
                by_seller.setdefault(s_key, {})[s_idx] = off

            for s_key, offers_map in by_seller.items():
                if not offers_map:
                    continue
                s_meta = seller_meta.get(s_key, {})
                raw_sk = s_meta.get("rawSellerKey") or raw_key_by_norm.get(s_key) or s_key
                sub_samples = seller_sub_thresh_shipping.get(s_key, [])
                pos_samples = seller_pos_shipping.get(s_key, [])
                if sub_samples:
                    base_ship = min(sub_samples)
                elif pos_samples:
                    base_ship = min(pos_samples)
                else:
                    base_ship = 1.31  # Standard TCGplayer PWE fallback (avoid false $0.00 illusion)
                if base_ship >= 15.0:
                    base_ship = 1.31 if s_meta.get("directSeller") else 4.99
                mask = 0
                for s_idx in offers_map:
                    mask |= (1 << s_idx)
                tcg_vendors.append(
                    VendorProfile(
                        vendor_id=f"tcg:{s_key}",
                        vendor_name=s_meta.get("sellerName") or f"Seller {raw_sk}",
                        vendor_type="tcg_seller",
                        base_shipping=round(base_ship, 2),
                        free_threshold=0.0,
                        tcg_free_threshold=round(max(0.0, float(tcg_free_ship_threshold)), 2),
                        store_url=f"https://www.tcgplayer.com/search/magic/product?seller={raw_sk}&view=grid",
                        mass_entry_url="https://www.tcgplayer.com/massentry",
                        seller_key=raw_sk,
                        seller_rating=s_meta.get("sellerRating"),
                        seller_sales=s_meta.get("sellerSales") or "",
                        direct_seller=bool(s_meta.get("directSeller")),
                        gold_seller=bool(s_meta.get("goldSeller")),
                        offers=offers_map,
                        mask=mask,
                    )
                )

        if include_tcg_direct and direct_qualifying:
            d_mask = 0
            for s_idx in direct_qualifying:
                d_mask |= (1 << s_idx)
            tcg_vendors.append(
                VendorProfile(
                    vendor_id=TCG_DIRECT_VENDOR_ID,
                    vendor_name="TCGplayer Direct",
                    vendor_type="tcg_direct",
                    base_shipping=round(max(0.0, float(tcg_direct_shipping)), 2),
                    free_threshold=round(max(0.0, float(tcg_direct_free_threshold)), 2),
                    store_url="https://www.tcgplayer.com",
                    mass_entry_url="https://www.tcgplayer.com/massentry",
                    direct_seller=True,
                    offers=direct_qualifying,
                    mask=d_mask,
                )
            )

        return tcg_vendors, {
            "sellers_discovered": len(seller_meta),
            "sellers_deep_checked": sellers_deep_checked,
        }

    @staticmethod
    def _prune_dominated_vendors(pool: List[VendorProfile]) -> List[VendorProfile]:
        """Keeps all multi-card vendors and at most top 2 cheapest single-card-only vendors per slot."""
        multi: List[VendorProfile] = []
        singles_by_slot: Dict[int, List[VendorProfile]] = {}
        for v in pool:
            if len(v.offers) > 1:
                multi.append(v)
            elif len(v.offers) == 1:
                s_idx = next(iter(v.offers))
                singles_by_slot.setdefault(s_idx, []).append(v)

        kept_singles: List[VendorProfile] = []
        for s_idx, v_list in singles_by_slot.items():
            v_list.sort(key=lambda v: (v.offers[s_idx].price + v.calc_shipping(v.offers[s_idx].price), v.offers[s_idx].price))
            kept_singles.extend(v_list[:2])
        return multi + kept_singles

    @staticmethod
    def _evaluate_subset(
        vendor_indices: List[int],
        pool: List[VendorProfile],
        coverable_slots: List[int],
    ) -> Optional[Dict[str, Any]]:
        if not vendor_indices or not coverable_slots:
            return None

        open_set = list(dict.fromkeys(vendor_indices))
        assignment: Dict[int, int] = {}

        # Initial cheapest-card assignment within open_set
        for s_idx in coverable_slots:
            best_vi = None
            best_p = float("inf")
            for vi in open_set:
                off = pool[vi].offers.get(s_idx)
                if off is not None and off.price < best_p:
                    best_p = off.price
                    best_vi = vi
            if best_vi is None:
                return None
            assignment[s_idx] = best_vi

        def _compute_totals(assign: Dict[int, int]) -> Tuple[float, Dict[int, float]]:
            subs: Dict[int, float] = {}
            for s_idx, vi in assign.items():
                subs[vi] = subs.get(vi, 0.0) + pool[vi].offers[s_idx].price
            total_cards = sum(subs.values())
            total_ship = sum(pool[vi].calc_shipping(sub) for vi, sub in subs.items() if sub > 0)
            return round(total_cards + total_ship, 2), subs

        current_total, current_subs = _compute_totals(assignment)

        # Threshold-unlock pass: try shifting cards into a vendor just below free shipping
        improved = True
        while improved:
            improved = False
            for vi in list(current_subs.keys()):
                sub_v = current_subs.get(vi, 0.0)
                if sub_v <= 0:
                    continue
                v = pool[vi]
                ship_v = v.calc_shipping(sub_v)
                thresh = v.effective_free_threshold()
                if ship_v <= 0.0 or thresh <= 0.0 or sub_v >= thresh:
                    continue

                needed = thresh - sub_v
                # Candidate cards currently assigned to other vendors that v also carries
                candidates: List[Tuple[float, int, float]] = []
                for s_idx, donor_vi in assignment.items():
                    if donor_vi == vi:
                        continue
                    off_v = v.offers.get(s_idx)
                    if off_v is None:
                        continue
                    off_donor = pool[donor_vi].offers[s_idx]
                    delta = off_v.price - off_donor.price
                    candidates.append((delta / max(0.01, off_v.price), s_idx, off_v.price))

                candidates.sort(key=lambda x: x[0])
                test_assign = dict(assignment)
                added = 0.0
                for _, s_idx, p_v in candidates:
                    test_assign[s_idx] = vi
                    added += p_v
                    if added >= needed - 1e-9:
                        new_total, new_subs = _compute_totals(test_assign)
                        if new_total < current_total - 1e-9:
                            assignment = test_assign
                            current_total = new_total
                            current_subs = new_subs
                            improved = True
                        break

        # Drop any empty or redundant vendors
        used_vendors = sorted({vi for vi in assignment.values()})
        changed = True
        while changed and len(used_vendors) > 1:
            changed = False
            for vi_drop in list(used_vendors):
                rem = [vi for vi in used_vendors if vi != vi_drop]
                # Check if rem still covers all slots
                if all(any(s_idx in pool[vi].offers for vi in rem) for s_idx in coverable_slots):
                    cand_res = TagBuyoutOptimizer._evaluate_subset_simple(rem, pool, coverable_slots)
                    if cand_res is not None and cand_res["landed_total"] < current_total - 1e-9:
                        return cand_res

        return {
            "landed_total": current_total,
            "package_count": len(used_vendors),
            "vendor_indices": used_vendors,
            "assignment": assignment,
            "subtotals": {vi: round(current_subs[vi], 2) for vi in used_vendors},
        }

    @staticmethod
    def _evaluate_subset_simple(
        vendor_indices: List[int],
        pool: List[VendorProfile],
        coverable_slots: List[int],
    ) -> Optional[Dict[str, Any]]:
        assignment: Dict[int, int] = {}
        subs: Dict[int, float] = {}
        for s_idx in coverable_slots:
            best_vi = None
            best_p = float("inf")
            for vi in vendor_indices:
                off = pool[vi].offers.get(s_idx)
                if off is not None and off.price < best_p:
                    best_p = off.price
                    best_vi = vi
            if best_vi is None:
                return None
            assignment[s_idx] = best_vi
            subs[best_vi] = subs.get(best_vi, 0.0) + best_p

        used = sorted(subs.keys())
        total_cards = sum(subs.values())
        total_ship = sum(pool[vi].calc_shipping(subs[vi]) for vi in used)
        return {
            "landed_total": round(total_cards + total_ship, 2),
            "package_count": len(used),
            "vendor_indices": used,
            "assignment": assignment,
            "subtotals": {vi: round(subs[vi], 2) for vi in used},
        }

    def _solve_pool(
        self,
        pool: List[VendorProfile],
        total_slot_count: int,
        *,
        max_packages: Optional[int] = None,
        forced_vendor_indices: Optional[List[int]] = None,
        package_penalty: float = 0.0,
    ) -> Dict[str, Any]:
        """
        Solves for the lowest effective-cost vendor subset covering as many cards as possible
        (up to all coverable slots, or max coverage within max_packages), where each extra
        package beyond the first incurs `package_penalty` to prevent penny-chasing 1-card splits.
        `best_by_k[k]` always records the strictly lowest real `landed_total` at package count k.
        """
        if not pool or total_slot_count <= 0:
            return {"best": None, "absolute_cheapest": None, "fewest_packages": None, "best_by_k": {}, "coverable_count": 0}

        pruned_pool = self._prune_dominated_vendors(pool) if not forced_vendor_indices else list(pool)
        n_v = len(pruned_pool)
        all_coverable_mask = 0
        for v in pruned_pool:
            all_coverable_mask |= v.mask
        if all_coverable_mask == 0:
            return {"best": None, "absolute_cheapest": None, "fewest_packages": None, "best_by_k": {}, "coverable_count": 0}

        coverable_slots = [i for i in range(total_slot_count) if (all_coverable_mask >> i) & 1]
        best_by_k: Dict[int, Dict[str, Any]] = {}
        forced = list(forced_vendor_indices or [])

        def _score(res: Dict[str, Any]) -> Tuple[float, int, float]:
            eff = round(res["landed_total"] + package_penalty * max(0, res["package_count"] - 1), 4)
            return (eff, res["package_count"], res["landed_total"])

        def _record(res: Optional[Dict[str, Any]]) -> None:
            if not res:
                return
            k = res["package_count"]
            if max_packages is not None and k > max_packages:
                return
            prev = best_by_k.get(k)
            if prev is None or (len(res["assignment"]), -res["landed_total"]) > (len(prev["assignment"]), -prev["landed_total"]):
                best_by_k[k] = res

        # Pass A: Exact 1-vendor and 2-vendor search
        if not forced:
            for i in range(n_v):
                if pruned_pool[i].mask == all_coverable_mask:
                    _record(self._evaluate_subset([i], pruned_pool, coverable_slots))

            if max_packages is None or max_packages >= 2:
                for i in range(n_v):
                    mi = pruned_pool[i].mask
                    for j in range(i + 1, n_v):
                        if (mi | pruned_pool[j].mask) == all_coverable_mask:
                            _record(self._evaluate_subset([i, j], pruned_pool, coverable_slots))

        # Pass B: Multi-start greedy set cover + minimum-package set cover + local search
        def _greedy_complete(seed_indices: List[int]) -> Optional[List[int]]:
            chosen = list(dict.fromkeys(seed_indices))
            covered = 0
            for vi in chosen:
                covered |= pruned_pool[vi].mask

            while covered != all_coverable_mask:
                if max_packages is not None and len(chosen) >= max_packages:
                    break
                best_vi = None
                best_ratio = float("inf")
                for vi in range(n_v):
                    if vi in chosen:
                        continue
                    new_mask = pruned_pool[vi].mask & ~covered
                    if new_mask == 0:
                        continue
                    new_slots = [s for s in coverable_slots if (new_mask >> s) & 1]
                    card_sum = sum(pruned_pool[vi].offers[s].price for s in new_slots)
                    ship = pruned_pool[vi].calc_shipping(card_sum)
                    ratio = (card_sum + ship + package_penalty) / len(new_slots)
                    if ratio < best_ratio:
                        best_ratio = ratio
                        best_vi = vi
                if best_vi is None:
                    break
                chosen.append(best_vi)
                covered |= pruned_pool[best_vi].mask
            return chosen

        def _min_cover_seed(seed_indices: List[int]) -> List[int]:
            """Greedy max-coverage set cover to discover true minimum package count."""
            chosen = list(dict.fromkeys(seed_indices))
            covered = 0
            for vi in chosen:
                covered |= pruned_pool[vi].mask

            while covered != all_coverable_mask:
                if max_packages is not None and len(chosen) >= max_packages:
                    break
                best_vi = None
                best_key: Optional[Tuple[int, float]] = None
                for vi in range(n_v):
                    if vi in chosen:
                        continue
                    new_mask = pruned_pool[vi].mask & ~covered
                    if new_mask == 0:
                        continue
                    new_slots = [s for s in coverable_slots if (new_mask >> s) & 1]
                    card_sum = sum(pruned_pool[vi].offers[s].price for s in new_slots)
                    ship = pruned_pool[vi].calc_shipping(card_sum)
                    key = (-len(new_slots), (card_sum + ship) / len(new_slots))
                    if best_key is None or key < best_key:
                        best_key = key
                        best_vi = vi
                if best_vi is None:
                    break
                chosen.append(best_vi)
                covered |= pruned_pool[best_vi].mask
            return chosen

        def _reduce_packages(initial_indices: List[int], target_slots: List[int]) -> Optional[Dict[str, Any]]:
            """Aggressively shrinks package count via DROP and 2-TO-1 MERGE regardless of small price deltas."""
            cur_vs = list(dict.fromkeys(initial_indices))
            t_mask = 0
            for s in target_slots:
                t_mask |= (1 << s)
            changed = True
            while changed and len(cur_vs) > 1:
                changed = False
                for vi_drop in list(cur_vs):
                    if vi_drop in forced:
                        continue
                    rem = [vi for vi in cur_vs if vi != vi_drop]
                    rmask = 0
                    for vi in rem:
                        rmask |= pruned_pool[vi].mask
                    if (rmask & t_mask) == t_mask:
                        cur_vs = rem
                        changed = True
                        break
                if changed:
                    continue
                for a_idx in range(len(cur_vs)):
                    for b_idx in range(a_idx + 1, len(cur_vs)):
                        va, vb = cur_vs[a_idx], cur_vs[b_idx]
                        if va in forced or vb in forced:
                            continue
                        rem = [vi for vi in cur_vs if vi not in (va, vb)]
                        rmask = 0
                        for vi in rem:
                            rmask |= pruned_pool[vi].mask
                        needed_mask = t_mask & ~rmask
                        for vi_in in range(n_v):
                            if vi_in in cur_vs:
                                continue
                            if (pruned_pool[vi_in].mask & needed_mask) == needed_mask:
                                cur_vs = rem + [vi_in]
                                changed = True
                                break
                        if changed:
                            break
                    if changed:
                        break
            res = self._evaluate_subset(cur_vs, pruned_pool, target_slots)
            _record(res)
            return res

        def _local_refine(initial_indices: List[int], target_slots: List[int]) -> Optional[Dict[str, Any]]:
            cur = self._evaluate_subset(initial_indices, pruned_pool, target_slots)
            if cur is None:
                return None
            _record(cur)
            t_mask = 0
            for s in target_slots:
                t_mask |= (1 << s)

            improved = True
            iters = 0
            while improved and iters < 25:
                improved = False
                iters += 1
                cur_vs = cur["vendor_indices"]
                cur_score = _score(cur)

                # 1. DROP (also drops 1-card sellers saving less than package_penalty!)
                if len(cur_vs) > 1:
                    for vi_drop in cur_vs:
                        if vi_drop in forced:
                            continue
                        rem = [vi for vi in cur_vs if vi != vi_drop]
                        rmask = 0
                        for vi in rem:
                            rmask |= pruned_pool[vi].mask
                        if (rmask & t_mask) == t_mask:
                            cand = self._evaluate_subset(rem, pruned_pool, target_slots)
                            if cand:
                                _record(cand)
                                if _score(cand) < cur_score:
                                    cur = cand
                                    improved = True
                                    break
                    if improved:
                        continue

                # 2. 1-SWAP
                for vi_out in cur_vs:
                    if vi_out in forced:
                        continue
                    base_rem = [vi for vi in cur_vs if vi != vi_out]
                    base_mask = 0
                    for vi in base_rem:
                        base_mask |= pruned_pool[vi].mask
                    needed_mask = t_mask & ~base_mask
                    for vi_in in range(n_v):
                        if vi_in in cur_vs:
                            continue
                        if (pruned_pool[vi_in].mask & needed_mask) == needed_mask:
                            cand = self._evaluate_subset(base_rem + [vi_in], pruned_pool, target_slots)
                            if cand:
                                _record(cand)
                                if _score(cand) < cur_score:
                                    cur = cand
                                    improved = True
                                    break
                    if improved:
                        break
                if improved:
                    continue

                # 3. ADD (only if under max_packages AND saves more than package_penalty)
                if max_packages is None or len(cur_vs) < max_packages:
                    for vi_add in range(n_v):
                        if vi_add in cur_vs or len(pruned_pool[vi_add].offers) < 2:
                            continue
                        cand = self._evaluate_subset(cur_vs + [vi_add], pruned_pool, target_slots)
                        if cand:
                            _record(cand)
                            if _score(cand) < cur_score:
                                cur = cand
                                improved = True
                                break
                    if improved:
                        continue

                # 4. 2-TO-1 MERGE
                if len(cur_vs) >= 2:
                    for a_idx in range(len(cur_vs)):
                        for b_idx in range(a_idx + 1, len(cur_vs)):
                            va, vb = cur_vs[a_idx], cur_vs[b_idx]
                            if va in forced or vb in forced:
                                continue
                            rem = [vi for vi in cur_vs if vi not in (va, vb)]
                            rmask = 0
                            for vi in rem:
                                rmask |= pruned_pool[vi].mask
                            needed_mask = t_mask & ~rmask
                            for vi_in in range(n_v):
                                if vi_in in cur_vs:
                                    continue
                                if (pruned_pool[vi_in].mask & needed_mask) == needed_mask:
                                    cand = self._evaluate_subset(rem + [vi_in], pruned_pool, target_slots)
                                    if cand:
                                        _record(cand)
                                        if _score(cand) < cur_score:
                                            cur = cand
                                            improved = True
                                            break
                            if improved:
                                break
                        if improved:
                            break
            return cur

        seeds: List[List[int]] = []
        # Seed 1: Minimum-package set cover seed (guaranteed tight k discovery)
        min_cov_s = _min_cover_seed(forced)
        if min_cov_s:
            seeds.append(min_cov_s)
            mc_mask = 0
            for vi in min_cov_s:
                mc_mask |= pruned_pool[vi].mask
            if (mc_mask & all_coverable_mask) == all_coverable_mask:
                _reduce_packages(min_cov_s, coverable_slots)

        # Seed 2: Penalty-aware weighted greedy
        seeds.append(_greedy_complete(forced) or [])

        # Seed 3: Bottom-up cheapest vendor per card (skip overly fragmented seeds under consolidation)
        cheapest_vs: List[int] = list(forced)
        for s_idx in coverable_slots:
            best_vi = min(
                (vi for vi in range(n_v) if s_idx in pruned_pool[vi].offers),
                key=lambda vi: pruned_pool[vi].offers[s_idx].price,
            )
            if best_vi not in cheapest_vs:
                cheapest_vs.append(best_vi)
        if (max_packages is None or len(cheapest_vs) <= max_packages) and (package_penalty == 0.0 or len(cheapest_vs) <= 8):
            seeds.append(cheapest_vs)

        # Seed 4+: Dedicated sites and top-coverage vendors
        top_cov = sorted(range(n_v), key=lambda vi: (len(pruned_pool[vi].offers), 1 if pruned_pool[vi].vendor_type == "dedicated" else 0), reverse=True)
        for vi in top_cov[:6]:
            if vi not in forced:
                seeds.append(_greedy_complete(forced + [vi]) or [])

        for seed in seeds:
            if not seed:
                continue
            seed_mask = 0
            for vi in seed:
                seed_mask |= pruned_pool[vi].mask
            if (seed_mask & all_coverable_mask) == all_coverable_mask:
                _local_refine(seed, coverable_slots)
            elif max_packages is not None:
                covered_slots = [s for s in coverable_slots if (seed_mask >> s) & 1]
                if covered_slots:
                    _local_refine(seed, covered_slots)

        if not best_by_k:
            return {"best": None, "absolute_cheapest": None, "fewest_packages": None, "best_by_k": {}, "coverable_count": len(coverable_slots), "pool": pruned_pool}

        max_cov = max(len(res["assignment"]) for res in best_by_k.values())
        max_cov_plans = {k: res for k, res in best_by_k.items() if len(res["assignment"]) == max_cov}

        best_plan = min(max_cov_plans.values(), key=_score)
        absolute_cheapest = min(
            max_cov_plans.values(),
            key=lambda r: (r["landed_total"], r["package_count"]),
        )
        fewest_k = min(max_cov_plans.keys())
        fewest_plan = max_cov_plans[fewest_k]

        return {
            "best": best_plan,
            "absolute_cheapest": absolute_cheapest,
            "fewest_packages": fewest_plan,
            "best_by_k": best_by_k,
            "coverable_count": len(coverable_slots),
            "pool": pruned_pool,
        }

    @staticmethod
    def _serialize_plan(
        raw_res: Optional[Dict[str, Any]],
        pool: List[VendorProfile],
        target_items: List[Any],
        total_cards_in_tag: int,
    ) -> Optional[Dict[str, Any]]:
        if not raw_res:
            return None

        assignment: Dict[int, int] = raw_res["assignment"]
        vendor_indices: List[int] = raw_res["vendor_indices"]
        by_vendor: Dict[int, List[int]] = {vi: [] for vi in vendor_indices}
        for s_idx, vi in assignment.items():
            by_vendor.setdefault(vi, []).append(s_idx)

        packages: List[Dict[str, Any]] = []
        total_subtotal = 0.0
        total_shipping = 0.0
        used_vendors: List[VendorProfile] = []

        for vi in vendor_indices:
            slots = sorted(by_vendor.get(vi, []))
            if not slots:
                continue
            v = pool[vi]
            used_vendors.append(v)
            cards_list: List[Dict[str, Any]] = []
            subtotal = 0.0

            for s_idx in slots:
                item = target_items[s_idx]
                off = v.offers[s_idx]
                subtotal += off.price
                base_mkt = getattr(item, "market_price", None) or getattr(item, "lowest_in_stock_price", None)
                delta_pct = (
                    round(((off.price - base_mkt) / base_mkt) * 100.0, 1)
                    if base_mkt and base_mkt > 0
                    else None
                )
                clean_nm = str(getattr(item, "name", "") or "").split(" // ")[0].strip()
                cards_list.append({
                    "id": getattr(item, "id", None),
                    "name": getattr(item, "name", ""),
                    "cleanName": clean_nm,
                    "productName": off.product_name or getattr(item, "name", ""),
                    "setName": off.set_name,
                    "setCode": getattr(item, "set_code", None),
                    "collectorNumber": getattr(item, "collector_number", None),
                    "finish": getattr(item, "finish", None) or "nonfoil",
                    "isSpecificVersion": _is_specific_version_item(item),
                    "condition": off.condition,
                    "printing": off.printing,
                    "price": round(off.price, 2),
                    "baseMarketPrice": round(float(base_mkt), 2) if base_mkt else None,
                    "deltaPct": delta_pct,
                    "priceWarning": off.price_warning,
                    "buyUrl": off.buy_url or v.store_url,
                    "storeSearchUrl": off.store_search_url or v.store_url,
                    "imageUri": getattr(item, "image_uri", None),
                    "inBinder": bool(getattr(item, "in_binder", False)),
                    "binderCount": int(getattr(item, "binder_count", 0) or 0),
                })

            cards_list.sort(key=lambda c: c["price"], reverse=True)
            subtotal = round(subtotal, 2)
            est_ship = v.calc_shipping(subtotal)
            eff_thresh = v.effective_free_threshold()
            free_unlocked = est_ship == 0.0 and eff_thresh > 0 and subtotal >= eff_thresh - 1e-9
            amt_to_free = round(max(0.0, eff_thresh - subtotal), 2) if (eff_thresh > 0 and est_ship > 0) else 0.0
            total_subtotal += subtotal
            total_shipping += est_ship

            packages.append({
                "vendor_id": v.vendor_id,
                "vendor_name": v.vendor_name,
                "vendor_type": v.vendor_type,
                "seller_key": v.seller_key,
                "seller_rating": v.seller_rating,
                "seller_sales": v.seller_sales,
                "direct_seller": v.direct_seller,
                "gold_seller": v.gold_seller,
                "store_url": v.store_url,
                "mass_entry_url": v.mass_entry_url,
                "mass_entry_text": _build_mass_entry_text(cards_list),
                "card_count": len(cards_list),
                "subtotal": subtotal,
                "est_shipping": est_ship,
                "free_ship_threshold": eff_thresh,
                "free_ship_unlocked": free_unlocked,
                "amount_to_free_ship": amt_to_free,
                "landed_total": round(subtotal + est_ship, 2),
                "cards": cards_list,
            })

        packages.sort(key=lambda p: (0 if p["vendor_type"] == "dedicated" else 1, -p["card_count"], p["landed_total"]))
        strategy_type = _classify_strategy_type(used_vendors)
        covered_count = len(assignment)

        return {
            "strategy_type": strategy_type,
            "strategy_label": _strategy_label(strategy_type),
            "covered_count": covered_count,
            "total_cards": total_cards_in_tag,
            "uncovered_count": max(0, total_cards_in_tag - covered_count),
            "package_count": len(packages),
            "subtotal": round(total_subtotal, 2),
            "est_shipping": round(total_shipping, 2),
            "landed_total": round(total_subtotal + total_shipping, 2),
            "packages": packages,
        }

    def optimize(
        self,
        watchlist_items: List[Any],
        tag: str,
        *,
        dedicated_stores: Optional[Dict[str, Dict[str, Any]]] = None,
        include_dedicated_sites: bool = True,
        include_tcgplayer: bool = True,
        include_tcg_direct: bool = True,
        tcg_direct_shipping: float = 5.00,
        tcg_direct_free_threshold: float = 50.00,
        tcg_free_ship_threshold: float = 5.00,
        live_refresh_dedicated: bool = False,
        exclude_owned: bool = False,
        allow_mp: bool = False,
        english_only: bool = True,
        price_tolerance_mode: str = "smart_50",
        consolidation_mode: str = "balanced",
        max_packages: Optional[int] = None,
        max_tcg_sellers: int = 25,
        saved_seller_keys: Optional[List[str]] = None,
        persist_vendor_callback: Optional[Callable[[Any, str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        start_ts = time.time()
        tag_clean = (tag or "").strip()
        if not tag_clean:
            return {"success": False, "error": "Please select a Watchlist tag to optimize."}

        c_mode = str(consolidation_mode or "balanced").strip().lower()
        if c_mode not in CONSOLIDATION_PENALTIES:
            c_mode = "balanced"
        package_penalty = CONSOLIDATION_PENALTIES[c_mode]

        target_items, skipped_sealed, skipped_owned = self._filter_tag_items(
            watchlist_items,
            tag_clean,
            exclude_owned=exclude_owned,
        )

        if not target_items:
            return {
                "success": True,
                "tag": tag_clean,
                "total_cards_in_tag": 0,
                "coverable_count": 0,
                "uncovered_cards": [],
                "skipped_sealed_count": skipped_sealed,
                "skipped_owned_count": skipped_owned,
                "recommended_plan": None,
                "plans": {},
                "dedicated_sites": [],
                "baseline": {"market_sum": 0.0, "naive_lowest_cards_sum": 0.0, "naive_separate_landed": 0.0},
                "duration_seconds": round(time.time() - start_ts, 2),
                "message": "No active single cards match the selected tag and filters.",
            }

        store_cfg = self.normalize_dedicated_config(dedicated_stores, include_dedicated_sites=include_dedicated_sites)
        dedicated_vendors, dedicated_meta = self._gather_dedicated_offers(
            target_items,
            store_cfg,
            live_refresh=live_refresh_dedicated,
            persist_vendor_callback=persist_vendor_callback,
        )
        tcg_vendors, tcg_meta = self._gather_tcgplayer_offers(
            target_items,
            include_tcgplayer=include_tcgplayer,
            include_tcg_direct=include_tcg_direct,
            tcg_direct_shipping=tcg_direct_shipping,
            tcg_direct_free_threshold=tcg_direct_free_threshold,
            tcg_free_ship_threshold=tcg_free_ship_threshold,
            allow_mp=allow_mp,
            english_only=english_only,
            price_tolerance_mode=price_tolerance_mode,
            max_tcg_sellers=max_tcg_sellers,
            saved_seller_keys=saved_seller_keys,
        )

        all_vendors = dedicated_vendors + tcg_vendors
        n_cards = len(target_items)

        # Solve 1: Best Overall
        overall_solved = self._solve_pool(
            all_vendors,
            n_cards,
            max_packages=max_packages,
            package_penalty=package_penalty,
        )
        best_overall = self._serialize_plan(
            overall_solved.get("best"),
            overall_solved.get("pool") or all_vendors,
            target_items,
            n_cards,
        )
        cheapest_unconsolidated = self._serialize_plan(
            overall_solved.get("absolute_cheapest"),
            overall_solved.get("pool") or all_vendors,
            target_items,
            n_cards,
        )
        if (
            best_overall
            and cheapest_unconsolidated
            and cheapest_unconsolidated["package_count"] == best_overall["package_count"]
            and abs(cheapest_unconsolidated["landed_total"] - best_overall["landed_total"]) < 0.01
        ):
            cheapest_unconsolidated = None
        fewest_packages = self._serialize_plan(
            overall_solved.get("fewest_packages"),
            overall_solved.get("pool") or all_vendors,
            target_items,
            n_cards,
        )
        if best_overall and fewest_packages:
            fewest_packages["extra_cost_vs_best"] = round(
                fewest_packages["landed_total"] - best_overall["landed_total"], 2
            )

        # Solve 2: Best TCGplayer-Only
        best_tcgplayer = None
        if tcg_vendors:
            tcg_solved = self._solve_pool(
                tcg_vendors,
                n_cards,
                max_packages=max_packages,
                package_penalty=package_penalty,
            )
            best_tcgplayer = self._serialize_plan(
                tcg_solved.get("best"),
                tcg_solved.get("pool") or tcg_vendors,
                target_items,
                n_cards,
            )

        # Solve 3: Best Hybrid Combo (at least 1 dedicated + at least 1 TCG)
        best_combo = None
        if best_overall and best_overall["strategy_type"] == "hybrid_combo":
            best_combo = copy.deepcopy(best_overall)
        elif dedicated_vendors and tcg_vendors:
            # Evaluate forcing each dedicated store that stocks at least 1 card and filling remaining with TCG
            combo_candidates: List[Dict[str, Any]] = []
            for dv in dedicated_vendors:
                if not dv.offers:
                    continue
                missing_slots = [i for i in range(n_cards) if i not in dv.offers]
                if not missing_slots:
                    continue
                # Lock dv for its cards and solve TCG for missing slots
                rem_tcg = [
                    VendorProfile(
                        vendor_id=tv.vendor_id,
                        vendor_name=tv.vendor_name,
                        vendor_type=tv.vendor_type,
                        base_shipping=tv.base_shipping,
                        free_threshold=tv.free_threshold,
                        tcg_free_threshold=tv.tcg_free_threshold,
                        store_url=tv.store_url,
                        mass_entry_url=tv.mass_entry_url,
                        seller_key=tv.seller_key,
                        seller_rating=tv.seller_rating,
                        seller_sales=tv.seller_sales,
                        direct_seller=tv.direct_seller,
                        gold_seller=tv.gold_seller,
                        offers={s: off for s, off in tv.offers.items() if s in missing_slots},
                        mask=sum(1 << s for s in tv.offers if s in missing_slots),
                    )
                    for tv in tcg_vendors
                    if any(s in tv.offers for s in missing_slots)
                ]
                if not rem_tcg:
                    continue
                sub_max = (max_packages - 1) if (max_packages is not None and max_packages > 1) else None
                if max_packages == 1:
                    continue
                fill_solved = self._solve_pool(rem_tcg, n_cards, max_packages=sub_max, package_penalty=package_penalty)
                if fill_solved.get("best"):
                    fill_res = fill_solved["best"]
                    fill_pool = fill_solved["pool"]
                    # Combine dv + fill_res
                    combined_pool = [dv] + fill_pool
                    combined_assign = {s: 0 for s in dv.offers}
                    for s, vi in fill_res["assignment"].items():
                        combined_assign[s] = vi + 1
                    used_vi = sorted(set(combined_assign.values()))
                    comb_raw = {
                        "assignment": combined_assign,
                        "vendor_indices": used_vi,
                    }
                    serialized_c = self._serialize_plan(comb_raw, combined_pool, target_items, n_cards)
                    if serialized_c and serialized_c["strategy_type"] == "hybrid_combo":
                        combo_candidates.append(serialized_c)
            if combo_candidates:
                combo_candidates.sort(key=lambda c: (-c["covered_count"], c["landed_total"], c["package_count"]))
                best_combo = combo_candidates[0]

        # Build Dedicated Sites Leaderboard (+ 1-Site + TCG Fill)
        dedicated_sites: List[Dict[str, Any]] = []
        for dv in dedicated_vendors:
            cards_here: List[Dict[str, Any]] = []
            missing_cards: List[Dict[str, Any]] = []
            subtotal = 0.0
            for s_idx, item in enumerate(target_items):
                off = dv.offers.get(s_idx)
                if off is None:
                    missing_cards.append({
                        "id": getattr(item, "id", None),
                        "name": getattr(item, "name", ""),
                        "setCode": getattr(item, "set_code", None),
                        "marketPrice": getattr(item, "market_price", None),
                    })
                else:
                    subtotal += off.price
                    clean_nm = str(getattr(item, "name", "") or "").split(" // ")[0].strip()
                    cards_here.append({
                        "id": getattr(item, "id", None),
                        "name": getattr(item, "name", ""),
                        "cleanName": clean_nm,
                        "price": round(off.price, 2),
                        "condition": off.condition,
                        "buyUrl": off.buy_url,
                    })

            subtotal = round(subtotal, 2)
            est_ship = dv.calc_shipping(subtotal)
            thresh = dv.effective_free_threshold()
            free_unlocked = est_ship == 0.0 and thresh > 0 and subtotal >= thresh - 1e-9
            amt_to_free = round(max(0.0, thresh - subtotal), 2) if (thresh > 0 and est_ship > 0) else 0.0
            landed_total = round(subtotal + est_ship, 2)

            with_tcg_fill = None
            if dv.offers and missing_cards and tcg_vendors:
                missing_idx_set = {s_idx for s_idx in range(n_cards) if s_idx not in dv.offers}
                rem_tcg = [
                    VendorProfile(
                        vendor_id=tv.vendor_id,
                        vendor_name=tv.vendor_name,
                        vendor_type=tv.vendor_type,
                        base_shipping=tv.base_shipping,
                        free_threshold=tv.free_threshold,
                        tcg_free_threshold=tv.tcg_free_threshold,
                        store_url=tv.store_url,
                        mass_entry_url=tv.mass_entry_url,
                        seller_key=tv.seller_key,
                        seller_rating=tv.seller_rating,
                        seller_sales=tv.seller_sales,
                        direct_seller=tv.direct_seller,
                        gold_seller=tv.gold_seller,
                        offers={s: off for s, off in tv.offers.items() if s in missing_idx_set},
                        mask=sum(1 << s for s in tv.offers if s in missing_idx_set),
                    )
                    for tv in tcg_vendors
                    if any(s in tv.offers for s in missing_idx_set)
                ]
                if rem_tcg:
                    fill_solved = self._solve_pool(rem_tcg, n_cards, package_penalty=package_penalty)
                    if fill_solved.get("best"):
                        fill_res = fill_solved["best"]
                        fill_pool = fill_solved["pool"]
                        combined_pool = [dv] + fill_pool
                        combined_assign = {s: 0 for s in dv.offers}
                        for s, vi in fill_res["assignment"].items():
                            combined_assign[s] = vi + 1
                        used_vi = sorted(set(combined_assign.values()))
                        with_tcg_fill = self._serialize_plan(
                            {"assignment": combined_assign, "vendor_indices": used_vi},
                            combined_pool,
                            target_items,
                            n_cards,
                        )

            dedicated_sites.append({
                "store_name": dv.vendor_name,
                "in_stock_count": len(cards_here),
                "total_cards": n_cards,
                "missing_count": len(missing_cards),
                "coverage_pct": round((len(cards_here) / n_cards) * 100.0, 1) if n_cards else 0.0,
                "subtotal": subtotal,
                "est_shipping": est_ship,
                "free_ship_threshold": thresh,
                "free_ship_unlocked": free_unlocked,
                "amount_to_free_ship": amt_to_free,
                "landed_total": landed_total,
                "store_url": dv.store_url,
                "mass_entry_url": dv.mass_entry_url,
                "mass_entry_text": _build_mass_entry_text(cards_here),
                "cards": cards_here,
                "missing_cards": missing_cards,
                "with_tcg_fill": with_tcg_fill,
            })

        dedicated_sites.sort(key=lambda d: (-d["in_stock_count"], d["landed_total"] if d["in_stock_count"] > 0 else 999999.0))

        # Uncovered cards (not in stock at any enabled vendor)
        all_coverable_slots: Set[int] = set()
        for v in all_vendors:
            all_coverable_slots.update(v.offers.keys())
        uncovered_cards = [
            {
                "id": getattr(target_items[i], "id", None),
                "name": getattr(target_items[i], "name", ""),
                "setCode": getattr(target_items[i], "set_code", None),
                "collectorNumber": getattr(target_items[i], "collector_number", None),
                "finish": getattr(target_items[i], "finish", None) or "nonfoil",
                "marketPrice": getattr(target_items[i], "market_price", None),
            }
            for i in range(n_cards)
            if i not in all_coverable_slots
        ]

        # Baseline calculations
        market_sum = 0.0
        naive_lowest_cards_sum = 0.0
        naive_separate_landed = 0.0
        for s_idx, item in enumerate(target_items):
            mkt = getattr(item, "market_price", None) or getattr(item, "lowest_in_stock_price", None) or 0.0
            market_sum += float(mkt)
            offers_here = [v.offers[s_idx].price for v in all_vendors if s_idx in v.offers]
            if offers_here:
                naive_lowest_cards_sum += min(offers_here)
                naive_separate_landed += min(
                    v.offers[s_idx].price + v.calc_shipping(v.offers[s_idx].price)
                    for v in all_vendors
                    if s_idx in v.offers
                )

        best_landed = best_overall["landed_total"] if best_overall else 0.0
        baseline = {
            "market_sum": round(market_sum, 2),
            "naive_lowest_cards_sum": round(naive_lowest_cards_sum, 2),
            "naive_separate_landed": round(naive_separate_landed, 2),
            "savings_vs_separate": round(max(0.0, naive_separate_landed - best_landed), 2) if best_overall else 0.0,
            "savings_vs_market": round(market_sum - best_landed, 2) if (best_overall and market_sum > 0) else 0.0,
        }

        return {
            "success": True,
            "tag": tag_clean,
            "total_cards_in_tag": n_cards,
            "coverable_count": len(all_coverable_slots),
            "uncovered_cards": uncovered_cards,
            "skipped_sealed_count": skipped_sealed,
            "skipped_owned_count": skipped_owned,
            "recommended_plan": best_overall,
            "consolidation_mode": c_mode,
            "package_penalty": package_penalty,
            "plans": {
                "best_overall": best_overall,
                "best_combo": best_combo,
                "best_tcgplayer": best_tcgplayer,
                "fewest_packages": fewest_packages,
                "cheapest_unconsolidated": cheapest_unconsolidated,
            },
            "dedicated_sites": dedicated_sites,
            "baseline": baseline,
            "telemetry": {
                "dedicated": dedicated_meta,
                "tcgplayer": tcg_meta,
                "total_vendors_evaluated": len(all_vendors),
            },
            "duration_seconds": round(time.time() - start_ts, 2),
        }
