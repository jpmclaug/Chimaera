import logging
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
import requests
from card_utils import fix_mojibake, strip_accents, strip_variant_suffixes, get_card_match_keys, normalize_card_name

logger = logging.getLogger(__name__)

SCRYFALL_BASE_URL = "https://api.scryfall.com"
DEFAULT_USER_AGENT = "Chimera-MTGTracker/1.0 (Contact: support@chimera.local)"


class _TTLCache:
    """Thread-safe bounded OrderedDict cache with TTL eviction and dict-compatible interface."""

    def __init__(self, maxsize: int = 3000, ttl_seconds: float = 1800.0):
        self._data: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._lock = threading.Lock()

    def get(self, key: str, default=None):
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return default
            if (now - entry[0]) > self._ttl:
                del self._data[key]
                return default
            self._data.move_to_end(key)
            return entry[1]

    def __contains__(self, key: str) -> bool:
        return self.get(key) is not None

    def __getitem__(self, key: str):
        val = self.get(key)
        if val is None:
            raise KeyError(key)
        return val

    def __setitem__(self, key: str, value: dict):
        now = time.monotonic()
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (now, value)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def clear(self):
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


class ScryfallProvider:
    """Scryfall API client for MTG card metadata, autocomplete, prints, and TCGplayer pricing."""

    def __init__(self, session=None):
        self._custom_session = session
        self._thread_local = threading.local()

    @property
    def session(self):
        if self._custom_session is not None:
            return self._custom_session
        sess = getattr(self._thread_local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "application/json;q=0.9,*/*;q=0.8",
            })
            self._thread_local.session = sess
        return sess

    @session.setter
    def session(self, value):
        self._custom_session = value

    _last_request_time: float = 0.0
    _rate_lock = threading.Lock()
    _card_cache = _TTLCache(maxsize=3500, ttl_seconds=1800.0)
    _id_cache = _TTLCache(maxsize=2000, ttl_seconds=1800.0)
    _prints_cache: dict[str, tuple[float, list[dict]]] = {}
    _PRINTS_CACHE_TTL: float = 600.0
    _PRINTS_CACHE_MAX: int = 256
    _cache_lock = threading.Lock()

    def _request(self, method: str, url: str, **kwargs):
        """Dispatches HTTP requests to Scryfall with thread-safe 100ms pacing and automatic 429 backoff."""
        for attempt in range(3):
            with ScryfallProvider._rate_lock:
                elapsed = time.time() - ScryfallProvider._last_request_time
                if elapsed < 0.1:
                    time.sleep(0.1 - elapsed)
                ScryfallProvider._last_request_time = time.time()

            if method.lower() == "post":
                resp = self.session.post(url, **kwargs)
            else:
                resp = self.session.get(url, **kwargs)

            if resp.status_code == 429:
                wait_time = 1.0 * (attempt + 1)
                req_timeout = kwargs.get("timeout")
                if req_timeout is not None and wait_time >= req_timeout:
                    return resp
                logger.warning(f"Scryfall 429 rate limit hit for {url}. Pausing {wait_time}s (attempt {attempt + 1}/3)...")
                time.sleep(wait_time)
                continue
            return resp

        return resp

    _sets_cache: dict[str, str] = {
        "ema": "Eternal Masters",
        "lrw": "Lorwyn",
        "khc": "Kaldheim Commander",
        "c14": "Commander 2014",
        "c15": "Commander 2015",
        "c16": "Commander 2016",
        "c17": "Commander 2017",
        "c18": "Commander 2018",
        "c19": "Commander 2019",
        "c20": "Commander 2020",
        "c21": "Commander 2021",
        "j22": "Jumpstart 2022",
        "jmp": "Jumpstart",
        "cmr": "Commander Legends",
        "clb": "Commander Legends: Battle for Baldur's Gate",
        "mh1": "Modern Horizons",
        "mh2": "Modern Horizons 2",
        "mh3": "Modern Horizons 3",
        "2xm": "Double Masters",
        "2x2": "Double Masters 2022",
        "dmr": "Dominaria Remastered",
        "rvr": "Ravnica Remastered",
    }

    def get_set_name(self, set_code: str) -> str | None:
        """Resolves 3-letter set code to full set name (e.g. EMA -> 'Eternal Masters')."""
        if not set_code:
            return None
        code_lower = set_code.lower().strip()
        if code_lower in ScryfallProvider._sets_cache:
            return ScryfallProvider._sets_cache[code_lower]

        try:
            url = f"{SCRYFALL_BASE_URL}/sets"
            resp = self._request("get", url, timeout=8)
            if resp.status_code == 200:
                data = resp.json().get("data", [])
                for s in data:
                    if s.get("code") and s.get("name"):
                        ScryfallProvider._sets_cache[s["code"].lower()] = s["name"]
        except Exception as e:
            logger.error(f"Error fetching Scryfall sets: {e}")
        return ScryfallProvider._sets_cache.get(code_lower)

    def autocomplete(self, query: str) -> list[str]:
        """Returns list of card name suggestions from Scryfall with prefix/annotation sanitization and fuzzy fallback."""
        if not query or len(query.strip()) < 2:
            return []

        clean_q = fix_mojibake(str(query)).strip()
        # Strip leading counts: "1x Sol Ring" -> "Sol Ring"
        clean_q = re.sub(r"^\s*\d+\s*[xX]?\s+", "", clean_q).strip()
        # Strip set/parentheses: "Sol Ring (C21)" -> "Sol Ring"
        clean_q = re.sub(r"\[.*?\]|\(.*?\)", "", clean_q).strip()
        # Strip trailing numbers: "Sol Ring 249" -> "Sol Ring"
        clean_q = re.sub(r"\s*#?\d+\s*$", "", clean_q).strip()

        q_to_try = []
        if clean_q and len(clean_q) >= 2:
            q_to_try.append(clean_q)
            t_clean = clean_q.title()
            if t_clean != clean_q and t_clean not in q_to_try:
                q_to_try.append(t_clean)
        raw_trimmed = query.strip()
        if raw_trimmed not in q_to_try and len(raw_trimmed) >= 2:
            q_to_try.append(raw_trimmed)
            t_raw = raw_trimmed.title()
            if t_raw not in q_to_try:
                q_to_try.append(t_raw)

        for q in q_to_try:
            try:
                url = f"{SCRYFALL_BASE_URL}/cards/autocomplete"
                response = self._request("get", url, params={"q": q}, timeout=6)
                if response.status_code == 200:
                    data = response.json()
                    suggestions = data.get("data", [])
                    if suggestions:
                        return suggestions
            except Exception as e:
                logger.debug(f"Error querying Scryfall autocomplete for '{q}': {e}")

        # Exact and Fuzzy named fallback if autocomplete yielded nothing and query has 3+ chars
        target = clean_q or query.strip()
        if len(target) >= 3:
            named_targets = [target]
            t_target = target.title()
            if t_target != target:
                named_targets.append(t_target)
            for t in named_targets:
                try:
                    url = f"{SCRYFALL_BASE_URL}/cards/named"
                    # Try exact named first (higher CDN cache hit rate)
                    response = self._request("get", url, params={"exact": t}, timeout=6)
                    if response.status_code == 200:
                        card = response.json()
                        c_name = card.get("name")
                        if c_name:
                            return [c_name]
                    # Try fuzzy named second
                    response = self._request("get", url, params={"fuzzy": t}, timeout=6)
                    if response.status_code == 200:
                        card = response.json()
                        c_name = card.get("name")
                        if c_name:
                            return [c_name]
                except Exception as e:
                    logger.debug(f"Error querying Scryfall named for '{t}': {e}")

        return []

    def get_card_by_id(self, scryfall_id: str) -> dict | None:
        """Fetches full card object from Scryfall by unique ID (with short TTL caching)."""
        if not scryfall_id:
            return None

        cached = ScryfallProvider._id_cache.get(scryfall_id)
        if cached is not None:
            return cached

        try:
            url = f"{SCRYFALL_BASE_URL}/cards/{scryfall_id}"
            response = self._request("get", url, timeout=8)
            if response.status_code == 200:
                data = response.json()
                ScryfallProvider._id_cache[scryfall_id] = data
                return data
            logger.warning(f"Scryfall card lookup failed for ID {scryfall_id} (status: {response.status_code})")
        except Exception as e:
            logger.error(f"Error fetching card by ID {scryfall_id}: {e}")
        return None

    def prefetch_cards_by_ids(self, scryfall_ids: list[str], timeout: float = 15.0) -> None:
        """Batch-prefetches up to 75 Scryfall IDs per POST /cards/collection request into _id_cache."""
        unique_ids = [sid for sid in dict.fromkeys(scryfall_ids) if sid and ScryfallProvider._id_cache.get(sid) is None]
        if not unique_ids:
            return
        for i in range(0, len(unique_ids), 75):
            chunk = unique_ids[i:i + 75]
            try:
                resp = self._request(
                    "post",
                    f"{SCRYFALL_BASE_URL}/cards/collection",
                    json={"identifiers": [{"id": sid} for sid in chunk]},
                    headers={"Content-Type": "application/json"},
                    timeout=timeout,
                )
                if resp is not None and resp.status_code == 200:
                    for card in resp.json().get("data", []):
                        cid = card.get("id")
                        if cid:
                            ScryfallProvider._id_cache[cid] = card
            except Exception as e:
                logger.debug(f"Scryfall ID batch prefetch failed: {e}")

    def _format_card_object(self, card: dict) -> dict:
        """Standardizes Scryfall card JSON into Chimaera card dictionary."""
        image_uri = None
        small_image_uri = None
        art_crop_uri = None
        mana_cost = card.get("mana_cost", "")
        type_line = card.get("type_line", "")
        oracle_text = card.get("oracle_text", "")

        if "image_uris" in card and card["image_uris"]:
            image_uri = card["image_uris"].get("normal")
            small_image_uri = card["image_uris"].get("small")
            art_crop_uri = card["image_uris"].get("art_crop")
        elif "card_faces" in card and card["card_faces"]:
            first_face = card["card_faces"][0]
            if "image_uris" in first_face and first_face["image_uris"]:
                image_uri = first_face["image_uris"].get("normal")
                small_image_uri = first_face["image_uris"].get("small")
                art_crop_uri = first_face["image_uris"].get("art_crop")
            if not mana_cost and first_face.get("mana_cost"):
                mana_cost = first_face.get("mana_cost")
            if not type_line and first_face.get("type_line"):
                type_line = first_face.get("type_line")
            if not oracle_text and first_face.get("oracle_text"):
                oracle_text = first_face.get("oracle_text")

        return {
            "id": card.get("id"),
            "name": card.get("name"),
            "set_code": card.get("set", "").upper(),
            "set_name": card.get("set_name", ""),
            "collector_number": card.get("collector_number", ""),
            "mana_cost": mana_cost,
            "cmc": card.get("cmc", 0),
            "type_line": type_line,
            "oracle_text": oracle_text,
            "colors": card.get("colors", []),
            "color_identity": card.get("color_identity", []),
            "rarity": card.get("rarity", ""),
            "image_uri": image_uri,
            "small_image_uri": small_image_uri,
            "art_crop_uri": art_crop_uri,
            "prices": card.get("prices", {}),
            "tcgplayer_url": card.get("purchase_uris", {}).get("tcgplayer"),
            "card_faces": card.get("card_faces", []),
            "produced_mana": card.get("produced_mana", []),
            "keywords": card.get("keywords", []),
            "legalities": card.get("legalities", {}),
        }

    @staticmethod
    def is_pauper_legal(card_meta: dict) -> bool:
        """
        Determines if a card is legal in Pauper Commander 99-card deck.
        Checks Scryfall's paupercommander legality ('legal') or common rarity.
        Rhystic Study, Mystic Remora, and ante/conspiracy cards are banned.
        """
        if not card_meta:
            return False
        legalities = card_meta.get("legalities", {})
        pdh_leg = legalities.get("paupercommander")
        if pdh_leg == "legal":
            return True
        if pdh_leg in ("banned", "not_legal"):
            return False
        # Fallback if legalities map is absent: check rarity and banlist
        rarity = (card_meta.get("rarity") or "").lower()
        name = (card_meta.get("name") or "").strip().lower()
        if " // " in name:
            name = name.split(" // ")[0].strip()
        if name in ("rhystic study", "mystic remora", "stone-throwing devils", "pradesh gypsies"):
            return False
        return rarity == "common"

    def _index_card_in_map(self, found_map: dict[str, dict], formatted: dict, extra_names: list[str] = None):
        """Indexes formatted card into found_map under multiple canonical and unaccented match keys."""
        c_name = formatted.get("name", "")
        if not c_name:
            return

        keys = get_card_match_keys(c_name)
        if extra_names:
            for extra in extra_names:
                if extra:
                    keys.update(get_card_match_keys(extra))

        for k in keys:
            found_map[k] = formatted
            ScryfallProvider._card_cache[k] = formatted

    def get_card_named(self, card_name: str) -> dict | None:
        """Fetches canonical card object from Scryfall by card name with accent, DFC, Title Case, and fuzzy fallbacks."""
        if not card_name:
            return None

        # Check in-memory card cache first
        raw_key = card_name.lower().strip()
        if raw_key in ScryfallProvider._card_cache:
            return ScryfallProvider._card_cache[raw_key]

        clean_name = fix_mojibake(str(card_name)).strip()
        if not clean_name:
            return None

        clean_key = clean_name.lower()
        if clean_key in ScryfallProvider._card_cache:
            return ScryfallProvider._card_cache[clean_key]

        stripped_name = strip_variant_suffixes(clean_name)
        if stripped_name and stripped_name.lower() in ScryfallProvider._card_cache:
            cached = ScryfallProvider._card_cache[stripped_name.lower()]
            self._index_card_in_map(ScryfallProvider._card_cache, cached, extra_names=[card_name, clean_name])
            return cached

        url = f"{SCRYFALL_BASE_URL}/cards/named"

        # 1. Build exact match candidates (clean name, variant-stripped, Title Case, unaccented, DFC front face)
        exact_candidates = []
        base_forms = [clean_name]
        if stripped_name and stripped_name not in base_forms:
            base_forms.append(stripped_name)

        for form in base_forms:
            for n in [form, form.title()]:
                if n and n not in exact_candidates:
                    exact_candidates.append(n)

            ascii_form = strip_accents(form)
            for n in [ascii_form, ascii_form.title()]:
                if n and n not in exact_candidates:
                    exact_candidates.append(n)

            if " // " in form:
                front = form.split(" // ")[0].strip()
                front_ascii = strip_accents(front)
                for n in [front, front.title(), front_ascii, front_ascii.title()]:
                    if n and n not in exact_candidates:
                        exact_candidates.append(n)

        for cand in exact_candidates:
            try:
                response = self._request("get", url, params={"exact": cand}, timeout=8)
                if response.status_code == 200:
                    formatted = self._format_card_object(response.json())
                    self._index_card_in_map(
                        ScryfallProvider._card_cache,
                        formatted,
                        extra_names=[card_name, clean_name, stripped_name],
                    )
                    return formatted
            except Exception as e:
                logger.debug(f"Scryfall exact named lookup error for '{cand}': {e}")

        # 2. Try fuzzy match as fallback
        fuzzy_candidates = []
        for form in base_forms:
            for n in [form, form.title(), strip_accents(form)]:
                if n and n not in fuzzy_candidates:
                    fuzzy_candidates.append(n)
            if " // " in form:
                front = form.split(" // ")[0].strip()
                for n in [front, front.title(), strip_accents(front)]:
                    if n and n not in fuzzy_candidates:
                        fuzzy_candidates.append(n)

        for cand in fuzzy_candidates:
            try:
                response = self._request("get", url, params={"fuzzy": cand}, timeout=8)
                if response.status_code == 200:
                    formatted = self._format_card_object(response.json())
                    self._index_card_in_map(
                        ScryfallProvider._card_cache,
                        formatted,
                        extra_names=[card_name, clean_name, stripped_name],
                    )
                    return formatted
            except Exception as e:
                logger.debug(f"Scryfall fuzzy named lookup error for '{cand}': {e}")

        logger.warning(f"Scryfall named lookup failed for '{card_name}'")
        return None

    def get_cards_collection(self, card_names: list[str], fallback_named: bool = True, timeout: float = 15.0) -> tuple[dict[str, dict], list[str]]:
        """
        Batch resolves multiple card names via Scryfall's /cards/collection endpoint.
        Returns a tuple of (found_map, not_found_list).
        found_map is indexed by exact lowercase, unaccented, front face, and query names.
        """
        if not card_names:
            return {}, []

        found_map: dict[str, dict] = {}
        not_found_list: list[str] = []

        # Check in-memory cache first to avoid redundant external network roundtrips
        unresolved_names: list[str] = []
        for raw_name in card_names:
            if not raw_name or not str(raw_name).strip():
                continue
            clean = fix_mojibake(str(raw_name)).strip()
            lookup_keys = get_card_match_keys(clean)
            cached_meta = None
            for k in lookup_keys:
                if k in ScryfallProvider._card_cache:
                    cached_meta = ScryfallProvider._card_cache[k]
                    break
            if cached_meta:
                self._index_card_in_map(found_map, cached_meta, extra_names=[raw_name])
            else:
                unresolved_names.append(raw_name)

        if not unresolved_names:
            return found_map, []

        # Scryfall /cards/collection accepts at most 75 identifiers per request
        batch_size = 75
        for i in range(0, len(unresolved_names), batch_size):
            chunk = unresolved_names[i:i + batch_size]
            identifiers = []
            ident_to_original: dict[str, list[str]] = {}

            for raw_name in chunk:
                if not raw_name or not str(raw_name).strip():
                    continue
                clean = fix_mojibake(str(raw_name)).strip()
                stripped = strip_variant_suffixes(clean) or clean
                # For split/adventure cards, Scryfall collection works best with front face
                lookup_name = stripped.split(" // ")[0].strip() if " // " in stripped else stripped
                for k in {lookup_name.lower(), strip_accents(lookup_name).lower(), stripped.lower(), clean.lower()}:
                    if k:
                        ident_to_original.setdefault(k, []).append(raw_name)
                identifiers.append({"name": lookup_name})

            if not identifiers:
                continue

            try:
                url = f"{SCRYFALL_BASE_URL}/cards/collection"
                response = self._request(
                    "post",
                    url,
                    json={"identifiers": identifiers},
                    headers={"Content-Type": "application/json"},
                    timeout=timeout,
                )

                if response is not None and response.status_code == 200:
                    payload = response.json()
                    for card in payload.get("data", []):
                        formatted = self._format_card_object(card)
                        c_name = formatted.get("name", "")
                        # Find original query names mapped to this card (including unaccented and variant-stripped queries)
                        extras = []
                        for k in get_card_match_keys(c_name):
                            if k in ident_to_original:
                                extras.extend(ident_to_original[k])
                        self._index_card_in_map(found_map, formatted, extra_names=extras)

                    for nf in payload.get("not_found", []):
                        nf_name = nf.get("name", "")
                        if nf_name:
                            origs = ident_to_original.get(nf_name.lower(), [nf_name])
                            not_found_list.extend(origs)
                else:
                    logger.warning(f"Scryfall collection endpoint returned status {response.status_code}")
                    for item in identifiers:
                        origs = ident_to_original.get(item["name"].lower(), [item["name"]])
                        not_found_list.extend(origs)
            except Exception as e:
                logger.error(f"Error during Scryfall collection lookup: {e}")
                for item in identifiers:
                    origs = ident_to_original.get(item["name"].lower(), [item["name"]])
                    not_found_list.extend(origs)

        # Attempt fallback lookup for unresolved cards if enabled (up to 20)
        still_unresolved = []
        if fallback_named:
            lookup_candidates = [n for n in not_found_list if n.lower() not in found_map and strip_accents(n.lower()) not in found_map][:20]
            for name in lookup_candidates:
                fallback = self.get_card_named(name)
                if fallback:
                    self._index_card_in_map(found_map, fallback, extra_names=[name])
                else:
                    still_unresolved.append(name)
            remaining = [n for n in not_found_list if n.lower() not in found_map and strip_accents(n.lower()) not in found_map and n not in lookup_candidates]
            still_unresolved.extend(remaining)
        else:
            still_unresolved = [n for n in not_found_list if n.lower() not in found_map and strip_accents(n.lower()) not in found_map]

        return found_map, still_unresolved

    def search_card_prints(self, card_name: str) -> list[dict]:
        """Fetches all unique prints for a specific card name with variant stripping and fuzzy fallback."""
        if not card_name:
            return []

        # 1. Clean base name (strip leading quantities, set brackets, variant parentheticals, and trailing numbers)
        clean_name = fix_mojibake(card_name)
        # Strip leading counts: e.g. "1 Sol Ring", "1x Sol Ring", "4 Lightning Bolt"
        clean_name = re.sub(r"^\s*\d+\s*[xX]?\s+", "", clean_name).strip()
        # Strip brackets & parentheses: e.g. "Sol Ring (C21) 249" -> "Sol Ring 249"
        clean_name = re.sub(r"\[.*?\]|\(.*?\)", "", clean_name).strip()
        # Strip trailing collector numbers: e.g. "Sol Ring 249" -> "Sol Ring"
        clean_name = re.sub(r"\s*#?\d+\s*$", "", clean_name).strip()
        if not clean_name:
            clean_name = fix_mojibake(card_name).strip()

        # Handle split / double-faced cards (e.g. Fire // Ice)
        primary_name = clean_name.split(" // ")[0].strip()

        # Check short-lived prints cache first (avoids duplicate roundtrips between modal & add)
        cache_keys = []
        for k in (clean_name.lower(), card_name.strip().lower()):
            if k and k not in cache_keys:
                cache_keys.append(k)
        now_mono = time.monotonic()
        with ScryfallProvider._cache_lock:
            for k in cache_keys:
                cached_entry = ScryfallProvider._prints_cache.get(k)
                if cached_entry is not None:
                    ts, cached_prints = cached_entry
                    if now_mono - ts < ScryfallProvider._PRINTS_CACHE_TTL:
                        return [dict(p) for p in cached_prints]
                    ScryfallProvider._prints_cache.pop(k, None)

        candidates = [clean_name]
        if clean_name.title() not in candidates:
            candidates.append(clean_name.title())

        if primary_name != clean_name:
            candidates.append(primary_name)
            if primary_name.title() not in candidates:
                candidates.append(primary_name.title())
        
        # Add unaccented candidates if diacritics are present
        ascii_clean = strip_accents(clean_name)
        if ascii_clean not in candidates:
            candidates.append(ascii_clean)
        if ascii_clean.title() not in candidates:
            candidates.append(ascii_clean.title())

        ascii_primary = strip_accents(primary_name)
        if ascii_primary not in candidates:
            candidates.append(ascii_primary)
        if ascii_primary.title() not in candidates:
            candidates.append(ascii_primary.title())

        if card_name.strip() not in candidates:
            candidates.append(card_name.strip())
        if card_name.strip().title() not in candidates:
            candidates.append(card_name.strip().title())

        try:
            cards = []
            for cand in candidates:
                # Remove inner double quotes so Scryfall query !"..." syntax doesn't break
                # (e.g. Kongming, "Sleeping Dragon" -> !"Kongming, Sleeping Dragon")
                cand_clean = cand.replace('"', '').strip()
                if not cand_clean:
                    continue
                query = f'!"{cand_clean}"'
                url = f"{SCRYFALL_BASE_URL}/cards/search"
                response = self._request(
                    "get",
                    url,
                    params={"q": query, "unique": "prints", "order": "released", "dir": "desc"},
                    timeout=10,
                )
                if response.status_code == 200:
                    data = response.json()
                    cards = data.get("data", [])
                    if cards:
                        break

            # 2. If exact search matches failed, attempt named lookup (exact first, then fuzzy)
            if not cards:
                named_candidates = []
                for n in [clean_name, clean_name.title(), card_name.strip(), card_name.strip().title()]:
                    if n and n not in named_candidates:
                        named_candidates.append(n)
                if primary_name != clean_name:
                    for n in [primary_name, primary_name.title()]:
                        if n and n not in named_candidates:
                            named_candidates.append(n)

                named_data = None
                for n_cand in named_candidates:
                    named_url = f"{SCRYFALL_BASE_URL}/cards/named"
                    try:
                        named_resp = self._request("get", named_url, params={"exact": n_cand}, timeout=8)
                        if named_resp.status_code == 200:
                            named_data = named_resp.json()
                            break
                    except Exception as e:
                        logger.debug(f"Named exact lookup error for '{n_cand}': {e}")

                    try:
                        named_resp = self._request("get", named_url, params={"fuzzy": n_cand}, timeout=8)
                        if named_resp.status_code == 200:
                            named_data = named_resp.json()
                            break
                    except Exception as e:
                        logger.debug(f"Named fuzzy lookup error for '{n_cand}': {e}")

                if named_data:
                    # Cache the canonical card
                    formatted_canonical = self._format_card_object(named_data)
                    self._index_card_in_map(ScryfallProvider._card_cache, formatted_canonical, extra_names=[card_name, clean_name])

                    # 2a. Use prints_search_uri provided directly by Scryfall (searches by oracleid)
                    prints_url = named_data.get("prints_search_uri")
                    if prints_url:
                        prints_resp = self._request("get", prints_url, timeout=10)
                        if prints_resp.status_code == 200:
                            cards = prints_resp.json().get("data", [])

                    # 2b. Fallback to querying canonical name if prints_search_uri failed
                    if not cards:
                        canonical_name = named_data.get("name", "")
                        if canonical_name:
                            c_query = canonical_name.replace('"', '').strip()
                            search_resp = self._request(
                                "get",
                                f"{SCRYFALL_BASE_URL}/cards/search",
                                params={"q": f'!"{c_query}"', "unique": "prints", "order": "released", "dir": "desc"},
                                timeout=10,
                            )
                            if search_resp.status_code == 200:
                                cards = search_resp.json().get("data", [])

                    # 2c. Fallback to using the named card itself if search returned no list
                    if not cards and named_data.get("id"):
                        cards = [named_data]

            if cards:
                # Populate canonical card cache from the newest print so subsequent lookups hit cache
                try:
                    formatted_first = self._format_card_object(cards[0])
                    self._index_card_in_map(
                        ScryfallProvider._card_cache,
                        formatted_first,
                        extra_names=[card_name, clean_name],
                    )
                except Exception:
                    pass

                formatted_prints = []
                for card in cards:
                    # Resolve image
                    image_uri = None
                    if "image_uris" in card and card["image_uris"].get("normal"):
                        image_uri = card["image_uris"]["normal"]
                    elif "card_faces" in card and card["card_faces"]:
                        first_face = card["card_faces"][0]
                        if "image_uris" in first_face and first_face["image_uris"].get("normal"):
                            image_uri = first_face["image_uris"]["normal"]

                    # Determine finishes
                    finishes = card.get("finishes", ["nonfoil"])

                    # Extract price estimates
                    prices = card.get("prices", {})

                    formatted_prints.append({
                        "id": card.get("id"),
                        "name": card.get("name"),
                        "flavor_name": card.get("flavor_name"),
                        "set_code": card.get("set", "").upper(),
                        "set_name": card.get("set_name", ""),
                        "collector_number": card.get("collector_number", ""),
                        "rarity": card.get("rarity", "").capitalize(),
                        "released_at": card.get("released_at", ""),
                        "image_uri": image_uri,
                        "finishes": finishes,
                        "tcgplayer_id": card.get("tcgplayer_id"),
                        "tcgplayer_etched_id": card.get("tcgplayer_etched_id"),
                        "prices": {
                            "usd": prices.get("usd"),
                            "usd_foil": prices.get("usd_foil"),
                            "usd_etched": prices.get("usd_etched"),
                        },
                        "tcgplayer_url": card.get("purchase_uris", {}).get("tcgplayer"),
                    })

                store_ts = time.monotonic()
                with ScryfallProvider._cache_lock:
                    if len(ScryfallProvider._prints_cache) >= ScryfallProvider._PRINTS_CACHE_MAX:
                        evict_count = max(1, len(ScryfallProvider._prints_cache) - ScryfallProvider._PRINTS_CACHE_MAX + len(cache_keys))
                        for old_k in list(ScryfallProvider._prints_cache.keys())[:evict_count]:
                            ScryfallProvider._prints_cache.pop(old_k, None)
                    for k in cache_keys:
                        ScryfallProvider._prints_cache[k] = (store_ts, formatted_prints)

                return [dict(p) for p in formatted_prints]

            logger.warning(f"Scryfall search prints found no matches for '{card_name}'")
        except Exception as e:
            logger.error(f"Error searching card prints for '{card_name}': {e}")
        return []

    def get_tcgplayer_price(self, scryfall_id: str, finish: str = "nonfoil") -> dict | None:
        """Resolves TCGplayer market price and purchase link from Scryfall card data."""
        card = self.get_card_by_id(scryfall_id)
        if not card:
            return None

        prices = card.get("prices", {})
        price_val = None

        finish = (finish or "nonfoil").lower()
        if finish == "foil":
            price_val = prices.get("usd_foil") or prices.get("usd_etched") or prices.get("usd")
        elif finish == "etched":
            price_val = prices.get("usd_etched") or prices.get("usd_foil") or prices.get("usd")
        elif finish == "any":
            candidates = [prices.get("usd"), prices.get("usd_foil"), prices.get("usd_etched")]
            cand_nums = []
            for c in candidates:
                try:
                    if c is not None:
                        cand_nums.append(float(c))
                except (ValueError, TypeError):
                    pass
            price_val = min(cand_nums) if cand_nums else None
        else:
            price_val = prices.get("usd") or prices.get("usd_foil")

        purchase_url = card.get("purchase_uris", {}).get("tcgplayer")
        if not purchase_url:
            encoded_name = urllib.parse.quote(card.get("name", ""))
            purchase_url = f"https://www.tcgplayer.com/search/magic/product?q={encoded_name}"

        if price_val is not None:
            try:
                numeric_price = float(price_val)
                return {
                    "vendor_name": "TCGplayer",
                    "price": round(numeric_price, 2),
                    "condition": "Market NM",
                    "in_stock": True,
                    "product_url": purchase_url,
                }
            except (ValueError, TypeError):
                pass

        return {
            "vendor_name": "TCGplayer",
            "price": 0.0,
            "condition": "Market NM",
            "in_stock": False,
            "product_url": purchase_url,
        }

    def get_cheapest_tcgplayer_price(
        self,
        card_name: str,
        finish: str = "nonfoil",
        exclude_reskins: bool = True,
    ) -> dict | None:
        """
        Finds the lowest TCGplayer market price across all printings/versions of a card.
        When exclude_reskins is True (default), Universes Beyond / Secret Lair reskin
        printings (those with a Scryfall `flavor_name`, such as Star Trek Stardates
        'Khan, Engineered Evil' for Sheoldred, the Apocalypse) are excluded from the
        baseline unless no regular printing has a valid price.
        """
        if not card_name:
            return None

        prints = self.search_card_prints(card_name)
        finish = (finish or "nonfoil").lower()

        reskin_set_codes = {"SDS"}

        valid_prints = []
        non_reskin_prints = []
        for p in prints:
            prices = p.get("prices", {})
            price_val = None
            if finish == "foil":
                price_val = prices.get("usd_foil") or prices.get("usd_etched") or prices.get("usd")
            elif finish == "etched":
                price_val = prices.get("usd_etched") or prices.get("usd_foil") or prices.get("usd")
            elif finish == "any":
                candidates = [prices.get("usd"), prices.get("usd_foil"), prices.get("usd_etched")]
                cand_nums = []
                for c in candidates:
                    try:
                        if c is not None:
                            cand_nums.append(float(c))
                    except (ValueError, TypeError):
                        pass
                if cand_nums:
                    price_val = min(cand_nums)
            else:  # nonfoil
                price_val = prices.get("usd") or prices.get("usd_foil")

            if price_val is not None:
                try:
                    num_p = float(price_val)
                    if num_p > 0:
                        entry = {
                            "print": p,
                            "price": num_p,
                        }
                        valid_prints.append(entry)
                        is_reskin = bool(p.get("flavor_name")) or (
                            (p.get("set_code") or "").upper() in reskin_set_codes
                        )
                        if not is_reskin:
                            non_reskin_prints.append(entry)
                except (ValueError, TypeError):
                    pass

        encoded_name = urllib.parse.quote(card_name)
        search_fallback_url = f"https://www.tcgplayer.com/search/magic/product?q={encoded_name}"

        pool = non_reskin_prints if (exclude_reskins and non_reskin_prints) else valid_prints
        if pool:
            pool.sort(key=lambda x: x["price"])
            best = pool[0]
            best_print = best["print"]
            purchase_url = best_print.get("tcgplayer_url") or search_fallback_url
            set_tag = best_print.get("set_code", "").upper()
            cond = f"Market NM ({set_tag})" if set_tag else "Market NM"

            return {
                "vendor_name": "TCGplayer",
                "price": round(best["price"], 2),
                "condition": cond,
                "in_stock": True,
                "product_url": purchase_url,
            }

        # Fallback to single card named lookup if prints yielded no valid price
        card_info = self.get_card_named(card_name)
        if card_info and card_info.get("id"):
            return self.get_tcgplayer_price(card_info["id"], finish=finish)

        return {
            "vendor_name": "TCGplayer",
            "price": 0.0,
            "condition": "Market NM",
            "in_stock": False,
            "product_url": search_fallback_url,
        }
