import logging
import re
import threading
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

logger = logging.getLogger(__name__)

MIGHTY_MEEPLE_BASE = "https://mightymeeple.com"
BINDERPOS_PORTAL_BASE = "https://portal.binderpos.com"
MIGHTY_MEEPLE_STORE_ID = "7b044554-df1f-4771-a58e-39092834f726"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

# Junk terms indicating non-playable single items or merchandise on Mighty Meeple
JUNK_TERMS = [
    "art card",
    "art series",
    "artist card",
    "token",
    "playmat",
    "sleeve",
    "sleeves",
    "deck box",
    "binder",
    "booster pack",
    "booster box",
    "collector booster",
    "bundle",
    "display",
    "case",
    "draft pack",
]


def normalize_card_text(text: str) -> str:
    """Normalizes card names and titles to lowercase ASCII with uniform whitespace."""
    if not text:
        return ""
    # Strip diacritics and accents (e.g. Dáin -> Dain)
    norm = unicodedata.normalize("NFKD", text).encode("ASCII", "ignore").decode("utf-8")
    # Replace non-alphanumeric characters with spaces
    cleaned = re.sub(r"[^\w\s]", " ", norm.lower())
    return " ".join(cleaned.split())


def extract_base_name_from_title(title: str) -> str:
    """
    Extracts the base card name from Mighty Meeple product titles:
    e.g. 'The One Ring (Borderless) [The Hobbit]' -> 'The One Ring'
    """
    # Remove bracketed set info: [The Lord of the Rings: Tales of Middle-Earth]
    t = re.sub(r"\[.*?\]", "", title or "")
    # Remove parenthesized variant info: (Borderless), (Extended Art), (Showcase)
    t = re.sub(r"\(.*?\)", "", t)
    return t.strip()


def _extract_bracket_set(title: str) -> str:
    """Extracts the bracketed set name from a Mighty Meeple product title, if present."""
    if not title:
        return ""
    matches = re.findall(r"\[([^\]]+)\]", title)
    return matches[-1].strip() if matches else ""


def _is_japanese_product_title(title: str) -> bool:
    low = (title or "").lower()
    return "(japanese" in low or "japanese " in low or "[jpn]" in low


def _set_matches_product(
    title: str,
    handle: str,
    target_set_name: str,
    target_set_code: str,
) -> bool:
    """
    Checks whether a Mighty Meeple product's bracketed set or handle matches the target
    Scryfall set name or set code, normalizing punctuation/colons (e.g. Scryfall's
    'The Hobbit Eternal' matches '[The Hobbit: Eternal-Legal]', and 'Secrets of Strixhaven
    Mystical Archive' matches '[Secrets of Strixhaven: Mystical Archive]').
    """
    title_low = (title or "").lower()
    handle_low = (handle or "").lower()
    bracket_raw = _extract_bracket_set(title)
    bracket_norm = normalize_card_text(bracket_raw)
    title_norm = normalize_card_text(title)

    norm_set_name = normalize_card_text(target_set_name)
    code_low = (target_set_code or "").strip().lower()

    if norm_set_name:
        if bracket_norm:
            if norm_set_name in bracket_norm or bracket_norm in norm_set_name:
                return True
            # Handle Commander <-> Eternal / Eternal-Legal naming split across Scryfall & BinderPOS
            base_target = re.sub(r"\b(commander|eternal legal|eternal)\b", "", norm_set_name).strip()
            base_bracket = re.sub(r"\b(commander|eternal legal|eternal)\b", "", bracket_norm).strip()
            if (
                base_target
                and base_target == base_bracket
                and any(k in norm_set_name for k in ("commander", "eternal"))
                and any(k in bracket_norm for k in ("commander", "eternal"))
            ):
                return True
        elif norm_set_name in title_norm:
            return True

        slug_set = norm_set_name.replace(" ", "-")
        if slug_set and slug_set in handle_low:
            return True

    if code_low:
        allowed_codes = {code_low, f"p{code_low}"}
        if len(code_low) >= 4 and code_low.startswith("p"):
            allowed_codes.add(code_low[1:])
        if bracket_norm and bracket_norm in allowed_codes:
            return True
        for c in allowed_codes:
            if f"[{c}]" in title_low:
                return True
            if handle_low.endswith(f"-{c}"):
                return True

    return False


class MightyMeepleProvider:
    """Live stock and price scanner targeting Mighty Meeple (BinderPOS/Shopify backend)."""

    def __init__(self, session=None):
        self._custom_session = session
        self._thread_local = threading.local()
        try:
            from curl_cffi import requests as cffi_requests  # noqa: F401
            self.is_cffi = session is None
        except ImportError:
            self.is_cffi = False

    def _create_session(self):
        try:
            from curl_cffi import requests as cffi_requests
            sess = cffi_requests.Session(impersonate="chrome120")
            logger.debug("MightyMeepleProvider initialized thread-local curl_cffi session.")
            return sess
        except ImportError:
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "en-US,en;q=0.9",
            })
            logger.debug("MightyMeepleProvider initialized thread-local requests.Session.")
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

    def search_card(
        self,
        card_name: str,
        set_name: str | None = None,
        set_code: str | None = None,
        collector_number: str | None = None,
        finish: str = "nonfoil",
        fast_mode: bool = False,
        max_seconds: float | None = None,
    ) -> dict:
        """
        Searches Mighty Meeple inventory for card, checks condition variants and stock.
        Accurately pairs specific card variants using SKU and collector number.
        Returns a normalized vendor price dict.
        """
        if not card_name:
            return self._empty_result(card_name)

        deadline = (
            time.monotonic() + max_seconds
            if max_seconds is not None
            else (time.monotonic() + 5.0 if fast_mode else None)
        )
        cf_state = {"blocked_count": 0, "suggest_blocked": False}

        # Normalize card name and extract primary face (stripping any variant/set tags for suggest queries)
        raw_base_name = extract_base_name_from_title(card_name) or card_name
        clean_name = unicodedata.normalize("NFKD", raw_base_name).encode("ASCII", "ignore").decode("utf-8").strip()
        primary_name = clean_name.split(" // ")[0].strip()
        raw_primary_accented = raw_base_name.split(" // ")[0].strip()

        fallback_search_url = f"{MIGHTY_MEEPLE_BASE}/search?q={urllib.parse.quote_plus(primary_name or clean_name)}&type=product"

        try:
            seen_handles: set[str] = set()
            products: list[dict] = []

            def _add_prods(items: list[dict]) -> int:
                added = 0
                for p in items:
                    h = p.get("handle")
                    if h and h not in seen_handles:
                        seen_handles.add(h)
                        products.append(p)
                        added += 1
                return added

            def _run_suggest(query_str: str, extra_params: str = "") -> list[dict]:
                if cf_state["suggest_blocked"]:
                    return []
                if deadline is not None and time.monotonic() >= deadline - 0.4:
                    return []
                req_timeout = 4.0 if fast_mode else 8.0
                if deadline is not None:
                    req_timeout = min(req_timeout, max(1.0, deadline - time.monotonic()))
                url = (
                    f"{MIGHTY_MEEPLE_BASE}/search/suggest.json"
                    f"?q={urllib.parse.quote_plus(query_str)}&resources[type]=product&resources[limit]=10{extra_params}"
                )
                return self._fetch_suggest_products(url, timeout=req_timeout, cf_state=cf_state)

            is_specific = bool(set_code and set_code.strip().upper() not in ("", "ANY"))
            sku_pinpointed = False

            # 1a. Direct SKU Predictive Search when set_code + collector_number are known.
            # BinderPOS formats SKUs as '{SET}-{CN}-{LANG}-{FIN}-{COND}' (e.g. 'SPG-44-EN-NF-1', 'HOC-95-EN-NF-1').
            # Querying variants.sku bypasses Shopify's 10-product cap on popular card names.
            if is_specific and collector_number:
                clean_sc = set_code.strip().upper()
                clean_cn = str(collector_number).strip().lower()
                is_promo_suffix = clean_cn.endswith(("p", "s"))
                base_cn = clean_cn.rstrip("ps")
                unpadded_cn = base_cn.lstrip("0") or base_cn

                sc_forms = [clean_sc]
                if len(clean_sc) >= 4 and clean_sc.startswith("P"):
                    sc_forms.append(clean_sc[1:])
                cn_forms = [unpadded_cn]
                if base_cn != unpadded_cn:
                    cn_forms.append(base_cn)

                for sc_f in sc_forms:
                    for cn_f in cn_forms:
                        if not cn_f:
                            continue
                        sku_hits = _run_suggest(
                            f"{sc_f}-{cn_f}-",
                            "&resources[options][fields]=variants.sku",
                        )
                        valid_sku_hits = [
                            p for p in sku_hits
                            if self._is_card_name_match(p.get("title", ""), raw_base_name)
                            or self._is_card_name_match(p.get("title", ""), primary_name)
                        ]
                        if valid_sku_hits:
                            _add_prods(valid_sku_hits)
                            wants_promo_q = (
                                is_promo_suffix
                                or (len(clean_sc) >= 4 and clean_sc.startswith("P"))
                                or ("promo" in (set_name or "").lower())
                            )
                            has_non_promo_hit = any(
                                not any(pk in (hp.get("title") or "").lower() for pk in ("promo pack", "prerelease", "promos]"))
                                for hp in valid_sku_hits
                            )
                            if not is_promo_suffix and (wants_promo_q or has_non_promo_hit):
                                sku_pinpointed = True
                            break
                    if sku_pinpointed:
                        break

            # 1b. Title-scoped Predictive Search (in-stock first, then all printings).
            # Shopify suggest.json hard-caps results at 10; querying unavailable_products=hide first
            # ensures in-stock Borderless/Showcase printings aren't pushed past slot 10 by OOS printings.
            quoted_q = f'"{primary_name}"'
            raw_instock = []
            raw_all = []
            if not sku_pinpointed:
                raw_instock = _run_suggest(
                    quoted_q,
                    "&resources[options][fields]=title&resources[options][unavailable_products]=hide",
                )
                _add_prods(raw_instock)

                valid_instock = [
                    p for p in products
                    if bool(p.get("available", False))
                    and (
                        self._is_card_name_match(p.get("title", ""), raw_base_name)
                        or self._is_card_name_match(p.get("title", ""), primary_name)
                    )
                ]

                # For Any-Version lookups, if unavailable_products=hide already returned valid in-stock
                # printings (and didn't hit Shopify's 10-item cap), skip the redundant OOS query to
                # conserve Shopify rate-limit budget.
                need_all_query = is_specific or not valid_instock or len(raw_instock) >= 10
                if need_all_query:
                    raw_all = _run_suggest(
                        quoted_q,
                        "&resources[options][fields]=title&resources[options][unavailable_products]=last",
                    )
                    _add_prods(raw_all)

                # Fallback if accented spelling is needed and ASCII returned no valid card-name matches
                valid_so_far = [
                    p for p in products
                    if self._is_card_name_match(p.get("title", ""), raw_base_name)
                    or self._is_card_name_match(p.get("title", ""), primary_name)
                ]
                if not valid_so_far and raw_primary_accented != primary_name:
                    _add_prods(
                        _run_suggest(
                            f'"{raw_primary_accented}"',
                            "&resources[options][fields]=title&resources[options][unavailable_products]=last",
                        )
                    )
                    valid_so_far = [
                        p for p in products
                        if self._is_card_name_match(p.get("title", ""), raw_base_name)
                        or self._is_card_name_match(p.get("title", ""), primary_name)
                    ]

                # 1c. Supplement with targeted Borderless / Showcase / Extended Art title queries when
                # Shopify's 10-result cap was saturated (e.g. 'Solitude' crowded by 'Guardian of Solitude',
                # or popular staples with >10 printings) or caller explicitly named a treatment.
                explicit_var = next(
                    (kw for kw in ("Borderless", "Showcase", "Extended Art", "Retro") if kw.lower() in card_name.lower()),
                    None,
                )
                cap_saturated = len(raw_all) >= 10 or len(raw_instock) >= 10
                has_instock_valid = any(bool(p.get("available", False)) for p in valid_so_far)

                if explicit_var:
                    _add_prods(
                        _run_suggest(
                            f'"{primary_name}" {explicit_var}',
                            "&resources[options][fields]=title&resources[options][unavailable_products]=last",
                        )
                    )
                elif cap_saturated and (is_specific or not has_instock_valid):
                    variant_terms = ("Borderless", "Showcase") if fast_mode else ("Borderless", "Showcase", "Extended Art")
                    for v_term in variant_terms:
                        _add_prods(
                            _run_suggest(
                                f'"{primary_name}" {v_term}',
                                "&resources[options][fields]=title&resources[options][unavailable_products]=last",
                            )
                        )

            if not products:
                return self._empty_result(card_name, fallback_search_url)

            # 2. Strictly filter products to match card name and specific variant / set
            candidate_products = self._filter_products(
                products=products,
                card_name=card_name,
                set_name=set_name,
                set_code=set_code,
                collector_number=collector_number,
                fast_mode=fast_mode,
                deadline=deadline,
                cf_state=cf_state,
            )
            # If collector_number is provided and multiple candidate products exist, narrow down by SKU
            if collector_number and len(candidate_products) > 1:
                target_cn = str(collector_number).strip().lower()
                base_cn = target_cn.rstrip("ps")
                cf_limit = 1 if fast_mode else 2
                sku_probe_cap = 8 if fast_mode else 15

                def product_matches_target_sku(prod_item: dict) -> bool:
                    if deadline is not None and time.monotonic() >= deadline - 0.3:
                        return False
                    if cf_state.get("blocked_count", 0) >= cf_limit:
                        return False
                    p_handle = prod_item.get("handle", "")
                    v_list = self._get_product_variants(
                        p_handle,
                        fast_mode=fast_mode,
                        deadline=deadline,
                        cf_state=cf_state,
                    )
                    for v in v_list:
                        sku = (v.get("sku") or "").lower()
                        if target_cn.endswith("p") and (f"-{base_cn}-promo" in sku or f"-{target_cn}-" in sku):
                            return True
                        elif target_cn.endswith("s") and (f"-{base_cn}-prerelease" in sku or f"-{target_cn}-" in sku):
                            return True
                        elif f"-{target_cn}-" in sku or sku.endswith(f"-{target_cn}"):
                            return True
                    return False

                sku_candidates = [
                    p for p in candidate_products[:sku_probe_cap]
                    if product_matches_target_sku(p)
                ]
                if sku_candidates:
                    candidate_products = sku_candidates

            if not candidate_products:
                return self._empty_result(card_name, fallback_search_url)

            in_stock_matches = []
            out_of_stock_matches = []
            finish_clean = (finish or "nonfoil").lower().strip()
            if finish_clean == "any":
                is_foil_target = None
            else:
                is_foil_target = finish_clean in ("foil", "etched")

            checked_count = 0
            empty_fetches = 0
            max_candidates = 5 if fast_mode else 10
            max_empty_fetches = 2 if fast_mode else 3
            cf_limit = 1 if fast_mode else 2

            for idx, prod in enumerate(candidate_products):
                if checked_count >= max_candidates or empty_fetches >= max_empty_fetches:
                    break
                if cf_state.get("blocked_count", 0) >= cf_limit:
                    break
                if deadline is not None and time.monotonic() >= deadline - 0.3:
                    break

                is_prod_avail = bool(prod.get("available", False))
                # Stop checking if we already found valid in-stock match(es) and reached out-of-stock candidates
                if in_stock_matches and not is_prod_avail:
                    break
                # Avoid burning Shopify .js rate limits on out-of-stock products:
                # check at most 1 OOS candidate for reference pricing (0 if fast_mode or already rate-limited).
                if not in_stock_matches and not is_prod_avail:
                    if fast_mode or cf_state.get("blocked_count", 0) > 0 or len(out_of_stock_matches) >= 1:
                        break

                handle = prod.get("handle")
                if not fast_mode and idx > 0 and handle and handle not in MightyMeepleProvider._variant_cache:
                    time.sleep(0.25)
                prod_url = prod.get("url") or f"/products/{handle}"
                if not prod_url.startswith("http"):
                    prod_url = f"{MIGHTY_MEEPLE_BASE}{prod_url}"

                # Query product detail json for exact variants
                checked_count += 1
                variants = self._get_product_variants(
                    handle,
                    fast_mode=fast_mode,
                    deadline=deadline,
                    cf_state=cf_state,
                )
                if not variants:
                    empty_fetches += 1
                    logger.debug(f"No variant data fetched for {handle}; skipping candidate.")
                    continue

                # Match variants by finish and condition
                matched = self._match_variant(variants, is_foil_target)
                if matched:
                    matched["product_url"] = prod_url
                    if matched.get("in_stock") and matched.get("price", 0) > 0:
                        in_stock_matches.append(matched)
                    else:
                        out_of_stock_matches.append(matched)

            if in_stock_matches:
                in_stock_matches.sort(key=lambda m: m["price"])
                return in_stock_matches[0]

            if out_of_stock_matches:
                # Prefer out-of-stock matches that have a recorded positive price, sorted by lowest price
                priced_oos = [m for m in out_of_stock_matches if m.get("price", 0) > 0]
                if priced_oos:
                    priced_oos.sort(key=lambda m: m["price"])
                    return priced_oos[0]
                return out_of_stock_matches[0]

            # Fallback referencing the first valid matched product when variant .js fetch was unavailable/rate-limited
            first_prod = candidate_products[0]
            first_url = first_prod.get("url") or f"/products/{first_prod.get('handle', '')}"
            if not first_url.startswith("http"):
                first_url = f"{MIGHTY_MEEPLE_BASE}{first_url}"

            raw_p_min = first_prod.get("price") or first_prod.get("price_min") or "0.00"
            raw_p_max = first_prod.get("price_max") or "0.00"
            try:
                p_min = float(raw_p_min)
            except (ValueError, TypeError):
                p_min = 0.0
            try:
                p_max = float(raw_p_max)
            except (ValueError, TypeError):
                p_max = 0.0

            first_avail = bool(first_prod.get("available", False))
            if first_avail:
                # Shopify suggest.json explicitly reports available=True when at least one variant is in stock.
                # Respect finish preference when possible via product tags; estimate LP/NM price instead of
                # reporting the Damaged price_min (which on BinderPOS is 50% of NM) to avoid false low-price alerts.
                tags_low = {str(t).strip().lower() for t in (first_prod.get("tags") or [])}
                title_low = (first_prod.get("title") or "").lower()
                finish_ok = True
                if is_foil_target is True and tags_low and "foil" not in tags_low and "foil" not in title_low:
                    finish_ok = False
                elif is_foil_target is False and "foil" in title_low and "normal" not in tags_low:
                    finish_ok = False

                if finish_ok:
                    if p_min > 0 and p_max > p_min:
                        est_price = min(p_max, round(p_min * 1.9, 2))
                    else:
                        est_price = round(p_min or p_max, 2)
                    return {
                        "vendor_name": "Mighty Meeple",
                        "price": est_price,
                        "condition": "In Stock",
                        "in_stock": True,
                        "product_url": first_url,
                    }

            return {
                "vendor_name": "Mighty Meeple",
                "price": round(p_min, 2),
                "condition": "NM",
                "in_stock": False,
                "product_url": first_url,
            }

        except Exception as e:
            logger.error(f"Error checking Mighty Meeple for '{card_name}': {e}")
            return self._empty_result(card_name, fallback_search_url)

    def _fetch_suggest_products(
        self,
        url: str,
        timeout: float = 8.0,
        cf_state: dict | None = None,
    ) -> list[dict]:
        """Fetches product suggestions from Mighty Meeple Shopify suggest endpoint."""
        try:
            resp = self.session.get(url, timeout=max(1.0, float(timeout)))
            if self._is_cloudflare_challenge(resp):
                logger.warning(f"Cloudflare/bot challenge on suggest query: {url}")
                if cf_state is not None:
                    cf_state["suggest_blocked"] = True
                return []
            if resp.status_code == 200:
                data = resp.json()
                if "resources" in data and "results" in data["resources"]:
                    return data["resources"]["results"].get("products", [])
                elif "products" in data:
                    return data["products"]
        except Exception as e:
            logger.debug(f"Failed suggest query to {url}: {e}")
        return []

    _variant_cache: dict[str, tuple[float, list[dict]]] = {}
    _VARIANT_CACHE_TTL: float = 1800.0  # 30 minutes
    _supported_games_cache: tuple[float, list[dict]] | None = None
    _variant_fetch_lock = threading.Lock()
    _last_variant_fetch_ts: float = 0.0

    @staticmethod
    def _is_cloudflare_challenge(resp) -> bool:
        """Detects if response is a Cloudflare managed challenge or rate-limiting block."""
        if resp is None:
            return True
        if resp.status_code in (403, 429, 503):
            return True
        if hasattr(resp, "headers") and "cf-mitigated" in resp.headers:
            return True
        text = getattr(resp, "text", "") or ""
        return (
            "Just a moment..." in text
            or "challenge-platform" in text
            or "cf-chl-widget" in text
            or "Verifying your connection..." in text
        )

    def _get_product_variants(
        self,
        handle: str,
        fast_mode: bool = False,
        deadline: float | None = None,
        cf_state: dict | None = None,
    ) -> list[dict]:
        """Fetches Shopify product variant details via .js endpoint with TTL caching and bounded backoff."""
        if not handle:
            return []
        cached_entry = MightyMeepleProvider._variant_cache.get(handle)
        if cached_entry is not None:
            if isinstance(cached_entry, tuple) and len(cached_entry) == 2 and isinstance(cached_entry[0], float):
                ts, cached_variants = cached_entry
                if (time.monotonic() - ts) < MightyMeepleProvider._VARIANT_CACHE_TTL:
                    return cached_variants
                MightyMeepleProvider._variant_cache.pop(handle, None)
            else:
                return cached_entry

        if deadline is not None and (deadline - time.monotonic()) <= 0.3:
            return []

        max_attempts = 2
        cf_limit = 2

        for attempt in range(max_attempts):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.3:
                    return []
                req_timeout = min(4.0 if fast_mode else 8.0, max(1.0, remaining))
            else:
                req_timeout = 4.0 if fast_mode else 8.0

            # Polite global pacing across worker threads to avoid Shopify HTTP 429 bursts
            with MightyMeepleProvider._variant_fetch_lock:
                now_ts = time.monotonic()
                gap = now_ts - MightyMeepleProvider._last_variant_fetch_ts
                if gap < 0.25:
                    wait_pad = 0.25 - gap
                    if deadline is None or now_ts + wait_pad < deadline - 0.3:
                        time.sleep(wait_pad)
                MightyMeepleProvider._last_variant_fetch_ts = time.monotonic()

            try:
                url = f"{MIGHTY_MEEPLE_BASE}/products/{handle}.js"
                r = self.session.get(url, timeout=req_timeout)
                if self._is_cloudflare_challenge(r):
                    if cf_state is not None:
                        cf_state["blocked_count"] = cf_state.get("blocked_count", 0) + 1
                    retry_sec = 1.2
                    if hasattr(r, "headers") and "Retry-After" in r.headers:
                        try:
                            retry_sec = float(r.headers["Retry-After"])
                        except (ValueError, TypeError):
                            pass
                    retry_sec = min(2.5, max(0.8, retry_sec))
                    logger.warning(
                        f"Mighty Meeple Cloudflare/rate challenge (HTTP {getattr(r, 'status_code', 'N/A')}) on {handle} (attempt {attempt+1}/{max_attempts})"
                    )
                    sleep_sec = min(2.5, retry_sec * (attempt + 1))
                    if (
                        (cf_state is not None and cf_state.get("blocked_count", 0) >= cf_limit)
                        or (attempt + 1 >= max_attempts)
                        or (deadline is not None and time.monotonic() + sleep_sec >= deadline - 0.3)
                    ):
                        return []
                    time.sleep(sleep_sec)
                    continue

                if r.status_code == 200:
                    try:
                        data = r.json()
                        variants = data.get("variants", [])
                        if variants:
                            if len(MightyMeepleProvider._variant_cache) >= 2000:
                                for old_k in list(MightyMeepleProvider._variant_cache.keys())[:500]:
                                    MightyMeepleProvider._variant_cache.pop(old_k, None)
                            MightyMeepleProvider._variant_cache[handle] = (time.monotonic(), variants)
                            return variants
                    except Exception as json_err:
                        logger.debug(f"JSON decode error on {handle}: {json_err}")
                elif r.status_code == 429:
                    if cf_state is not None:
                        cf_state["blocked_count"] = cf_state.get("blocked_count", 0) + 1
                    if fast_mode or attempt + 1 >= max_attempts:
                        return []
                    sleep_sec = min(3.0, 2.0 * (attempt + 1))
                    if deadline is not None and time.monotonic() + sleep_sec >= deadline:
                        return []
                    time.sleep(sleep_sec)
            except Exception as e:
                logger.debug(f"Attempt {attempt+1} failed to fetch variants for handle {handle}: {e}")
                if fast_mode or attempt + 1 >= max_attempts:
                    return []
                if deadline is not None and time.monotonic() + 0.5 >= deadline:
                    return []
                time.sleep(0.5)
        return []

    def _is_card_name_match(self, title: str, card_name: str) -> bool:
        """Determines if a Mighty Meeple product title genuinely matches the target card name."""
        norm_target = normalize_card_text(card_name)
        if not norm_target:
            return False

        norm_title = normalize_card_text(title)

        # Exclude junk / non-playable products unless target card name contains that term (whole word matching)
        for jt in JUNK_TERMS:
            jt_norm = normalize_card_text(jt)
            if re.search(r"\b" + re.escape(jt_norm) + r"\b", norm_title):
                if not re.search(r"\b" + re.escape(jt_norm) + r"\b", norm_target):
                    return False

        # Extract base card name by stripping set brackets [ ] and variant parentheses ( )
        base = extract_base_name_from_title(title)
        if not base:
            return False
        norm_base = normalize_card_text(base)

        # 1. Exact match on extracted base card name
        if norm_base == norm_target:
            return True

        # 2. Alt-names / UB skins (e.g. 'Zidane Tribal - Ragavan, Nimble Pilferer', 'Zilortha, Strength Incarnate - Godzilla...')
        if any(sep in base for sep in (" - ", " — ", " – ")):
            parts = [normalize_card_text(p) for p in re.split(r"\s+[-—–]\s+", base) if p.strip()]
            if norm_target in parts:
                return True

        # 3. Double-faced / Split cards / Adventures / Flip cards
        title_faces = [normalize_card_text(f) for f in re.split(r"/+", base) if f.strip()]
        if norm_target in title_faces:
            return True

        if "//" in card_name or "/" in card_name:
            target_faces = [normalize_card_text(f) for f in re.split(r"/+", card_name) if f.strip()]
            if target_faces == title_faces:
                return True
            if len(target_faces) > 1 and len(title_faces) == 1 and title_faces[0] == target_faces[0]:
                return True

        return False

    def _filter_products(
        self,
        products: list[dict],
        card_name: str,
        set_name: str | None,
        set_code: str | None,
        collector_number: str | None = None,
        fast_mode: bool = False,
        deadline: float | None = None,
        cf_state: dict | None = None,
    ) -> list[dict]:
        """
        Filters products strictly matching card name, with high-precision variant matching
        via SKU, collector number, promo types, and set name.
        """
        base_card_name = extract_base_name_from_title(card_name) or card_name
        primary_name = base_card_name.split(" // ")[0].strip()
        wants_japanese = any(k in (card_name or "").lower() or k in (set_name or "").lower() for k in ("japanese", "jpn"))

        # Step 1: Filter products that genuinely match the card name
        valid_name_products = []
        for p in products:
            title = p.get("title", "")
            if (
                self._is_card_name_match(title, card_name)
                or self._is_card_name_match(title, base_card_name)
                or self._is_card_name_match(title, primary_name)
            ):
                valid_name_products.append(p)

        if not valid_name_products:
            return []

        # If Any Version: prioritize in-stock English playable printings (including Borderless & Showcase!)
        is_any = not set_code or set_code.strip().upper() in ("ANY", "")
        if is_any:
            def _any_sort_key(p):
                avail = bool(p.get("available", False))
                title = (p.get("title") or "")
                title_low = title.lower()
                is_jp = (not wants_japanese) and _is_japanese_product_title(title)
                is_extreme = any(k in title_low for k in ("serialized", "oversized", "world championship", "gold-bordered"))
                try:
                    p_num = float(p.get("price") or p.get("price_min") or 999999.0)
                except (ValueError, TypeError):
                    p_num = 999999.0
                return (not avail, is_jp, is_extreme, p_num)
            return sorted(valid_name_products, key=_any_sort_key)

        target_set_code = (set_code or "").upper().strip()
        target_coll_num = str(collector_number or "").lower().strip() if collector_number else ""
        target_coll_digits = re.sub(r"[^\d]", "", target_coll_num)
        target_coll_unpadded = target_coll_digits.lstrip("0") or target_coll_digits
        target_set_name = (set_name or "").lower().strip()
        wants_promo = (
            target_coll_num.endswith(("p", "s"))
            or (len(target_set_code) >= 4 and target_set_code.startswith("P"))
            or ("promo" in target_set_name or "prerelease" in target_set_name)
        )

        # Prioritize candidates whose title or handle matches target set name/code
        # (and rank exact set brackets ahead of '[... Promos]' sub-sets unless a promo was requested)
        if target_set_name or target_set_code:
            norm_target_set = normalize_card_text(target_set_name)

            def _set_match_priority(p):
                title = p.get("title") or ""
                title_low = title.lower()
                handle = p.get("handle") or ""
                matched = _set_matches_product(title, handle, target_set_name, target_set_code)
                bracket_norm = normalize_card_text(_extract_bracket_set(title))
                exact_bracket = bool(norm_target_set and bracket_norm == norm_target_set)
                is_unwanted_promo = (not wants_promo) and any(
                    pk in title_low for pk in ("promo pack", "prerelease", "promos]")
                )
                is_jp = (not wants_japanese) and _is_japanese_product_title(title)
                return (not matched, is_unwanted_promo, not exact_bracket, is_jp)

            valid_name_products = sorted(valid_name_products, key=_set_match_priority)

        # Step 2: Specific Version Matching via SKU (Highest Precision)
        local_variants: dict[str, list[dict]] = {}
        max_sku_probes = 8 if fast_mode else 15
        cf_limit = 1 if fast_mode else 2
        if target_set_code and target_coll_num:
            for idx, p in enumerate(valid_name_products[:max_sku_probes]):
                if deadline is not None and time.monotonic() >= deadline - 0.3:
                    break
                if cf_state is not None and cf_state.get("blocked_count", 0) >= cf_limit:
                    break
                handle = p.get("handle")
                if not fast_mode and idx > 0 and handle and handle not in MightyMeepleProvider._variant_cache:
                    time.sleep(0.25)
                variants = self._get_product_variants(
                    handle,
                    fast_mode=fast_mode,
                    deadline=deadline,
                    cf_state=cf_state,
                )
                if handle:
                    local_variants[handle] = variants
                title_lower = p.get("title", "").lower()
                for v in variants:
                    sku = (v.get("sku") or "").upper()
                    if not sku:
                        continue
                    sku_lower = sku.lower()
                    if not wants_promo and (
                        "promo pack" in title_lower
                        or "promo-pack" in sku_lower
                        or "prerelease" in title_lower
                        or "prerelease" in sku_lower
                    ):
                        continue
                    sku_parts = sku.split("-")
                    if len(sku_parts) >= 2:
                        sku_set = sku_parts[0]
                        sku_num = sku_parts[1].lower()
                        sku_num_unpadded = sku_num.lstrip("0") or sku_num

                        set_matches = (
                            sku_set == target_set_code
                            or (target_set_code.startswith("P") and sku_set == target_set_code)
                            or (sku_set.startswith("P") and sku_set[1:] == target_set_code)
                            or (target_set_code.startswith("P") and target_set_code[1:] == sku_set)
                        )

                        if set_matches:
                            if sku_num == target_coll_num:
                                if "promo pack" in title_lower and target_coll_num.endswith("s"):
                                    continue
                                if "prerelease" in title_lower and target_coll_num.endswith("p"):
                                    continue
                                return [p]

                            if target_coll_digits and (sku_num == target_coll_digits or sku_num_unpadded == target_coll_unpadded):
                                if target_coll_num.endswith("p") and ("promo-pack" in sku_lower or "promo pack" in title_lower):
                                    return [p]
                                elif target_coll_num.endswith("s") and ("prerelease" in sku_lower or "prerelease" in title_lower):
                                    return [p]
                                elif not target_coll_num.endswith("p") and not target_coll_num.endswith("s"):
                                    return [p]

            # Step 2b: Substring SKU matching with promo guards
            for p in valid_name_products[:max_sku_probes]:
                handle = p.get("handle")
                if handle and handle in local_variants:
                    variants = local_variants[handle]
                else:
                    if deadline is not None and time.monotonic() >= deadline - 0.3:
                        break
                    if cf_state is not None and cf_state.get("blocked_count", 0) >= cf_limit:
                        break
                    variants = self._get_product_variants(
                        handle,
                        fast_mode=fast_mode,
                        deadline=deadline,
                        cf_state=cf_state,
                    )
                    if handle:
                        local_variants[handle] = variants
                title_lower = p.get("title", "").lower()
                for v in variants:
                    sku = (v.get("sku") or "").upper()
                    if not sku:
                        continue
                    sku_lower = sku.lower()
                    if not wants_promo and (
                        "promo pack" in title_lower
                        or "promo-pack" in sku_lower
                        or "prerelease" in title_lower
                        or "prerelease" in sku_lower
                    ):
                        continue
                    if f"{target_set_code}-{target_coll_num.upper()}-" in f"{sku}-":
                        return [p]
                    for cand_digits in dict.fromkeys([target_coll_digits, target_coll_unpadded]):
                        if cand_digits and f"{target_set_code}-{cand_digits}-" in f"{sku}-":
                            if target_coll_num.endswith("p") and ("promo-pack" in sku_lower or "promo pack" in title_lower):
                                return [p]
                            elif target_coll_num.endswith("s") and ("prerelease" in sku_lower or "prerelease" in title_lower):
                                return [p]
                            elif not target_coll_num.endswith("p") and not target_coll_num.endswith("s"):
                                return [p]

        # Step 3: Description HTML match (contains collector number in table)
        if target_coll_num:
            for p in valid_name_products:
                desc = (p.get("description") or "").lower()
                if f"<td>{target_coll_num}</td>" in desc or f"<td>#{target_coll_num}</td>" in desc:
                    return [p]

        # Step 4: Normalized set matching by title brackets [Set Name] or [SET_CODE]
        set_matched = []
        for p in valid_name_products:
            title = p.get("title") or ""
            handle = p.get("handle") or ""
            if not wants_japanese and _is_japanese_product_title(title):
                continue
            if _set_matches_product(title, handle, target_set_name, target_set_code):
                set_matched.append(p)

        if set_matched:
            return set_matched

        # When a specific set was requested, do NOT fall back to products that explicitly
        # carry a bracketed [Different Set] tag (prevents MH2 -> MH3 or HOC -> LTR mixups),
        # and do NOT fall back to a different printing of the same set whose SKU already
        # proved a different collector number (e.g. HOB #8 matching HOB #91 if name collided).
        unbracketed = []
        for p in valid_name_products:
            title = p.get("title") or ""
            if not wants_japanese and _is_japanese_product_title(title):
                continue
            if _extract_bracket_set(title):
                continue
            unbracketed.append(p)
        return unbracketed

    def _match_variant(self, variants: list[dict], is_foil_target: bool | None = None) -> dict | None:
        """
        Picks the best variant according to finish and condition priority:
        1. In-stock matching finish: selects the lowest condition in stock (and lowest price:
           Damaged -> HP -> MP -> LP -> NM).
        2. Out-of-stock matching finish: defaults to the lowest positive price out-of-stock variant
           (or NM reference variant).
        """
        if not variants:
            return None

        in_stock_variants = []
        out_of_stock_variants = []

        for v in variants:
            title = v.get("title", "") or v.get("name", "")
            title_lower = title.lower()
            is_foil = "foil" in title_lower
            is_available = bool(v.get("available", False))

            # Filter finish compatibility (if is_foil_target is None, accept any finish)
            if is_foil_target is not None and is_foil_target != is_foil:
                continue

            price_cents = v.get("price", 0)
            price_dollars = price_cents / 100.0 if isinstance(price_cents, (int, float)) else 0.0

            # Condition ranking (lower rank = lower condition)
            # 0: Damaged, 1: HP, 2: MP/Played, 3: LP, 4: NM
            if "damaged" in title_lower or "dmg" in title_lower:
                cond_rank = 0
                cond_label = "Damaged"
            elif "heavily played" in title_lower or "hp" in title_lower:
                cond_rank = 1
                cond_label = "HP"
            elif "moderately played" in title_lower or "mp" in title_lower:
                cond_rank = 2
                cond_label = "MP"
            elif "lightly played" in title_lower or "lp" in title_lower:
                cond_rank = 3
                cond_label = "LP"
            elif "near mint" in title_lower or "nm" in title_lower:
                cond_rank = 4
                cond_label = "NM"
            else:
                cond_rank = 2
                cond_label = "Played"

            finish_label = "Foil" if is_foil else ""
            full_cond = f"{cond_label} {finish_label}".strip()

            entry = {
                "price": price_dollars,
                "condition": full_cond,
                "cond_rank": cond_rank,
                "in_stock": is_available,
            }

            if is_available and price_dollars > 0:
                in_stock_variants.append(entry)
            else:
                out_of_stock_variants.append(entry)

        # 1. If in-stock variants exist, pick the lowest condition in stock (and lowest price)
        if in_stock_variants:
            in_stock_variants.sort(key=lambda item: (item["cond_rank"], item["price"]))
            best = in_stock_variants[0]
            return {
                "vendor_name": "Mighty Meeple",
                "price": round(best["price"], 2),
                "condition": best["condition"],
                "in_stock": True,
            }

        # 2. If only out-of-stock variants exist, pick the standard NM variant or lowest positive price
        if out_of_stock_variants:
            priced_oos = [item for item in out_of_stock_variants if item["price"] > 0]
            if priced_oos:
                nm_oos = [item for item in priced_oos if item["cond_rank"] == 4]
                if nm_oos:
                    nm_oos.sort(key=lambda item: item["price"])
                    best = nm_oos[0]
                else:
                    priced_oos.sort(key=lambda item: item["price"])
                    best = priced_oos[0]
            else:
                best = out_of_stock_variants[0]

            return {
                "vendor_name": "Mighty Meeple",
                "price": round(best["price"], 2),
                "condition": best["condition"],
                "in_stock": False,
            }

        return None

    def _empty_result(self, card_name: str, url: str | None = None) -> dict:
        """Returns empty/out-of-stock response."""
        encoded = urllib.parse.quote_plus(card_name) if card_name else ""
        return {
            "vendor_name": "Mighty Meeple",
            "price": 0.0,
            "condition": "NM",
            "in_stock": False,
            "product_url": url or f"{MIGHTY_MEEPLE_BASE}/search?q={encoded}&type=product",
        }

    # =========================================================================
    # Buylist Intelligence & Pricing API Methods (BinderPOS Portal)
    # =========================================================================

    def search_buylist(
        self,
        query: str,
        set_name: str | None = None,
        game: str = "mtg",
        limit: int = 20,
        offset: int = 0,
    ) -> dict:
        """
        Queries Mighty Meeple's live BinderPOS buylist catalog.
        Returns matched cards with complete condition, finish, cash & credit variant prices.
        """
        if not query or not str(query).strip():
            return {"items": [], "total": 0}

        clean_query = str(query).strip()
        url = f"{BINDERPOS_PORTAL_BASE}/external/shopify/{MIGHTY_MEEPLE_STORE_ID}/cards/{game or 'mtg'}"
        params = {
            "keyword": clean_query,
            "limit": max(1, min(50, limit)),
            "offset": max(0, offset),
        }
        if set_name and str(set_name).strip():
            params["setName"] = str(set_name).strip()

        try:
            resp = self.session.get(url, params=params, timeout=12)
            if resp.status_code != 200:
                logger.warning(f"Mighty Meeple buylist query '{query}' returned HTTP {resp.status_code}")
                return {"items": [], "total": 0, "error": f"HTTP {resp.status_code}"}

            raw_list = resp.json()
            if not isinstance(raw_list, list):
                return {"items": [], "total": 0}

            items = []
            for raw in raw_list:
                parsed_variants = []
                for v in raw.get("variants", []):
                    cond_name = v.get("variantName", "Near Mint")
                    for bt in v.get("cardBuylistTypes", []):
                        finish_type = bt.get("type") or bt.get("legacyType") or "Normal"
                        parsed_variants.append({
                            "variant_id": bt.get("productVariantId"),
                            "condition": cond_name,
                            "finish": finish_type,
                            "store_sell_price": round(float(bt.get("storeSellPrice", 0.0) or 0.0), 2),
                            "cash_price": round(float(bt.get("buyPrice", 0.0) or 0.0), 2),
                            "credit_price": round(float(bt.get("creditBuyPrice", 0.0) or 0.0), 2),
                            "max_quantity": int(bt.get("maxPurchaseQuantity", 0) or 0),
                            "can_purchase_overstock": bool(bt.get("canPurchaseOverstock", False)),
                            "overstock_cash_price": round(float(bt.get("overStockBuyPrice", 0.0) or 0.0), 2),
                            "overstock_credit_price": round(float(bt.get("creditOverstockBuyPrice", 0.0) or 0.0), 2),
                        })

                # Compute convenient default quotes for LP and NM
                default_lp = self._find_variant_quote(parsed_variants, condition="Lightly Played")
                default_nm = self._find_variant_quote(parsed_variants, condition="Near Mint")

                items.append({
                    "id": raw.get("id"),
                    "card_name": raw.get("cardName") or clean_query,
                    "set_name": raw.get("setName") or "Unknown Set",
                    "rarity": (raw.get("rarity") or "").lower(),
                    "game": raw.get("gameName") or raw.get("game") or "Magic: The Gathering",
                    "game_id": raw.get("gameId") or (game or "mtg"),
                    "image_url": raw.get("imageUrl") or "",
                    "variants": parsed_variants,
                    # Defaults
                    "default_lp_credit": default_lp["credit_price"] if default_lp else (default_nm["credit_price"] if default_nm else 0.0),
                    "default_lp_cash": default_lp["cash_price"] if default_lp else (default_nm["cash_price"] if default_nm else 0.0),
                    "default_nm_credit": default_nm["credit_price"] if default_nm else 0.0,
                    "default_nm_cash": default_nm["cash_price"] if default_nm else 0.0,
                    "default_sell_price": default_lp["store_sell_price"] if default_lp else (default_nm["store_sell_price"] if default_nm else 0.0),
                    "default_max_qty": default_lp["max_quantity"] if default_lp else (default_nm["max_quantity"] if default_nm else 0),
                })

            return {"items": items, "total": len(items)}

        except Exception as e:
            logger.error(f"Error querying Mighty Meeple buylist for '{query}': {e}")
            return {"items": [], "total": 0, "error": str(e)}

    def _find_variant_quote(
        self,
        variants: list[dict],
        condition: str = "Lightly Played",
        finish: str = "nonfoil",
    ) -> dict | None:
        """Helper to find the best matching variant quote by condition and finish."""
        if not variants:
            return None

        cond_clean = (condition or "Lightly Played").lower().strip()
        is_foil_target = (finish or "nonfoil").lower().strip() in ("foil", "etched")

        # 1. Exact condition and exact finish match
        for v in variants:
            v_cond = v.get("condition", "").lower()
            v_foil = "foil" in v.get("finish", "").lower() or "etched" in v.get("finish", "").lower()
            if (cond_clean in v_cond or (cond_clean == "lp" and "light" in v_cond) or (cond_clean == "nm" and "near" in v_cond)) and (v_foil == is_foil_target):
                return v

        # 2. Condition match with any finish
        for v in variants:
            v_cond = v.get("condition", "").lower()
            if cond_clean in v_cond or (cond_clean == "lp" and "light" in v_cond) or (cond_clean == "nm" and "near" in v_cond):
                return v

        # 3. Fallback to first non-zero variant
        for v in variants:
            if v.get("credit_price", 0) > 0 or v.get("cash_price", 0) > 0:
                return v

        return variants[0] if variants else None

    def bulk_buylist_lookup(
        self,
        card_names: list[str],
        default_condition: str = "Lightly Played",
        default_payout: str = "credit",
        finish: str = "nonfoil",
        game: str = "mtg",
        max_workers: int = 6,
    ) -> dict:
        """
        Executes concurrent buylist price lookups across a manifest of card names.
        Structures total valuation (defaulting to LP Store Credit) and individual quotes.
        """
        if not card_names:
            return {
                "quotes": [],
                "summary": {
                    "total_cards": 0,
                    "matched_count": 0,
                    "unmatched_count": 0,
                    "total_credit_value": 0.0,
                    "total_cash_value": 0.0,
                    "total_sell_value": 0.0,
                    "default_condition": default_condition,
                    "default_payout": default_payout,
                },
            }

        # Deduplicate names preserving order
        unique_names = []
        seen = set()
        for name in card_names:
            clean = str(name).strip().strip("\"'").strip()
            if clean and clean.lower() not in seen:
                seen.add(clean.lower())
                unique_names.append(clean)

        raw_results = {}
        with ThreadPoolExecutor(max_workers=min(max_workers, 8)) as executor:
            future_to_name = {
                executor.submit(self.search_buylist, name, None, game, 10, 0): name
                for name in unique_names
            }
            for future in as_completed(future_to_name):
                name = future_to_name[future]
                try:
                    res = future.result()
                    raw_results[name] = res.get("items", [])
                except Exception as e:
                    logger.error(f"Buylist bulk worker error on '{name}': {e}")
                    raw_results[name] = []

        quotes = []
        total_credit = 0.0
        total_cash = 0.0
        total_sell = 0.0
        matched_count = 0
        unmatched_count = 0

        for name in unique_names:
            items = raw_results.get(name, [])
            if not items:
                unmatched_count += 1
                quotes.append({
                    "requested_name": name,
                    "matched": False,
                    "card_name": name,
                    "set_name": "Not Found",
                    "rarity": "",
                    "image_url": "",
                    "condition": default_condition,
                    "finish": finish,
                    "credit_price": 0.0,
                    "cash_price": 0.0,
                    "store_sell_price": 0.0,
                    "max_quantity": 0,
                    "prints_count": 0,
                    "all_prints": [],
                })
                continue

            primary_name = name.split(" // ")[0].strip()
            # Filter buylist items to those that genuinely match the card name
            matching_items = [
                itm for itm in items
                if self._is_card_name_match(itm.get("card_name", ""), name)
                or (primary_name and self._is_card_name_match(itm.get("card_name", ""), primary_name))
            ]

            if not matching_items:
                unmatched_count += 1
                quotes.append({
                    "requested_name": name,
                    "matched": False,
                    "card_name": name,
                    "set_name": "Not Found",
                    "rarity": "",
                    "image_url": "",
                    "condition": default_condition,
                    "finish": finish,
                    "credit_price": 0.0,
                    "cash_price": 0.0,
                    "store_sell_price": 0.0,
                    "max_quantity": 0,
                    "prints_count": 0,
                    "all_prints": [],
                })
                continue

            best_card = matching_items[0]

            matched_count += 1
            v_match = self._find_variant_quote(best_card.get("variants", []), condition=default_condition, finish=finish)
            c_price = v_match.get("credit_price", 0.0) if v_match else 0.0
            k_price = v_match.get("cash_price", 0.0) if v_match else 0.0
            s_price = v_match.get("store_sell_price", 0.0) if v_match else 0.0
            m_qty = v_match.get("max_quantity", 0) if v_match else 0

            total_credit += c_price
            total_cash += k_price
            total_sell += s_price

            quotes.append({
                "requested_name": name,
                "matched": True,
                "card_name": best_card.get("card_name"),
                "set_name": best_card.get("set_name"),
                "rarity": best_card.get("rarity"),
                "image_url": best_card.get("image_url"),
                "condition": v_match.get("condition", default_condition) if v_match else default_condition,
                "finish": v_match.get("finish", finish) if v_match else finish,
                "credit_price": c_price,
                "cash_price": k_price,
                "store_sell_price": s_price,
                "max_quantity": m_qty,
                "prints_count": len(matching_items),
                "all_prints": matching_items,
            })

        return {
            "quotes": quotes,
            "summary": {
                "total_cards": len(unique_names),
                "matched_count": matched_count,
                "unmatched_count": unmatched_count,
                "total_credit_value": round(total_credit, 2),
                "total_cash_value": round(total_cash, 2),
                "total_sell_value": round(total_sell, 2),
                "default_condition": default_condition,
                "default_payout": default_payout,
            },
        }

    def get_supported_games(self) -> list[dict]:
        """Fetches supported card game ecosystems from BinderPOS (cached 1h)."""
        now = time.monotonic()
        cached = MightyMeepleProvider._supported_games_cache
        if cached and (now - cached[0]) < 3600.0:
            return cached[1]
        try:
            url = f"{BINDERPOS_PORTAL_BASE}/external/shopify/{MIGHTY_MEEPLE_STORE_ID}/supportedGames"
            resp = self.session.get(url, timeout=8)
            if resp.status_code == 200:
                raw = resp.json()
                if isinstance(raw, list):
                    clean = []
                    for g in raw:
                        gid = g.get("gameId")
                        gname = g.get("gameName") or gid
                        if gid and not gid.endswith("s"):  # Filter internal suffix aliases
                            clean.append({"game_id": gid, "game_name": gname})
                    if clean:
                        MightyMeepleProvider._supported_games_cache = (now, clean)
                    return clean
        except Exception as e:
            logger.debug(f"Failed to fetch supported buylist games: {e}")

        # Fallback standard games
        return [
            {"game_id": "mtg", "game_name": "Magic: The Gathering"},
            {"game_id": "pokemon", "game_name": "Pokémon"},
            {"game_id": "lor", "game_name": "Disney Lorcana"},
            {"game_id": "yugioh", "game_name": "Yu-Gi-Oh!"},
            {"game_id": "one", "game_name": "One Piece"},
            {"game_id": "swu", "game_name": "Star Wars: Unlimited"},
            {"game_id": "fleshAndBlood", "game_name": "Flesh and Blood"},
        ]

    def get_buylist_sets(self, game: str = "mtg") -> list[str]:
        """Fetches all valid set names for a given game from BinderPOS."""
        try:
            url = f"{BINDERPOS_PORTAL_BASE}/api/cards/{game or 'mtg'}/sets"
            resp = self.session.get(url, timeout=8)
            if resp.status_code == 200:
                sets = resp.json()
                if isinstance(sets, list):
                    return sorted([str(s).strip() for s in sets if s and str(s).strip()])
        except Exception as e:
            logger.debug(f"Failed to fetch buylist sets for {game}: {e}")
        return []

