import logging
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Set, Tuple

import requests
from card_utils import (
    card_identity_key,
    fix_mojibake,
    normalize_card_name,
    strip_accents,
    strip_variant_suffixes,
    tcg_product_name_variants,
)
from tcgplayer_parser import extract_parenthetical_alias

logger = logging.getLogger(__name__)

TCG_MP_SEARCH_URL = "https://mp-search-api.tcgplayer.com/v1/search/request?q=&isList=false"
TCG_PRODUCT_LISTINGS_URL = "https://mp-search-api.tcgplayer.com/v1/product/{product_id}/listings"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)

# Universes Within (SLX) <-> Universes Beyond Secret Lair (SLD) canonical cross-identity mapping
UNIVERSES_WITHIN_ALIASES: Dict[str, str] = {
    # D&D: Honor Among Thieves (SLD) <-> Universes Within (SLX)
    "casal, lurkwood pathfinder": "doric, nature's warden",
    "doric, nature's warden": "casal, lurkwood pathfinder",
    # Stranger Things (SLD) <-> Universes Within (SLX)
    "elmar, wyrm enforcer": "max, the daredevil",
    "max, the daredevil": "elmar, wyrm enforcer",
    "bjorna, nightfall alchemist": "lucas, the sharpshooter",
    "lucas, the sharpshooter": "bjorna, nightfall alchemist",
    "cecily, haunted mage": "eleven, the mage",
    "eleven, the mage": "cecily, haunted mage",
    "hargilde, kindly runechanter": "dustin, the gadgeteer",
    "dustin, the gadgeteer": "hargilde, kindly runechanter",
    "othelm, sigardian outcast": "mike, the dungeon master",
    "mike, the dungeon master": "othelm, sigardian outcast",
    "wernog, rider's chaplain": "will, the wise",
    "will, the wise": "wernog, rider's chaplain",
    "arvinox, the mind flail": "mind flayer, the shadow",
    "mind flayer, the shadow": "arvinox, the mind flail",
    "sophina, spearhead specialist": "chief jim hopper",
    "chief jim hopper": "sophina, spearhead specialist",
    # The Walking Dead (SLD) <-> Universes Within (SLX)
    "greymond, avacyn's stalwart": "rick, steadfast leader",
    "rick, steadfast leader": "greymond, avacyn's stalwart",
    # Street Fighter (SLD) <-> Universes Within (SLX)
    "chun-li, countless kicks": "zethi, arcane blademaster",
    "zethi, arcane blademaster": "chun-li, countless kicks",
    "dhalsim, pliable pacifist": "tadeas, juniper ascendant",
    "tadeas, juniper ascendant": "dhalsim, pliable pacifist",
    "guile, sonic soldier": "immard, the stormcleaver",
    "immard, the stormcleaver": "guile, sonic soldier",
    "ken, burning brawler": "aisha of sparks and smoke",
    "aisha of sparks and smoke": "ken, burning brawler",
    "ryu, world warrior": "vikya, scorching stalwart",
    "vikya, scorching stalwart": "ryu, world warrior",
}



RESKIN_SET_MARKERS: Tuple[str, ...] = (
    "star trek",
)

_SCRYFALL_TO_TCG_SET_CODES: Dict[str, Set[str]] = {
    "PLST": {"PLST", "LIST"},
}


def _accepted_tcg_set_codes(set_code: str) -> Set[str]:
    clean = str(set_code or "").strip().upper()
    if not clean:
        return set()
    return set(_SCRYFALL_TO_TCG_SET_CODES.get(clean, {clean}))


def _safe_int_pid(raw: Any) -> Optional[int]:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        val = int(float(raw))
        return val if val > 0 else None
    except (ValueError, TypeError):
        return None


def _normalize_collector_number(raw: Optional[str]) -> str:
    if not raw:
        return ""
    s = str(raw).strip().lower()
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    s = s.rstrip("★*")
    return re.sub(r"^0+(?=\d)", "", s)


def _is_specific_version_item(item: Any) -> bool:
    set_code = str(getattr(item, "set_code", None) or "").strip().upper()
    return bool(set_code and set_code != "ANY")


def _normalize_finish(item: Any) -> str:
    finish = str(getattr(item, "finish", None) or "any").strip().lower()
    return finish if finish in ("nonfoil", "foil", "etched", "any") else "any"


def _item_slot_key(item: Any) -> str:
    item_id = getattr(item, "id", None)
    if item_id is not None:
        return f"id:{item_id}"
    name_key = card_identity_key(getattr(item, "name", "") or "")
    set_code = str(getattr(item, "set_code", None) or "").strip().upper()
    num = _normalize_collector_number(getattr(item, "collector_number", None))
    finish = _normalize_finish(item)
    return f"card:{name_key}:{set_code}:{num}:{finish}"


def _listing_matches_finish(listing: Dict[str, Any], prod: Dict[str, Any], desired_finish: str) -> bool:
    df = (desired_finish or "any").strip().lower()
    if df in ("", "any"):
        return True
    printing = str(listing.get("printing") or "Normal").strip().lower()
    prod_name = str(prod.get("productName") or "").strip().lower()
    is_etched = ("etched" in printing) or ("etched" in prod_name)
    is_foil = (not is_etched) and (("foil" in printing) or bool(prod.get("foilOnly")))
    if df == "etched":
        return is_etched
    if df == "foil":
        return is_foil
    if df == "nonfoil":
        return not is_foil and not is_etched
    return True


def _product_matches_specific_version(prod: Dict[str, Any], spec: Dict[str, Any]) -> bool:
    if not isinstance(prod, dict):
        return False
    pid = _safe_int_pid(prod.get("productId"))
    product_ids = spec.get("product_ids") or set()
    if product_ids and pid is not None and pid in product_ids:
        return True

    prod_set = str(prod.get("setCode") or "").strip().upper()
    accepted_sets = _accepted_tcg_set_codes(spec.get("set_code") or "")
    if accepted_sets and prod_set not in accepted_sets:
        return False

    prod_name = str(prod.get("productName") or "").strip()
    name_keys: Set[str] = set()
    if prod_name:
        k_full = card_identity_key(prod_name)
        if k_full:
            name_keys.add(k_full)
        if " - " in prod_name:
            left, right = prod_name.split(" - ", 1)
            for part in (left, right):
                k_part = card_identity_key(part)
                if k_part:
                    name_keys.add(k_part)
        paren_alias = extract_parenthetical_alias(prod_name)
        if paren_alias:
            k_paren = card_identity_key(paren_alias)
            if k_paren:
                name_keys.add(k_paren)

    target_keys = {k for k in (spec.get("canonical_key"), spec.get("flavor_key")) if k}
    if not target_keys or not (name_keys & target_keys):
        return False

    spec_num = spec.get("collector_number") or ""
    if spec_num:
        prod_num = _normalize_collector_number((prod.get("customAttributes") or {}).get("number"))
        return prod_num == spec_num

    # Without collector_number, only loosely match set+name if no concrete product_ids were resolved
    return not bool(product_ids)


def is_reskin_tcg_product(prod: Dict[str, Any]) -> bool:
    """
    Returns True if a TCGplayer product dict represents a Universes Beyond / Secret Lair
    reskin printing (e.g., 'Khan, Engineered Evil - Sheoldred, the Apocalypse (Borderless)'
    in 'Star Trek: Stardates') that should be ignored when evaluating regular printings.
    """
    if not isinstance(prod, dict):
        return False
    set_name = str(prod.get("setName") or "").strip().lower()
    if set_name and any(marker in set_name for marker in RESKIN_SET_MARKERS):
        return True
    prod_name = str(prod.get("productName") or "").strip()
    # Reskin products on TCGplayer use '<Flavor Name> - <Canonical Name> (<Treatment>)'
    if " - " in prod_name:
        left, right = prod_name.split(" - ", 1)
        if left.strip() and right.strip():
            return True
    return False


class TCGplayerLotProvider:
    """
    Scans TCGplayer marketplace listings to discover single sellers holding
    lots (5+ cards) of items from a user's surveillance watchlist at decent prices,
    with support for anchor card bundling and budget/dollar amount constraints.
    """

    def __init__(
        self,
        session: Optional[requests.Session] = None,
        scryfall_provider: Optional[Any] = None,
    ):
        self.session = session or requests.Session()
        self.scryfall_provider = scryfall_provider
        self._specific_version_cache: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
        self.headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Origin": "https://www.tcgplayer.com",
            "Referer": "https://www.tcgplayer.com/",
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
        }

    def _get_scryfall_provider(self) -> Any:
        if self.scryfall_provider is None:
            from providers.scryfall import ScryfallProvider
            self.scryfall_provider = ScryfallProvider()
        return self.scryfall_provider

    def _resolve_specific_version_specs(self, items: List[Any]) -> Dict[str, Dict[str, Any]]:
        """
        Resolves specific-version watchlist items (those with a concrete set_code != 'ANY')
        to exact TCGplayer productId(s), flavor_name, and collector-number/finish constraints.
        """
        specific_items = [it for it in items if _is_specific_version_item(it)]
        if not specific_items:
            return {}

        sf = self._get_scryfall_provider()
        sf_ids = [
            str(getattr(it, "scryfall_id", None) or "").strip()
            for it in specific_items
            if getattr(it, "scryfall_id", None)
        ]
        if sf_ids and hasattr(sf, "prefetch_cards_by_ids"):
            try:
                sf.prefetch_cards_by_ids(sf_ids)
            except Exception as err:
                logger.debug(f"Scryfall prefetch failed for specific-version items: {err}")

        specs: Dict[str, Dict[str, Any]] = {}
        for item in specific_items:
            slot_key = _item_slot_key(item)
            sf_id = str(getattr(item, "scryfall_id", None) or "").strip()
            set_code = str(getattr(item, "set_code", None) or "").strip().upper()
            raw_num = str(getattr(item, "collector_number", None) or "").strip()
            norm_num = _normalize_collector_number(raw_num)
            canonical_name = str(getattr(item, "name", "") or "").strip()
            finish = _normalize_finish(item)
            explicit_pid = getattr(item, "tcgplayer_id", None)

            cache_key = (sf_id, set_code, raw_num, canonical_name, finish, explicit_pid)
            cached = self._specific_version_cache.get(cache_key)
            if cached is not None:
                spec_copy = dict(cached)
                spec_copy["slot_key"] = slot_key
                spec_copy["product_ids"] = set(cached.get("product_ids") or ())
                specs[slot_key] = spec_copy
                continue

            tcg_id = _safe_int_pid(explicit_pid)
            tcg_etched_id = _safe_int_pid(getattr(item, "tcgplayer_etched_id", None))
            flavor_name = getattr(item, "flavor_name", None)

            if sf_id and hasattr(sf, "get_card_by_id"):
                try:
                    sf_card = sf.get_card_by_id(sf_id)
                    if isinstance(sf_card, dict):
                        tcg_id = tcg_id or _safe_int_pid(sf_card.get("tcgplayer_id"))
                        tcg_etched_id = tcg_etched_id or _safe_int_pid(sf_card.get("tcgplayer_etched_id"))
                        flavor_name = flavor_name or sf_card.get("flavor_name")
                except Exception as err:
                    logger.debug(f"Scryfall get_card_by_id failed for {sf_id}: {err}")

            if tcg_id is None and canonical_name and hasattr(sf, "search_card_prints"):
                try:
                    prints = sf.search_card_prints(canonical_name) or []
                    for p in prints:
                        p_set = str(p.get("set_code") or "").strip().upper()
                        if p_set != set_code:
                            continue
                        if norm_num and _normalize_collector_number(p.get("collector_number")) != norm_num:
                            continue
                        tcg_id = _safe_int_pid(p.get("tcgplayer_id"))
                        tcg_etched_id = tcg_etched_id or _safe_int_pid(p.get("tcgplayer_etched_id"))
                        flavor_name = flavor_name or p.get("flavor_name")
                        if tcg_id or flavor_name:
                            break
                except Exception as err:
                    logger.debug(f"Scryfall search_card_prints failed for '{canonical_name}': {err}")

            product_ids: Set[int] = set()
            if finish == "etched":
                if tcg_etched_id:
                    product_ids.add(tcg_etched_id)
                elif tcg_id:
                    product_ids.add(tcg_id)
            else:
                if tcg_id:
                    product_ids.add(tcg_id)
                if finish == "any" and tcg_etched_id:
                    product_ids.add(tcg_etched_id)

            spec: Dict[str, Any] = {
                "slot_key": slot_key,
                "is_specific": True,
                "set_code": set_code,
                "raw_collector_number": raw_num,
                "collector_number": norm_num,
                "finish": finish,
                "canonical_name": canonical_name,
                "canonical_key": card_identity_key(canonical_name),
                "flavor_name": flavor_name,
                "flavor_key": card_identity_key(flavor_name) if flavor_name else "",
                "product_ids": product_ids,
            }

            # Sibling finish discovery (e.g. Secret Lair Rainbow Foil productId alongside Normal productId)
            if (not product_ids) or (set_code == "SLD") or bool(flavor_name):
                query_text = (flavor_name or canonical_name).strip()
                if query_text:
                    sib_term: Dict[str, Any] = {
                        "productLineName": ["magic"],
                        "productTypeName": ["Cards"],
                    }
                    accepted_sets = sorted(_accepted_tcg_set_codes(set_code))
                    if accepted_sets:
                        sib_term["setCode"] = accepted_sets
                    sib_payload = {
                        "algorithm": "sales_dismax",
                        "from": 0,
                        "size": 25,
                        "filters": {"term": sib_term, "range": {}, "match": {}},
                        "listingSearch": {
                            "context": {"cart": {}},
                            "filters": {
                                "term": {"sellerStatus": "Live", "channelId": 0},
                                "range": {"quantity": {"gte": 1}},
                                "exclude": {"channelExclusion": 0},
                            },
                        },
                        "context": {"cart": {}, "shippingCountry": "US"},
                        "settings": {"useFuzzySearch": False, "didYouMean": {}},
                        "sort": {"field": "price", "order": "asc"},
                    }
                    sib_url = (
                        "https://mp-search-api.tcgplayer.com/v1/search/request"
                        f"?q={urllib.parse.quote_plus(query_text)}&isList=false"
                    )
                    sib_data = self._post_json(sib_url, sib_payload)
                    if sib_data and sib_data.get("results"):
                        for prod in sib_data["results"][0].get("results", []):
                            if _product_matches_specific_version(prod, spec):
                                sib_pid = _safe_int_pid(prod.get("productId"))
                                if sib_pid is not None:
                                    product_ids.add(sib_pid)

            cache_entry = dict(spec)
            cache_entry["product_ids"] = set(product_ids)
            self._specific_version_cache[cache_key] = cache_entry
            specs[slot_key] = spec

        return specs

    def _post_json(self, url: str, payload: dict, timeout: float = 12.0) -> Optional[dict]:
        """Performs a POST request against TCGplayer internal MP APIs with retry on 429."""
        for attempt in range(3):
            try:
                resp = self.session.post(url, json=payload, headers=self.headers, timeout=timeout)
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 429:
                    wait_time = 1.0 * (attempt + 1)
                    time.sleep(wait_time)
                    continue
                else:
                    logger.debug(f"TCGplayer API {url} status {resp.status_code}: {resp.text[:200]}")
                    return None
            except Exception as e:
                logger.debug(f"TCGplayer API request error: {e}")
                if attempt == 2:
                    return None
                time.sleep(0.5)
        return None

    @staticmethod
    def _compute_threshold_price(
        market_price: Optional[float],
        target_price: Optional[float],
        tolerance_mode: str = "decent_10",
        baseline_cheapest_market: Optional[float] = None,
    ) -> Optional[float]:
        """Returns the maximum listing price that would qualify under tolerance_mode."""
        effective_market = market_price
        if baseline_cheapest_market and baseline_cheapest_market > 0:
            if effective_market and effective_market > 0:
                if effective_market > baseline_cheapest_market * 1.5:
                    effective_market = baseline_cheapest_market
            else:
                effective_market = baseline_cheapest_market

        t_cap = round(float(target_price), 2) if (target_price and target_price > 0) else None
        if tolerance_mode == "target_only":
            return t_cap

        m_cap = None
        if effective_market and effective_market > 0:
            if tolerance_mode == "great_minus_10":
                m_cap = round(effective_market * 0.90, 2)
            elif tolerance_mode == "market_0":
                m_cap = round(effective_market, 2)
            elif tolerance_mode == "flex_20":
                m_cap = round(effective_market * 1.20, 2)
            else:
                m_cap = round(effective_market * 1.10, 2)

        caps = [c for c in (t_cap, m_cap) if c is not None and c > 0]
        return max(caps) if caps else None

    def evaluate_listing_decent_price(
        self,
        listing_price: float,
        market_price: Optional[float],
        target_price: Optional[float],
        tolerance_mode: str = "decent_10",
        baseline_cheapest_market: Optional[float] = None,
    ) -> Tuple[bool, str, Optional[float]]:
        """
        Evaluates whether a listing price meets the user's 'decent price' threshold.
        When baseline_cheapest_market is provided, benchmark against the cheapest
        available version of the card so fancy treatments (e.g. Masterpieces, showcase)
        do not falsely qualify as deals simply because they are discounted relative
        to an inflated special printing market price.
        Returns: (is_qualifying, price_label, delta_vs_baseline_market)
        """
        if listing_price <= 0:
            return False, "Invalid Price", None

        # Determine effective baseline market price:
        # If baseline_cheapest_market is known and lower than the printing's market_price,
        # use the baseline to prevent fancy treatments from appearing as good deals for the card.
        effective_market = market_price
        if baseline_cheapest_market and baseline_cheapest_market > 0:
            if effective_market and effective_market > 0:
                if effective_market > baseline_cheapest_market * 1.5:
                    effective_market = baseline_cheapest_market
            else:
                effective_market = baseline_cheapest_market

        # Calculate delta vs effective baseline market
        delta_pct = None
        if effective_market and effective_market > 0:
            delta_pct = round(((listing_price - effective_market) / effective_market) * 100.0, 1)

        # Target price priority check if set
        meets_target = bool(target_price and target_price > 0 and listing_price <= target_price)

        if tolerance_mode == "target_only":
            if meets_target:
                return True, "At/Below Target Price", delta_pct
            return False, "Above Target Price", delta_pct

        if tolerance_mode == "great_minus_10":
            # Strictly at least 10% below market OR <= target
            if meets_target:
                return True, "At/Below Target Price", delta_pct
            if effective_market and effective_market > 0 and listing_price <= round(effective_market * 0.90, 2):
                return True, "Great Deal (10%+ Below Market)", delta_pct
            return False, "Above Great Price", delta_pct

        if tolerance_mode == "market_0":
            # Strictly at or below market price OR <= target
            if meets_target:
                return True, "At/Below Target Price", delta_pct
            if effective_market and effective_market > 0 and listing_price <= effective_market:
                return True, "Fair Market / Below Market", delta_pct
            return False, "Above Market", delta_pct

        if tolerance_mode == "flex_20":
            # Up to +20% above market OR <= target
            if meets_target:
                return True, "At/Below Target Price", delta_pct
            if effective_market and effective_market > 0 and listing_price <= round(effective_market * 1.20, 2):
                return True, "Within 20% of Market", delta_pct
            return False, "Exceeds +20% Tolerance", delta_pct

        # Default: "decent_10" (At/below Target OR within +10% of Market)
        if meets_target:
            return True, "At/Below Target Price", delta_pct
        if effective_market and effective_market > 0 and listing_price <= round(effective_market * 1.10, 2):
            label = "At/Below Market" if listing_price <= effective_market else "Within 10% Market Tolerance"
            return True, label, delta_pct

        # If no market price is listed, fall back to target price if available
        if meets_target:
            return True, "At/Below Target Price", delta_pct

        return False, "Above Price Tolerance", delta_pct

    def _discover_sellers_for_anchor(
        self,
        anchor_card_name: str,
        anchor_target_price: Optional[float] = None,
        anchor_market_price: Optional[float] = None,
        tolerance_mode: str = "decent_10",
        allow_mp: bool = False,
        english_only: bool = True,
        max_candidates: int = 20,
        version_spec: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Discovers top active sellers offering the specified anchor card at a decent price.
        When version_spec is provided for a specific printing, restricts discovery and
        listing matching to that exact printing (including UB/SLD reskins) and finish.
        """
        is_specific = bool(version_spec and version_spec.get("is_specific"))

        term_filter: Dict[str, Any] = {"sellerStatus": "Live", "channelId": 0}
        if english_only:
            term_filter["language"] = ["English"]

        if is_specific:
            assert version_spec is not None
            pids = sorted(version_spec.get("product_ids") or ())
            if pids:
                search_url = TCG_MP_SEARCH_URL
                search_term: Dict[str, Any] = {
                    "productLineName": ["magic"],
                    "productTypeName": ["Cards"],
                    "productId": pids,
                }
            else:
                q_text = (version_spec.get("flavor_name") or anchor_card_name or "").strip()
                if not q_text:
                    return []
                search_url = (
                    "https://mp-search-api.tcgplayer.com/v1/search/request"
                    f"?q={urllib.parse.quote_plus(q_text)}&isList=false"
                )
                search_term = {
                    "productLineName": ["magic"],
                    "productTypeName": ["Cards"],
                }
                accepted_sets = sorted(_accepted_tcg_set_codes(version_spec.get("set_code") or ""))
                if accepted_sets:
                    search_term["setCode"] = accepted_sets
        else:
            search_names = tcg_product_name_variants(
                anchor_card_name,
                include_treatments=True,
                extra_aliases=UNIVERSES_WITHIN_ALIASES,
            )
            if not search_names:
                clean_name = anchor_card_name.split(" // ")[0].strip()
                search_names = [clean_name] if clean_name else []
            if not search_names:
                return []
            search_url = TCG_MP_SEARCH_URL
            search_term = {
                "productLineName": ["magic"],
                "productTypeName": ["Cards"],
                "productName": search_names,
            }

        payload = {
            "algorithm": "sales_dismax",
            "from": 0,
            "size": 50,
            "filters": {
                "term": search_term,
                "range": {},
                "match": {},
            },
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

        data = self._post_json(search_url, payload)
        if not data or not data.get("results"):
            return []

        raw_products = data["results"][0].get("results", [])
        if is_specific:
            assert version_spec is not None
            products = [p for p in raw_products if _product_matches_specific_version(p, version_spec)]
            effective_anchor_baseline = None
        else:
            products = [p for p in raw_products if not is_reskin_tcg_product(p)]
            # Guard against a stale reskin-poisoned anchor_market_price (e.g. $67.58 Star Trek reskin)
            # clamping regular non-reskin printings ($103+) down.
            non_reskin_markets = []
            for p in products:
                try:
                    mp = float(p.get("marketPrice") or 0.0)
                    if mp > 0:
                        non_reskin_markets.append(mp)
                except (ValueError, TypeError):
                    pass
            effective_anchor_baseline = anchor_market_price
            if non_reskin_markets and anchor_market_price and anchor_market_price > 0:
                min_non_reskin_market = min(non_reskin_markets)
                if anchor_market_price < min_non_reskin_market * 0.75:
                    effective_anchor_baseline = min_non_reskin_market

        if not products:
            return []

        candidates = []
        seen_sellers: Set[str] = set()
        deep_listing_fetches = 0
        max_deep_listing_fetches = 12

        for prod in products:
            prod_m_price = prod.get("marketPrice")
            p_id = prod.get("productId")
            p_id_int = _safe_int_pid(p_id)
            entry_pid = p_id_int if p_id_int is not None else p_id
            p_name = prod.get("productName")
            s_name = prod.get("setName")

            # Fetch active listings from dedicated product endpoint (capped across printings for speed),
            # falling back to the search payload's embedded preview listings for remaining printings.
            listings = []
            if p_id_int is not None and deep_listing_fetches < max_deep_listing_fetches:
                try:
                    deep_listing_fetches += 1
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
                    p_data = self._post_json(f"https://mp-search-api.tcgplayer.com/v1/product/{p_id_int}/listings", l_payload)
                    if p_data and p_data.get("results"):
                        listings = p_data["results"][0].get("results", [])
                except Exception as e:
                    logger.debug(f"Failed to fetch product listings for {p_id}: {e}")

            if not listings:
                listings = prod.get("listings", [])

            for listing in listings:
                s_key = listing.get("sellerKey")
                if not s_key or s_key in seen_sellers:
                    continue

                if english_only:
                    lang = listing.get("language", "English") or "English"
                    lang_abbr = (listing.get("languageAbbreviation") or "EN").upper()
                    if str(lang).strip().lower() != "english" or lang_abbr != "EN":
                        continue

                cond = listing.get("condition", "Near Mint")
                if not allow_mp and cond in ("Moderately Played", "Heavily Played", "Damaged"):
                    continue

                if is_specific:
                    assert version_spec is not None
                    if not _listing_matches_finish(listing, prod, version_spec.get("finish", "any")):
                        continue

                price = float(listing.get("price", 0.0))
                eval_market = (prod_m_price or anchor_market_price) if is_specific else prod_m_price
                eval_baseline = None if is_specific else effective_anchor_baseline
                qualifies, label, delta_pct = self.evaluate_listing_decent_price(
                    listing_price=price,
                    market_price=eval_market,
                    target_price=anchor_target_price,
                    tolerance_mode=tolerance_mode,
                    baseline_cheapest_market=eval_baseline,
                )

                if qualifies:
                    seen_sellers.add(s_key)
                    candidates.append({
                        "sellerKey": s_key,
                        "sellerName": listing.get("sellerName", "TCGplayer Seller"),
                        "sellerRating": listing.get("sellerRating", 100.0),
                        "sellerSales": listing.get("sellerSales", "1000+"),
                        "directSeller": bool(listing.get("directSeller")),
                        "goldSeller": bool(listing.get("goldSeller")),
                        "anchorListing": {
                            "productId": entry_pid,
                            "productName": p_name,
                            "setName": s_name,
                            "price": price,
                            "shippingPrice": float(listing.get("shippingPrice", 0.0) or listing.get("sellerShippingPrice", 0.0) or 0.0),
                            "condition": cond,
                            "printing": listing.get("printing", "Normal"),
                            "quantity": int(listing.get("quantity", 1)),
                            "marketPrice": prod_m_price,
                            "baseMarketPrice": eval_market if is_specific else (effective_anchor_baseline or prod_m_price),
                            "priceLabel": label,
                            "deltaPct": delta_pct,
                        },
                    })

                if len(candidates) >= max_candidates:
                    break
            if len(candidates) >= max_candidates:
                break

        return candidates

    def _discover_sellers_for_anchors(
        self,
        anchor_items: List[Any],
        anchor_match_mode: str = "all",
        tolerance_mode: str = "decent_10",
        allow_mp: bool = False,
        english_only: bool = True,
        max_total_candidates: int = 30,
        version_specs: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Discovers active sellers for one or more anchor cards.
        - Single anchor: discovers up to 25 sellers.
        - Multiple anchors: concurrently discovers up to 50 sellers per anchor,
          prioritizing sellers appearing across multiple anchors, then filling
          remaining slots starting from the rarest anchor card (fewest sellers).
        """
        if not anchor_items:
            return []

        def _call_anchor_discover(it: Any, max_c: int) -> List[Dict[str, Any]]:
            spec = (version_specs or {}).get(_item_slot_key(it))
            kwargs: Dict[str, Any] = {
                "anchor_card_name": getattr(it, "name", ""),
                "anchor_target_price": getattr(it, "target_price", None),
                "anchor_market_price": getattr(it, "market_price", None),
                "tolerance_mode": tolerance_mode,
                "allow_mp": allow_mp,
                "english_only": english_only,
                "max_candidates": max_c,
            }
            if spec is not None:
                kwargs["version_spec"] = spec
            return self._discover_sellers_for_anchor(**kwargs)

        if len(anchor_items) == 1:
            return _call_anchor_discover(anchor_items[0], 25)

        per_anchor_lists: List[List[Dict[str, Any]]] = []
        with ThreadPoolExecutor(max_workers=min(4, len(anchor_items))) as executor:
            futures = [
                executor.submit(_call_anchor_discover, it, 50)
                for it in anchor_items
            ]
            for f in as_completed(futures):
                try:
                    res = f.result()
                    per_anchor_lists.append(res or [])
                except Exception as err:
                    logger.debug(f"Error discovering sellers for anchor: {err}")
                    per_anchor_lists.append([])

        seller_map: Dict[str, Dict[str, Any]] = {}
        seller_counts: Dict[str, int] = {}

        # Sort anchor lists from fewest sellers (rarest) to most sellers
        per_anchor_lists.sort(key=len)

        for cand_list in per_anchor_lists:
            for cand in cand_list:
                s_key = cand.get("sellerKey")
                if not s_key:
                    continue
                if s_key not in seller_map:
                    seller_map[s_key] = cand
                    seller_counts[s_key] = 1
                else:
                    seller_counts[s_key] += 1

        if not seller_map:
            return []

        # Rank by number of anchors matched descending, preserving rarest-first tie-breaking
        ordered_keys: List[str] = []
        seen_keys: Set[str] = set()
        for s_key, _ in sorted(seller_counts.items(), key=lambda kv: kv[1], reverse=True):
            if s_key not in seen_keys:
                seen_keys.add(s_key)
                ordered_keys.append(s_key)

        return [seller_map[k] for k in ordered_keys[:max_total_candidates]]

    def _discover_sellers_for_watchlist(
        self,
        candidate_card_names: List[str],
        seed_count: int = 8,
        english_only: bool = True,
        specific_product_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Samples candidate cards across the watchlist and finds sellers that frequently
        stock these cards at competitive prices.
        """
        if not candidate_card_names and not specific_product_ids:
            return []

        term_filter: Dict[str, Any] = {"sellerStatus": "Live", "channelId": 0}
        if english_only:
            term_filter["language"] = ["English"]

        seller_frequency: Dict[str, Dict[str, Any]] = {}

        def _accumulate_products(products: List[Dict[str, Any]], ignore_reskins: bool) -> None:
            for prod in products:
                if ignore_reskins and is_reskin_tcg_product(prod):
                    continue
                for listing in prod.get("listings", []):
                    s_key = listing.get("sellerKey")
                    if not s_key:
                        continue

                    if english_only:
                        lang = listing.get("language", "English") or "English"
                        lang_abbr = (listing.get("languageAbbreviation") or "EN").upper()
                        if str(lang).strip().lower() != "english" or lang_abbr != "EN":
                            continue

                    if s_key not in seller_frequency:
                        seller_frequency[s_key] = {
                            "sellerKey": s_key,
                            "sellerName": listing.get("sellerName", "TCGplayer Seller"),
                            "sellerRating": listing.get("sellerRating", 100.0),
                            "sellerSales": listing.get("sellerSales", "1000+"),
                            "directSeller": bool(listing.get("directSeller")),
                            "goldSeller": bool(listing.get("goldSeller")),
                            "count": 0,
                        }
                    seller_frequency[s_key]["count"] += 1

        if candidate_card_names:
            # Select diverse seeds from the candidate names list
            step = max(1, len(candidate_card_names) // seed_count)
            seed_names = [candidate_card_names[i] for i in range(0, len(candidate_card_names), step)][:seed_count]
            if not seed_names:
                seed_names = candidate_card_names[:seed_count]

            clean_seeds: List[str] = []
            seen_seed_terms: Set[str] = set()
            for name in seed_names:
                for term in tcg_product_name_variants(
                    name,
                    include_treatments=True,
                    extra_aliases=UNIVERSES_WITHIN_ALIASES,
                ):
                    if term not in seen_seed_terms:
                        seen_seed_terms.add(term)
                        clean_seeds.append(term)

            if clean_seeds:
                payload = {
                    "algorithm": "sales_dismax",
                    "from": 0,
                    "size": 50,
                    "filters": {
                        "term": {
                            "productLineName": ["magic"],
                            "productTypeName": ["Cards"],
                            "productName": clean_seeds,
                        },
                        "range": {},
                        "match": {},
                    },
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

                data = self._post_json(TCG_MP_SEARCH_URL, payload)
                if data and data.get("results"):
                    _accumulate_products(data["results"][0].get("results", []), ignore_reskins=True)

        if specific_product_ids:
            pid_seeds = list(dict.fromkeys(p for p in specific_product_ids if p is not None))[:seed_count]
            if pid_seeds:
                pid_payload = {
                    "algorithm": "sales_dismax",
                    "from": 0,
                    "size": 50,
                    "filters": {
                        "term": {
                            "productLineName": ["magic"],
                            "productTypeName": ["Cards"],
                            "productId": pid_seeds,
                        },
                        "range": {},
                        "match": {},
                    },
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
                pid_data = self._post_json(TCG_MP_SEARCH_URL, pid_payload)
                if pid_data and pid_data.get("results"):
                    _accumulate_products(pid_data["results"][0].get("results", []), ignore_reskins=False)

        # Sort sellers by frequency appearance
        sorted_sellers = sorted(seller_frequency.values(), key=lambda x: x["count"], reverse=True)
        return sorted_sellers[:25]

    def _query_seller_watchlist_inventory(
        self,
        seller_key: str,
        all_card_names: List[str],
        english_only: bool = True,
        specific_product_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Queries TCGplayer for all cards in all_card_names (including ASCII-folded names and
        Borderless / Showcase / Extended Art suffixed products) and any specific_product_ids
        stocked by this sellerKey.
        Splits into chunks and paginates through totalResults.
        """
        all_products: List[Dict[str, Any]] = []
        seen_pids: Set[Any] = set()
        chunk_size = 25
        pid_chunk_size = 50
        page_size = 50
        max_pages = 10

        term_filter: Dict[str, Any] = {"sellerStatus": "Live", "channelId": 0, "sellerKey": [seller_key]}
        if english_only:
            term_filter["language"] = ["English"]

        def _query_paginated_term(filter_term: Dict[str, Any]) -> None:
            for page_idx in range(max_pages):
                offset = page_idx * page_size
                payload = {
                    "algorithm": "sales_dismax",
                    "from": offset,
                    "size": page_size,
                    "filters": {
                        "term": filter_term,
                        "range": {},
                        "match": {},
                    },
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
                    "sort": {"field": "product-sorting-name", "order": "asc"},
                }

                data = self._post_json(TCG_MP_SEARCH_URL, payload)
                if not data or not data.get("results"):
                    break
                res0 = data["results"][0]
                results = res0.get("results", []) or []
                if not results:
                    break

                for prod in results:
                    pid = prod.get("productId")
                    pid_key = _safe_int_pid(pid)
                    if pid_key is None:
                        pid_key = pid
                    if pid_key is not None:
                        if pid_key in seen_pids:
                            continue
                        seen_pids.add(pid_key)
                    all_products.append(prod)

                total_results = int(res0.get("totalResults") or 0)
                if len(results) < page_size or (offset + len(results)) >= total_results:
                    break

        for i in range(0, len(all_card_names), chunk_size):
            chunk = all_card_names[i : i + chunk_size]
            clean_chunk: List[str] = []
            seen_terms: Set[str] = set()
            for name in chunk:
                if not name:
                    continue
                for term in tcg_product_name_variants(
                    name,
                    include_treatments=True,
                    extra_aliases=UNIVERSES_WITHIN_ALIASES,
                ):
                    if term not in seen_terms:
                        seen_terms.add(term)
                        clean_chunk.append(term)
            if not clean_chunk:
                continue

            _query_paginated_term({
                "productLineName": ["magic"],
                "productTypeName": ["Cards"],
                "productName": clean_chunk,
            })

        if specific_product_ids:
            clean_pids = list(dict.fromkeys(p for p in specific_product_ids if p is not None))
            for i in range(0, len(clean_pids), pid_chunk_size):
                pid_chunk = clean_pids[i : i + pid_chunk_size]
                if not pid_chunk:
                    continue
                _query_paginated_term({
                    "productLineName": ["magic"],
                    "productTypeName": ["Cards"],
                    "productId": pid_chunk,
                })

        return all_products

    def _optimize_dollar_bundle(
        self,
        qualifying_cards: List[Dict[str, Any]],
        target_amount: float,
        bundle_type: str = "max_budget",
        required_card_id: Optional[int] = None,
        required_card_ids: Optional[Set[int]] = None,
    ) -> Tuple[List[Dict[str, Any]], float]:
        """
        Selects a subset of qualifying cards to hit or stay within target_amount.
        - 'max_budget': Greedy knapsack to maximize number of unique cards without exceeding target_amount.
        - 'min_threshold': Selects lowest-cost cards until the sum reaches at least target_amount (e.g. $5 for free shipping).
        If required_card_id or required_card_ids is provided, guarantees those cards are included first if within budget.
        """
        if not qualifying_cards or target_amount <= 0:
            return qualifying_cards, round(sum(c["price"] for c in qualifying_cards), 2)

        req_ids: Set[int] = set(required_card_ids or set())
        if required_card_id is not None:
            req_ids.add(required_card_id)

        required_cards: List[Dict[str, Any]] = []
        remaining_cards: List[Dict[str, Any]] = []
        if req_ids:
            for c in qualifying_cards:
                if c.get("id") in req_ids or c.get("productId") in req_ids or c.get("isAnchor"):
                    required_cards.append(c)
                else:
                    remaining_cards.append(c)
        else:
            remaining_cards = list(qualifying_cards)

        required_cards.sort(key=lambda c: c["price"])
        sorted_cards = sorted(remaining_cards, key=lambda c: c["price"])

        if bundle_type == "min_threshold":
            selected = []
            running_total = 0.0
            for req in required_cards:
                selected.append(req)
                running_total += req["price"]
            for card in sorted_cards:
                if running_total >= target_amount:
                    break
                selected.append(card)
                running_total += card["price"]
            return selected, round(running_total, 2)
        else:
            # max_budget
            selected = []
            running_total = 0.0
            for req in required_cards:
                if running_total + req["price"] > target_amount:
                    return [], 0.0
                selected.append(req)
                running_total += req["price"]
            for card in sorted_cards:
                if running_total + card["price"] <= target_amount:
                    selected.append(card)
                    running_total += card["price"]
            return selected, round(running_total, 2)

    def find_seller_lots(
        self,
        watchlist_items: List[Any],
        mode: str = "lots",  # 'lots' | 'anchor_card' | 'dollar_amount'
        anchor_card_id: Optional[int] = None,
        anchor_card_name: Optional[str] = None,
        anchor_card_ids: Optional[List[int]] = None,
        anchor_card_names: Optional[List[str]] = None,
        anchor_match_mode: str = "all",  # 'all' | 'any'
        min_cards: int = 5,
        price_tolerance_mode: str = "decent_10",
        max_card_price: Optional[float] = None,
        min_card_price: Optional[float] = None,
        target_bundle_amount: Optional[float] = None,
        bundle_amount_type: str = "max_budget",  # 'max_budget' | 'min_threshold'
        tag_filter: Optional[str] = None,
        allow_mp: bool = False,
        english_only: bool = True,
    ) -> Dict[str, Any]:
        """
        Main entry point for finding single-seller lots across the user's watchlist.
        """
        start_time = time.time()
        anchor_match_mode = "any" if str(anchor_match_mode or "all").strip().lower() == "any" else "all"

        # Resolve all requested anchor items (supports both single and multi-anchor inputs)
        anchor_items: List[Any] = []
        anchor_slot_keys: Set[str] = set()
        resolved_id_name_keys: Set[str] = set()
        if mode == "anchor_card":
            req_ids: List[int] = list(anchor_card_ids or [])
            if anchor_card_id is not None and anchor_card_id not in req_ids:
                req_ids.append(anchor_card_id)

            req_names: List[str] = list(anchor_card_names or [])
            if anchor_card_name and anchor_card_name not in req_names:
                req_names.append(anchor_card_name)

            item_by_id = {getattr(it, "id", None): it for it in watchlist_items if getattr(it, "id", None) is not None}
            all_by_norm: Dict[str, Any] = {}
            for it in watchlist_items:
                nm = getattr(it, "name", "")
                if nm:
                    k = card_identity_key(nm)
                    if k and (k not in all_by_norm or not _is_specific_version_item(it)):
                        all_by_norm[k] = it

            for aid in req_ids:
                it = item_by_id.get(aid)
                if it:
                    sk = _item_slot_key(it)
                    if sk not in anchor_slot_keys:
                        anchor_slot_keys.add(sk)
                        anchor_items.append(it)
                    nm_key = card_identity_key(getattr(it, "name", "") or "")
                    if nm_key:
                        resolved_id_name_keys.add(nm_key)

            for aname in req_names:
                norm_a = card_identity_key(str(aname))
                if norm_a and norm_a not in resolved_id_name_keys:
                    it = all_by_norm.get(norm_a)
                    if not it:
                        alias = UNIVERSES_WITHIN_ALIASES.get(norm_a)
                        if alias:
                            it = all_by_norm.get(card_identity_key(alias))
                    if it:
                        sk = _item_slot_key(it)
                        if sk not in anchor_slot_keys:
                            anchor_slot_keys.add(sk)
                            anchor_items.append(it)
                        resolved_id_name_keys.add(card_identity_key(getattr(it, "name", "") or "") or norm_a)

        # Build fast lookup map for WatchlistItems keyed by unique slot_key
        active_items: Dict[str, Any] = {}
        for item in watchlist_items:
            name = getattr(item, "name", "")
            if not name:
                continue
            sk = _item_slot_key(item)
            is_anchor_item = sk in anchor_slot_keys

            if not is_anchor_item:
                # Tag filter check
                if tag_filter and tag_filter.lower() != "all":
                    item_tag = (getattr(item, "tag", "") or "").strip().lower()
                    if tag_filter.lower() == "__untagged__":
                        if item_tag:
                            continue
                    elif item_tag != tag_filter.lower():
                        continue

                # Per-card dollar filter check
                ref_price = getattr(item, "lowest_in_stock_price", None) or getattr(item, "market_price", None)
                if ref_price is not None:
                    if max_card_price is not None and ref_price > max_card_price:
                        continue
                    if min_card_price is not None and ref_price < min_card_price:
                        continue

            active_items[sk] = item

        # Ensure all resolved anchors are in active_items
        for a_it in anchor_items:
            if getattr(a_it, "name", ""):
                active_items.setdefault(_item_slot_key(a_it), a_it)

        if not active_items:
            return {
                "success": True,
                "sellers": [],
                "total_sellers_found": 0,
                "scanned_cards_count": 0,
                "message": "No watchlist cards match the selected tag or price filters.",
                "duration_seconds": round(time.time() - start_time, 2),
            }

        version_specs = self._resolve_specific_version_specs(list(active_items.values()))
        any_version_slots_by_norm: Dict[str, str] = {}
        query_card_names: List[str] = []
        seen_query_names: Set[str] = set()

        for sk, it in active_items.items():
            nm = getattr(it, "name", "")
            if not nm:
                continue
            spec = version_specs.get(sk)
            if spec:
                if not spec.get("product_ids"):
                    q_nm = spec.get("flavor_name") or nm
                    if q_nm and q_nm not in seen_query_names:
                        seen_query_names.add(q_nm)
                        query_card_names.append(q_nm)
            else:
                norm = card_identity_key(nm)
                if norm:
                    any_version_slots_by_norm[norm] = sk
                if nm not in seen_query_names:
                    seen_query_names.add(nm)
                    query_card_names.append(nm)

        specific_pids: List[int] = sorted({
            pid
            for spec in version_specs.values()
            for pid in (spec.get("product_ids") or ())
            if pid is not None
        })
        scanned_cards_count = len(active_items)

        # Step 1: Discover candidate sellers
        candidate_sellers: List[Dict[str, Any]] = []

        if mode == "anchor_card" and anchor_items:
            anchor_kwargs: Dict[str, Any] = {
                "anchor_items": anchor_items,
                "anchor_match_mode": anchor_match_mode,
                "tolerance_mode": price_tolerance_mode,
                "allow_mp": allow_mp,
                "english_only": english_only,
            }
            if version_specs:
                anchor_kwargs["version_specs"] = version_specs
            candidate_sellers = self._discover_sellers_for_anchors(**anchor_kwargs)
        else:
            # Watchlist lot or dollar amount mode: discover sellers from candidate items
            disc_kwargs: Dict[str, Any] = {
                "candidate_card_names": query_card_names,
                "seed_count": 10,
                "english_only": english_only,
            }
            if specific_pids:
                disc_kwargs["specific_product_ids"] = specific_pids
            candidate_sellers = self._discover_sellers_for_watchlist(**disc_kwargs)

        if not candidate_sellers:
            return {
                "success": True,
                "sellers": [],
                "total_sellers_found": 0,
                "scanned_cards_count": scanned_cards_count,
                "message": "No active sellers found stocking candidate watchlist cards at current filters.",
                "duration_seconds": round(time.time() - start_time, 2),
            }

        # Step 2: Concurrently query all watchlist cards for candidate sellers
        qualifying_sellers = []
        near_miss_sellers = []

        def _above_sort_key(c: Dict[str, Any]) -> Tuple[int, float, float, float]:
            over_pct = c.get("overThresholdPct")
            delta_pct = c.get("deltaPct")
            over_amt = c.get("overThresholdAmt")
            pct_rank = over_pct if over_pct is not None else (delta_pct if delta_pct is not None else 999999.0)
            amt_rank = over_amt if over_amt is not None else c["price"]
            return (0 if c.get("isAnchor") else 1, pct_rank, amt_rank, c["price"])

        def process_seller(seller_info: dict) -> Optional[Tuple[str, dict]]:
            s_key = seller_info.get("sellerKey")
            if not s_key:
                return None

            inv_kwargs: Dict[str, Any] = {"english_only": english_only}
            if specific_pids:
                inv_kwargs["specific_product_ids"] = specific_pids
            products = self._query_seller_watchlist_inventory(s_key, query_card_names, **inv_kwargs)
            if not products:
                return None

            # Group products by slot_key: specific-version slots match exact printings (including reskins);
            # any-version slots match canonical card names while excluding reskins.
            products_by_slot: Dict[str, List[dict]] = {}
            for prod in products:
                prod_name = prod.get("productName", "")
                for sk, spec in version_specs.items():
                    if _product_matches_specific_version(prod, spec):
                        products_by_slot.setdefault(sk, []).append(prod)

                if is_reskin_tcg_product(prod):
                    continue

                norm_name = card_identity_key(prod_name)
                if norm_name and norm_name in any_version_slots_by_norm:
                    products_by_slot.setdefault(any_version_slots_by_norm[norm_name], []).append(prod)
                    continue

                paren_alias = extract_parenthetical_alias(prod_name)
                paren_key = card_identity_key(paren_alias) if paren_alias else ""
                if paren_key and paren_key in any_version_slots_by_norm:
                    products_by_slot.setdefault(any_version_slots_by_norm[paren_key], []).append(prod)
                    continue

                for cand_k in (norm_name, paren_key):
                    if not cand_k:
                        continue
                    alias = UNIVERSES_WITHIN_ALIASES.get(cand_k)
                    alias_key = card_identity_key(alias) if alias else ""
                    if alias_key and alias_key in any_version_slots_by_norm:
                        products_by_slot.setdefault(any_version_slots_by_norm[alias_key], []).append(prod)
                        break

            qualifying_cards = []
            above_tolerance_cards = []
            shipping_estimates = []

            # Process specific-version and anchor slots before any-version slots so duplicate
            # watchlist entries for the same card name do not double-count the same productId.
            ordered_slots = sorted(
                products_by_slot.keys(),
                key=lambda sk: (0 if sk in version_specs else 1, 0 if sk in anchor_slot_keys else 1),
            )
            claimed_specific_pids_by_norm: Dict[str, Set[int]] = {}

            for slot_key in ordered_slots:
                prod_list = products_by_slot[slot_key]
                w_item = active_items[slot_key]
                spec = version_specs.get(slot_key)
                is_specific = bool(spec)
                item_norm = card_identity_key(getattr(w_item, "name", "") or "")
                desired_finish = spec["finish"] if spec else _normalize_finish(w_item)
                t_price = getattr(w_item, "target_price", None)

                # Determine the true baseline market price for ANY regular version of this card
                baseline_market = None if is_specific else (
                    getattr(w_item, "lowest_in_stock_price", None) or getattr(w_item, "market_price", None)
                )

                candidate_qualifying = []
                candidate_above_tolerance = []

                for prod in prod_list:
                    prod_name = prod.get("productName", "")
                    stripped_prod = strip_variant_suffixes(prod_name, strip_all_parens=True) or prod_name
                    clean_name = stripped_prod.split(" // ")[0].strip()
                    prod_m_price = prod.get("marketPrice")
                    p_id = prod.get("productId")
                    p_id_int = _safe_int_pid(p_id)
                    entry_pid = p_id_int if p_id_int is not None else p_id
                    s_name = prod.get("setName", "")

                    if (not is_specific) and p_id_int is not None and p_id_int in claimed_specific_pids_by_norm.get(item_norm, set()):
                        continue

                    prod_matched_any = False
                    for l in prod.get("listings", []):
                        lang = l.get("language", "English") or "English"
                        lang_abbr = (l.get("languageAbbreviation") or "EN").upper()
                        if english_only and (str(lang).strip().lower() != "english" or lang_abbr != "EN"):
                            continue

                        cond = l.get("condition", "Near Mint")
                        if not allow_mp and cond in ("Moderately Played", "Heavily Played", "Damaged"):
                            continue

                        if is_specific:
                            if not _listing_matches_finish(l, prod, desired_finish):
                                continue
                        elif desired_finish in ("foil", "etched"):
                            if not _listing_matches_finish(l, prod, desired_finish):
                                continue

                        price = float(l.get("price", 0.0))
                        if price <= 0:
                            continue

                        # Check max/min card price filters if specified in dollar mode (anchors bypass)
                        is_anchor_card = slot_key in anchor_slot_keys
                        if not is_anchor_card:
                            if max_card_price is not None and price > max_card_price:
                                continue
                            if min_card_price is not None and price < min_card_price:
                                continue

                        prod_matched_any = True
                        ship = float(l.get("shippingPrice", 0.0) or l.get("sellerShippingPrice", 0.0) or 0.0)
                        shipping_estimates.append(ship)

                        eval_market = (prod_m_price or getattr(w_item, "market_price", None)) if is_specific else prod_m_price
                        eval_baseline = None if is_specific else baseline_market

                        qualifies, label, delta_pct = self.evaluate_listing_decent_price(
                            listing_price=price,
                            market_price=eval_market,
                            target_price=t_price,
                            tolerance_mode=price_tolerance_mode,
                            baseline_cheapest_market=eval_baseline,
                        )
                        threshold_price = self._compute_threshold_price(
                            market_price=eval_market,
                            target_price=t_price,
                            tolerance_mode=price_tolerance_mode,
                            baseline_cheapest_market=eval_baseline,
                        )
                        over_threshold_amt = (
                            round(price - threshold_price, 2)
                            if (not qualifies and threshold_price is not None and price > threshold_price)
                            else None
                        )
                        over_threshold_pct = (
                            round(((price - threshold_price) / threshold_price) * 100.0, 1)
                            if (not qualifies and threshold_price is not None and threshold_price > 0 and price > threshold_price)
                            else None
                        )

                        # Identify if this specific printing is an expensive special treatment
                        is_fancy = False if is_specific else bool(
                            prod_m_price and baseline_market and prod_m_price > baseline_market * 1.5
                        )
                        entry_base_market = eval_market if is_specific else (baseline_market or prod_m_price)

                        card_entry = {
                            "id": getattr(w_item, "id", None),
                            "name": getattr(w_item, "name", prod_name),
                            "productName": prod_name,
                            "cleanName": clean_name,
                            "setName": s_name,
                            "setCode": str(prod.get("setCode") or (spec["set_code"] if spec else "")).upper(),
                            "collectorNumber": str(
                                (prod.get("customAttributes") or {}).get("number")
                                or (spec["raw_collector_number"] if spec else "")
                            ),
                            "isSpecificVersion": is_specific,
                            "flavorName": spec.get("flavor_name") if spec else None,
                            "slotKey": slot_key,
                            "productId": entry_pid,
                            "price": price,
                            "marketPrice": prod_m_price,
                            "baseMarketPrice": entry_base_market,
                            "isFancyTreatment": is_fancy,
                            "targetPrice": t_price,
                            "thresholdPrice": threshold_price,
                            "overThresholdAmt": over_threshold_amt,
                            "overThresholdPct": over_threshold_pct,
                            "condition": cond,
                            "language": lang,
                            "languageAbbreviation": lang_abbr,
                            "printing": l.get("printing", "Normal"),
                            "quantity": int(l.get("quantity", 1)),
                            "imageUri": getattr(w_item, "image_uri", None),
                            "inBinder": bool(getattr(w_item, "in_binder", False)),
                            "binderCount": getattr(w_item, "binder_count", 0),
                            "tag": getattr(w_item, "tag", None),
                            "priceLabel": label,
                            "deltaPct": delta_pct,
                            "isAnchor": is_anchor_card,
                            "tcgplayerUrl": f"https://www.tcgplayer.com/product/{entry_pid}?seller={s_key}&page=1",
                            "storeSearchUrl": f"https://www.tcgplayer.com/search/magic/product?seller={s_key}&q={urllib.parse.quote_plus(clean_name)}&view=grid",
                        }

                        if qualifies:
                            candidate_qualifying.append(card_entry)
                        else:
                            candidate_above_tolerance.append(card_entry)

                    if is_specific and prod_matched_any and p_id_int is not None and item_norm:
                        claimed_specific_pids_by_norm.setdefault(item_norm, set()).add(p_id_int)

                if candidate_qualifying:
                    # Select the lowest-priced qualifying printing (best value for user's money)
                    best_card = min(candidate_qualifying, key=lambda c: c["price"])
                    qualifying_cards.append(best_card)
                elif candidate_above_tolerance:
                    above_tolerance_cards.append(min(candidate_above_tolerance, key=lambda c: c["price"]))

            # Sort qualifying cards (anchors first, price asc) and above-tolerance cards (anchors first, closest to threshold)
            qualifying_cards.sort(key=lambda c: (0 if c.get("isAnchor") else 1, c["price"]))
            above_tolerance_cards.sort(key=_above_sort_key)

            def _build_seller_payload(
                disp_cards: List[Dict[str, Any]],
                other_cards: List[Dict[str, Any]],
                b_info: Optional[Dict[str, Any]],
                m_anchor_count: int,
                is_near_miss: bool = False,
                miss_reason: Optional[str] = None,
            ) -> Dict[str, Any]:
                sub = sum(c["price"] for c in disp_cards)
                tot_mkt = sum(c["baseMarketPrice"] for c in disp_cards if c.get("baseMarketPrice"))
                net_sav = round(tot_mkt - sub, 2) if tot_mkt > 0 else 0.0
                sav_pct = round((net_sav / tot_mkt) * 100.0, 1) if tot_mkt > 0 and net_sav > 0 else 0.0

                est_ship = min(shipping_estimates) if shipping_estimates else 0.0
                if est_ship >= 15.0:
                    est_ship = 0.0 if seller_info.get("directSeller") else 4.99

                st_url = f"https://www.tcgplayer.com/search/magic/product?seller={s_key}&view=grid"
                search_cards = disp_cards if disp_cards else above_tolerance_cards
                s_params = [("seller", s_key), ("view", "grid")]
                for c in search_cards:
                    clean_cname = c.get("cleanName") or c["name"].split(" // ")[0].strip()
                    s_params.append(("productName", clean_cname))
                multi_url = "https://www.tcgplayer.com/search/magic/product?" + urllib.parse.urlencode(s_params)

                all_s_url = None
                if other_cards:
                    a_params = [("seller", s_key), ("view", "grid")]
                    for c in qualifying_cards:
                        clean_cname = c.get("cleanName") or c["name"].split(" // ")[0].strip()
                        a_params.append(("productName", clean_cname))
                    all_s_url = "https://www.tcgplayer.com/search/magic/product?" + urllib.parse.urlencode(a_params)

                above_sub = round(sum(c["price"] for c in above_tolerance_cards), 2)
                payload_out = {
                    "sellerKey": s_key,
                    "sellerName": seller_info.get("sellerName", "TCGplayer Seller"),
                    "sellerRating": seller_info.get("sellerRating", 100.0),
                    "sellerSales": seller_info.get("sellerSales", "1000+"),
                    "directSeller": seller_info.get("directSeller", False),
                    "goldSeller": seller_info.get("goldSeller", False),
                    "storeUrl": st_url,
                    "multiCardSearchUrl": multi_url,
                    "allCardsSearchUrl": all_s_url,
                    "qualifyingCount": len(disp_cards),
                    "subtotal": round(sub, 2),
                    "estShipping": round(est_ship, 2),
                    "landedTotal": round(sub + est_ship, 2),
                    "totalMarket": round(tot_mkt, 2),
                    "netSavings": net_sav,
                    "savingsPct": sav_pct,
                    "cards": disp_cards,
                    "otherInStockCount": len(other_cards),
                    "otherInStockCards": other_cards,
                    "allStockedCount": len(qualifying_cards),
                    "allStockedSubtotal": round(sum(c["price"] for c in qualifying_cards), 2),
                    "aboveToleranceCount": len(above_tolerance_cards),
                    "aboveToleranceSubtotal": above_sub,
                    "aboveToleranceCards": above_tolerance_cards,
                    "totalWatchlistMatchedCount": len(qualifying_cards) + len(above_tolerance_cards),
                    "matchedAnchorCount": m_anchor_count,
                    "totalAnchorCount": len(anchor_items) if mode == "anchor_card" else 0,
                    "bundleInfo": b_info,
                }
                if is_near_miss:
                    payload_out["isNearMiss"] = True
                    payload_out["missReason"] = miss_reason or "Matched watchlist cards above selected price threshold"
                return payload_out

            def _try_near_miss(reason_text: str) -> Optional[Tuple[str, dict]]:
                total_matched = len(qualifying_cards) + len(above_tolerance_cards)
                if not above_tolerance_cards or total_matched < min_cards:
                    return None
                if mode == "anchor_card" and anchor_slot_keys:
                    all_slots = {c.get("slotKey") for c in (qualifying_cards + above_tolerance_cards) if c.get("slotKey")}
                    matched_any = anchor_slot_keys & all_slots
                    if anchor_match_mode == "all":
                        if not anchor_slot_keys.issubset(all_slots):
                            return None
                    elif not matched_any:
                        return None
                    nm_anchor_cnt = len(matched_any)
                else:
                    nm_anchor_cnt = 0
                return ("near_miss", _build_seller_payload(
                    qualifying_cards,
                    [],
                    None,
                    nm_anchor_cnt,
                    is_near_miss=True,
                    miss_reason=reason_text,
                ))

            # If anchor card mode, verify anchor cards are present in qualifying cards
            matched_anchor_count = 0
            if mode == "anchor_card" and anchor_slot_keys:
                qualifying_slots = {c.get("slotKey") for c in qualifying_cards if c.get("slotKey")}
                matched_anchors = anchor_slot_keys & qualifying_slots
                matched_anchor_count = len(matched_anchors)
                if anchor_match_mode == "all":
                    if not anchor_slot_keys.issubset(qualifying_slots):
                        return _try_near_miss("Anchor card(s) stocked above selected price threshold")
                else:
                    if matched_anchor_count == 0:
                        return _try_near_miss("Anchor card(s) stocked above selected price threshold")

            # Check min_cards threshold
            if len(qualifying_cards) < min_cards:
                return _try_near_miss(
                    f"{len(qualifying_cards)}/{min_cards} at threshold + {len(above_tolerance_cards)} over threshold"
                )

            bundle_info = None
            display_cards = qualifying_cards
            other_in_stock_cards = []

            # If target bundle amount is configured, optimize and enforce constraints on the bundle
            if target_bundle_amount and target_bundle_amount > 0:
                required_ids = (
                    {getattr(it, "id", None) for it in anchor_items if getattr(it, "id", None) is not None}
                    if (mode == "anchor_card" and anchor_items)
                    else None
                )
                b_cards, b_total = self._optimize_dollar_bundle(
                    qualifying_cards=qualifying_cards,
                    target_amount=target_bundle_amount,
                    bundle_type=bundle_amount_type,
                    required_card_ids=required_ids,
                )

                # Validation: Does the optimized bundle satisfy the user's constraints?
                if len(b_cards) < min_cards:
                    # Seller cannot supply the requested min_cards within the target budget/threshold
                    return _try_near_miss("Could not fit min cards within target bundle budget")

                if bundle_amount_type == "max_budget" and b_total > target_bundle_amount:
                    return _try_near_miss("Bundle total exceeds max budget cap")

                if bundle_amount_type == "min_threshold" and b_total < target_bundle_amount:
                    return _try_near_miss("Qualifying cards below minimum spend goal")

                bundle_info = {
                    "cards": b_cards,
                    "count": len(b_cards),
                    "total": b_total,
                    "targetAmount": target_bundle_amount,
                    "bundleType": bundle_amount_type,
                }

                # Primary presentation and purchase target becomes the optimized bundle
                display_cards = b_cards
                b_keys = {(c.get("slotKey"), c.get("productId")) for c in b_cards}
                other_in_stock_cards = [c for c in qualifying_cards if (c.get("slotKey"), c.get("productId")) not in b_keys]

            return ("qualifying", _build_seller_payload(
                display_cards,
                other_in_stock_cards,
                bundle_info,
                matched_anchor_count,
                is_near_miss=False,
            ))

        # Concurrently evaluate candidate sellers (5 worker threads)
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(process_seller, s) for s in candidate_sellers]
            for f in as_completed(futures):
                try:
                    res = f.result()
                    if res:
                        kind, payload_res = res
                        if kind == "qualifying":
                            qualifying_sellers.append(payload_res)
                        elif kind == "near_miss":
                            near_miss_sellers.append(payload_res)
                except Exception as err:
                    logger.debug(f"Error evaluating seller: {err}")

        # Sort sellers: prioritize matchedAnchorCount when multi-anchor, then qualifyingCount, then netSavings
        qualifying_sellers.sort(
            key=lambda x: (
                x.get("matchedAnchorCount", 0) if (mode == "anchor_card" and len(anchor_items) > 1) else 0,
                x["qualifyingCount"],
                x["netSavings"],
            ),
            reverse=True,
        )

        near_miss_sellers.sort(
            key=lambda x: (
                x.get("matchedAnchorCount", 0) if (mode == "anchor_card" and len(anchor_items) > 1) else 0,
                x["qualifyingCount"],
                x["totalWatchlistMatchedCount"],
            ),
            reverse=True,
        )
        near_miss_capped = near_miss_sellers[:10]
        total_above_matches = sum(s.get("aboveToleranceCount", 0) for s in qualifying_sellers)

        elapsed = round(time.time() - start_time, 2)
        return {
            "success": True,
            "sellers": qualifying_sellers,
            "total_sellers_found": len(qualifying_sellers),
            "near_miss_sellers": near_miss_capped,
            "total_near_miss_found": len(near_miss_sellers),
            "total_above_tolerance_matches": total_above_matches,
            "scanned_cards_count": scanned_cards_count,
            "duration_seconds": elapsed,
            "mode": mode,
            "anchor_match_mode": anchor_match_mode if mode == "anchor_card" else None,
            "anchor_count": len(anchor_items) if mode == "anchor_card" else 0,
            "min_cards": min_cards,
            "tolerance_mode": price_tolerance_mode,
            "english_only": english_only,
        }
