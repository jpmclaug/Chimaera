"""
Inventory Manager module for Chimaera MTG.
Handles persistence, enrichment, batch merging/replacement, and physical cross-deck allocation tracking.
"""

import json
import logging
import time
import threading
from collections import defaultdict
from typing import Dict, Any, List, Optional, Tuple
from flask import current_app, g, has_app_context, has_request_context
from sqlalchemy import func, case, or_, and_, distinct
from models import db, UserInventoryCard, DeckAnalysis, utc_now
from providers.scryfall import ScryfallProvider
from card_utils import fix_mojibake, strip_accents, get_card_match_keys, normalize_card_name

logger = logging.getLogger(__name__)

# Module-level thread-safe progress status for collection enrichment
_enrichment_status: Dict[int, Dict[str, Any]] = {}
_enrichment_lock = threading.Lock()
_inventory_versions: Dict[int, int] = {}
_status_cache: Dict[int, Any] = {}
_owned_rows_cache: Dict[int, Tuple[float, int, List[Tuple[str, int, Optional[str]]]]] = {}
_owned_maps_cache: Dict[int, Tuple[float, int, Tuple[Dict[str, int], Dict[str, Any]]]] = {}
_OWNED_CACHE_TTL = 180.0
_ENRICHMENT_STATUS_CACHE_TTL = 15.0
_allocations_cache: Dict[int, Tuple[Tuple[int, Any, int], Dict[str, Any]]] = {}
_allocations_lock = threading.Lock()


class InventoryManager:
    """Manages user collection storage, Scryfall metadata enrichment, and deck allocation telemetry."""

    def __init__(self, scryfall_provider: Optional[ScryfallProvider] = None):
        self._has_explicit_scryfall_provider = scryfall_provider is not None
        self.scryfall_provider = scryfall_provider or ScryfallProvider()

    def import_inventory(
        self,
        user_id: int,
        parsed_cards: List[Dict[str, Any]],
        mode: str = "replace",
        purge_ordered: bool = False,
    ) -> Dict[str, Any]:
        """
        Persists parsed cards to user's collection using high-performance bulk batching.
        mode="replace": Purges user's existing inventory first (preserving in-transit 'Ordered' cards unless purge_ordered=True).
        mode="merge": Accumulates quantity for matching (name, set_code, collector_number, foil).
        """
        if not user_id:
            raise ValueError("user_id is required to import inventory.")

        if not parsed_cards:
            return {
                "success": True,
                "mode": mode,
                "added_count": 0,
                "updated_count": 0,
                "total_cards": 0,
                "unique_cards": 0,
                "total_value": 0.0,
            }

        # 1. Look up cached metadata: user's own existing rows first (single query, no huge IN list),
        #    then cross-user fallback only for any remaining uncached names.
        unique_names = list({c["name"] for c in parsed_cards if c.get("name")})
        cached_meta: Dict[str, Dict[str, Any]] = {}

        if unique_names:
            try:
                name_lowers = [n.lower() for n in unique_names]
                name_lowers_set = set(name_lowers)

                def _ingest_meta_rows(rows):
                    for r in rows:
                        k = r[0]
                        if k and k in name_lowers_set and k not in cached_meta:
                            cached_meta[k] = {
                                "type_line": r[1],
                                "mana_cost": r[2],
                                "cmc": r[3],
                                "color_identity": r[4],
                                "image_uri": r[5],
                                "price_usd": r[6],
                                "price_usd_foil": r[7],
                                "oracle_text": r[8],
                            }

                own_meta_rows = (
                    db.session.query(
                        func.lower(UserInventoryCard.name),
                        UserInventoryCard.type_line,
                        UserInventoryCard.mana_cost,
                        UserInventoryCard.cmc,
                        UserInventoryCard.color_identity,
                        UserInventoryCard.image_uri,
                        UserInventoryCard.price_usd,
                        UserInventoryCard.price_usd_foil,
                        UserInventoryCard.oracle_text,
                    )
                    .filter(
                        UserInventoryCard.user_id == user_id,
                        UserInventoryCard.image_uri.isnot(None),
                    )
                    .all()
                )
                _ingest_meta_rows(own_meta_rows)

                remaining_lowers = [n for n in name_lowers if n not in cached_meta]
                for i in range(0, len(remaining_lowers), 1000):
                    slice_lowers = remaining_lowers[i:i + 1000]
                    existing_meta_rows = (
                        db.session.query(
                            func.lower(UserInventoryCard.name),
                            UserInventoryCard.type_line,
                            UserInventoryCard.mana_cost,
                            UserInventoryCard.cmc,
                            UserInventoryCard.color_identity,
                            UserInventoryCard.image_uri,
                            UserInventoryCard.price_usd,
                            UserInventoryCard.price_usd_foil,
                            UserInventoryCard.oracle_text,
                        )
                        .filter(
                            UserInventoryCard.image_uri.isnot(None),
                            func.lower(UserInventoryCard.name).in_(slice_lowers),
                        )
                        .all()
                    )
                    _ingest_meta_rows(existing_meta_rows)
            except Exception as e:
                logger.warning(f"Failed to query local metadata cache: {e}")

        # 2. Check which names still lack metadata
        missing_names = [n for n in unique_names if n.lower() not in cached_meta]
        scryfall_map: Dict[str, Any] = {}

        # Only run synchronous Scryfall lookup when an explicit provider was injected (e.g., unit tests);
        # in production, offload all missing metadata to the background enrichment worker for instant imports.
        if missing_names and self._has_explicit_scryfall_provider:
            sync_batch = missing_names[:75]
            try:
                scryfall_map, _ = self.scryfall_provider.get_cards_collection(sync_batch, fallback_named=False)
            except Exception as e:
                logger.error(f"Error fetching Scryfall metadata during import: {e}")

        # 3. Handle replace vs merge with bulk persistence
        now_dt = utc_now()
        added_count = 0
        updated_count = 0

        try:
            # Acquire PostgreSQL transaction-level advisory lock to serialize concurrent imports for this user
            if db.session.bind and getattr(db.session.bind.dialect, "name", "") == "postgresql":
                try:
                    db.session.execute(
                        db.text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                        {"lock_key": f"import_inventory_{user_id}"},
                    )
                except Exception as lock_err:
                    logger.debug(f"Advisory lock skipped: {lock_err}")

            if mode == "replace":
                if purge_ordered:
                    db.session.execute(db.delete(UserInventoryCard).where(UserInventoryCard.user_id == user_id))
                else:
                    db.session.execute(
                        db.delete(UserInventoryCard).where(
                            UserInventoryCard.user_id == user_id,
                            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) != "ordered",
                        )
                    )
                db.session.flush()

                records_to_insert = []
                for item in parsed_cards:
                    name = item["name"]
                    name_l = name.lower()
                    set_code = item.get("set_code", "").upper()
                    col_num = item.get("collector_number", "")
                    foil = item.get("foil", "normal").lower()
                    qty = max(1, int(item.get("quantity", 1)))

                    # Resolve metadata
                    meta = scryfall_map.get(name_l) or cached_meta.get(name_l, {})
                    if not meta and " // " in name:
                        front = name.split(" // ")[0].lower()
                        meta = scryfall_map.get(front) or cached_meta.get(front, {})

                    prices = meta.get("prices", {}) if isinstance(meta, dict) and "prices" in meta else {}
                    price_usd = meta.get("price_usd") if isinstance(meta, dict) else None
                    price_usd_foil = meta.get("price_usd_foil") if isinstance(meta, dict) else None
                    if price_usd is None and prices.get("usd"):
                        try:
                            price_usd = float(prices["usd"])
                        except Exception:
                            pass
                    if price_usd_foil is None and prices.get("usd_foil"):
                        try:
                            price_usd_foil = float(prices["usd_foil"])
                        except Exception:
                            pass
                    if price_usd is None and item.get("purchase_price") is not None:
                        price_usd = item["purchase_price"]

                    cid = meta.get("color_identity") if isinstance(meta, dict) else None
                    cid_str = ",".join(cid) if isinstance(cid, list) else (cid if isinstance(cid, str) else None)
                    cmc_val = meta.get("cmc") if isinstance(meta, dict) else None

                    records_to_insert.append({
                        "user_id": user_id,
                        "name": name,
                        "raw_name": item.get("raw_name") or name,
                        "set_code": set_code,
                        "set_name": item.get("set_name") or (meta.get("set_name", "") if isinstance(meta, dict) else ""),
                        "collector_number": col_num,
                        "scryfall_id": item.get("scryfall_id") or (meta.get("id") if isinstance(meta, dict) else None),
                        "quantity": qty,
                        "foil": foil,
                        "condition": item.get("condition") or "Near Mint",
                        "language": item.get("language") or "en",
                        "purchase_price": item.get("purchase_price"),
                        "binder_name": item.get("binder_name") or "",
                        "rarity": item.get("rarity") or (meta.get("rarity", "") if isinstance(meta, dict) else ""),
                        "mana_cost": meta.get("mana_cost") if isinstance(meta, dict) else None,
                        "cmc": float(cmc_val) if cmc_val is not None else 0.0,
                        "type_line": meta.get("type_line") if isinstance(meta, dict) else None,
                        "oracle_text": meta.get("oracle_text") if isinstance(meta, dict) else None,
                        "color_identity": cid_str,
                        "image_uri": (meta.get("image_uri") or meta.get("small_image_uri")) if isinstance(meta, dict) else None,
                        "price_usd": price_usd,
                        "price_usd_foil": price_usd_foil,
                        "created_at": now_dt,
                        "updated_at": now_dt,
                    })

                # Fast multi-row batched INSERT (250 rows per statement) to minimize WAN round-trips to Postgres
                for i in range(0, len(records_to_insert), 250):
                    chunk = records_to_insert[i:i + 250]
                    db.session.execute(db.insert(UserInventoryCard).values(chunk))
                db.session.commit()
                added_count = len(records_to_insert)

            else:
                # Mode == merge
                existing_cards = UserInventoryCard.query.filter_by(user_id=user_id).all()
                existing_map = {
                    self._build_card_key(c.name, c.set_code, c.collector_number, c.foil): c
                    for c in existing_cards
                }
                to_insert = []
                for item in parsed_cards:
                    name = item["name"]
                    name_l = name.lower()
                    set_code = item.get("set_code", "").upper()
                    col_num = item.get("collector_number", "")
                    foil = item.get("foil", "normal").lower()
                    qty = max(1, int(item.get("quantity", 1)))
                    key = self._build_card_key(name, set_code, col_num, foil)

                    if key in existing_map:
                        existing = existing_map[key]
                        existing.quantity += qty
                        existing.updated_at = now_dt
                        updated_count += 1
                    else:
                        meta = scryfall_map.get(name_l) or cached_meta.get(name_l, {})
                        if not meta and " // " in name:
                            front = name.split(" // ")[0].lower()
                            meta = scryfall_map.get(front) or cached_meta.get(front, {})

                        prices = meta.get("prices", {}) if isinstance(meta, dict) and "prices" in meta else {}
                        price_usd = meta.get("price_usd") if isinstance(meta, dict) else None
                        price_usd_foil = meta.get("price_usd_foil") if isinstance(meta, dict) else None
                        if price_usd is None and prices.get("usd"):
                            try:
                                price_usd = float(prices["usd"])
                            except Exception:
                                pass
                        if price_usd_foil is None and prices.get("usd_foil"):
                            try:
                                price_usd_foil = float(prices["usd_foil"])
                            except Exception:
                                pass
                        if price_usd is None and item.get("purchase_price") is not None:
                            price_usd = item["purchase_price"]

                        cid = meta.get("color_identity") if isinstance(meta, dict) else None
                        cid_str = ",".join(cid) if isinstance(cid, list) else (cid if isinstance(cid, str) else None)
                        cmc_val = meta.get("cmc") if isinstance(meta, dict) else None

                        to_insert.append({
                            "user_id": user_id,
                            "name": name,
                            "raw_name": item.get("raw_name") or name,
                            "set_code": set_code,
                            "set_name": item.get("set_name") or (meta.get("set_name", "") if isinstance(meta, dict) else ""),
                            "collector_number": col_num,
                            "scryfall_id": item.get("scryfall_id") or (meta.get("id") if isinstance(meta, dict) else None),
                            "quantity": qty,
                            "foil": foil,
                            "condition": item.get("condition") or "Near Mint",
                            "language": item.get("language") or "en",
                            "purchase_price": item.get("purchase_price"),
                            "binder_name": item.get("binder_name") or "",
                            "rarity": item.get("rarity") or (meta.get("rarity", "") if isinstance(meta, dict) else ""),
                            "mana_cost": meta.get("mana_cost") if isinstance(meta, dict) else None,
                            "cmc": float(cmc_val) if cmc_val is not None else 0.0,
                            "type_line": meta.get("type_line") if isinstance(meta, dict) else None,
                            "oracle_text": meta.get("oracle_text") if isinstance(meta, dict) else None,
                            "color_identity": cid_str,
                            "image_uri": (meta.get("image_uri") or meta.get("small_image_uri")) if isinstance(meta, dict) else None,
                            "price_usd": price_usd,
                            "price_usd_foil": price_usd_foil,
                            "created_at": now_dt,
                            "updated_at": now_dt,
                        })
                        added_count += 1

                if to_insert:
                    for i in range(0, len(to_insert), 250):
                        chunk = to_insert[i:i + 250]
                        db.session.execute(db.insert(UserInventoryCard).values(chunk))
                db.session.commit()
        except Exception as db_err:
            logger.error(f"Database error during inventory import for user {user_id}: {db_err}", exc_info=True)
            try:
                db.session.rollback()
            except Exception:
                pass
            raise

        # 4. Trigger asynchronous background enrichment for cards lacking images/metadata
        remaining_missing = (
            (missing_names[75:] if len(missing_names) > 75 else None)
            if self._has_explicit_scryfall_provider
            else (missing_names or None)
        )
        if remaining_missing:
            self.start_background_enrichment(user_id, card_names=remaining_missing)
        self.bump_inventory_version(user_id)

        # 5. Fast SQL collection telemetry
        telemetry = self.get_collection_telemetry(user_id)
        return {
            "success": True,
            "mode": mode,
            "added_count": added_count,
            "updated_count": updated_count,
            "total_cards": telemetry["total_cards"],
            "unique_cards": telemetry["unique_cards"],
            "total_value": telemetry["total_value"],
            "foil_count": telemetry["foil_count"],
        }

    @staticmethod
    def _build_card_key(name: str, set_code: Optional[str], col_num: Optional[str], foil: Optional[str]) -> str:
        """Constructs unique composite key for a specific card printing and finish."""
        c_name = normalize_card_name(name).lower()
        c_set = (set_code or "").strip().lower()
        c_col = (col_num or "").strip().lower()
        c_foil = (foil or "normal").strip().lower()
        return f"{c_name}::{c_set}::{c_col}::{c_foil}"

    @staticmethod
    def _use_cross_request_cache() -> bool:
        try:
            if has_app_context() and current_app.config.get("TESTING"):
                return bool(current_app.config.get("ENABLE_INVENTORY_CACHE_IN_TESTS", False))
        except Exception:
            pass
        return True

    @classmethod
    def get_owned_rows(cls, user_id: int) -> List[Tuple[str, int, Optional[str]]]:
        """
        Retrieves lightweight (name, quantity, binder_name) tuples for a user's collection,
        avoiding heavy columns like oracle_text and image_uri, cached per request and across requests.
        """
        if not user_id:
            return []
        if has_request_context():
            cache = getattr(g, "_owned_rows_cache", None)
            if cache is None:
                cache = {}
                g._owned_rows_cache = cache
            if user_id in cache:
                return cache[user_id]

        use_cross_cache = cls._use_cross_request_cache()
        version = cls.get_inventory_version(user_id)
        if use_cross_cache:
            now_mono = time.monotonic()
            with _enrichment_lock:
                entry = _owned_rows_cache.get(user_id)
                if entry and entry[1] == version and (now_mono - entry[0]) < _OWNED_CACHE_TTL:
                    rows = entry[2]
                    if has_request_context():
                        g._owned_rows_cache[user_id] = rows
                    return rows

        rows = db.session.query(
            UserInventoryCard.name,
            UserInventoryCard.quantity,
            UserInventoryCard.binder_name
        ).filter(UserInventoryCard.user_id == user_id).all()

        if use_cross_cache:
            with _enrichment_lock:
                _owned_rows_cache[user_id] = (time.monotonic(), version, rows)

        if has_request_context():
            g._owned_rows_cache[user_id] = rows
        return rows

    @classmethod
    def get_owned_maps(cls, user_id: int) -> Tuple[Dict[str, int], Dict[str, set]]:
        """
        Returns precomputed (owned_map, binder_names_map) keyed by get_card_match_keys,
        cached per request and across requests (invalidated on inventory mutations).
        """
        if not user_id:
            return {}, {}

        if has_request_context():
            cache = getattr(g, "_owned_maps_cache", None)
            if cache is None:
                cache = {}
                g._owned_maps_cache = cache
            if user_id in cache:
                return cache[user_id]

        use_cross_cache = cls._use_cross_request_cache()
        version = cls.get_inventory_version(user_id)
        if use_cross_cache:
            now_mono = time.monotonic()
            with _enrichment_lock:
                entry = _owned_maps_cache.get(user_id)
                if entry and entry[1] == version and (now_mono - entry[0]) < _OWNED_CACHE_TTL:
                    maps = entry[2]
                    if has_request_context():
                        g._owned_maps_cache[user_id] = maps
                    return maps

        inv_rows = cls.get_owned_rows(user_id)
        owned_map: Dict[str, int] = defaultdict(int)
        binder_names_map: Dict[str, set] = defaultdict(set)
        for c_name, c_qty, c_binder in inv_rows:
            qty = max(1, int(c_qty or 1))
            b_name = c_binder.strip() if c_binder else ""
            for k in get_card_match_keys(c_name):
                owned_map[k] += qty
                if b_name:
                    binder_names_map[k].add(b_name)

        maps = (dict(owned_map), dict(binder_names_map))
        if use_cross_cache:
            with _enrichment_lock:
                _owned_maps_cache[user_id] = (time.monotonic(), version, maps)
        if has_request_context():
            g._owned_maps_cache[user_id] = maps
        return maps

    @staticmethod
    def _get_user_deck_index(user_id: int) -> Dict[str, Any]:
        """
        Loads and caches parsed deck card allocations per user, invalidated automatically
        by a lightweight single-row DeckAnalysis fingerprint query (count, max(updated_at), total json length).
        """
        if not user_id:
            return {"by_match_key": {}, "exact_lower_names": set()}

        if has_request_context():
            req_cache = getattr(g, "_user_deck_index_cache", None)
            if req_cache is None:
                req_cache = {}
                g._user_deck_index_cache = req_cache
            if user_id in req_cache:
                return req_cache[user_id]

        fp_row = (
            db.session.query(
                func.count(DeckAnalysis.id),
                func.max(DeckAnalysis.updated_at),
                func.coalesce(func.sum(func.length(func.coalesce(DeckAnalysis.cards_data, ""))), 0),
            )
            .filter(DeckAnalysis.user_id == user_id)
            .first()
        )
        fp = (int(fp_row[0] or 0), fp_row[1], int(fp_row[2] or 0)) if fp_row else (0, None, 0)

        with _allocations_lock:
            cached = _allocations_cache.get(user_id)
            if cached and cached[0] == fp:
                idx_data = cached[1]
                if has_request_context():
                    g._user_deck_index_cache[user_id] = idx_data
                return idx_data

        decks = DeckAnalysis.query.filter_by(user_id=user_id).options(
            db.load_only(DeckAnalysis.id, DeckAnalysis.deck_name, DeckAnalysis.cards_data)
        ).all()

        by_match_key: Dict[str, List[Dict[str, Any]]] = {}
        exact_lower_names: set[str] = set()

        for d in decks:
            for c in d.get_parsed_cards():
                if isinstance(c, dict):
                    c_name = (c.get("name") or "").strip()
                    qty = max(1, int(c.get("quantity", 1)))
                elif isinstance(c, str):
                    c_name = c.strip()
                    qty = 1
                else:
                    continue
                if not c_name:
                    continue
                exact_lower_names.add(c_name.lower())
                entry = {"deck_id": d.id, "deck_name": d.deck_name, "quantity": qty}
                for k in get_card_match_keys(c_name):
                    by_match_key.setdefault(k, []).append(entry)

        idx_data = {"by_match_key": by_match_key, "exact_lower_names": exact_lower_names}
        with _allocations_lock:
            _allocations_cache[user_id] = (fp, idx_data)
        if has_request_context():
            g._user_deck_index_cache[user_id] = idx_data
        return idx_data

    @staticmethod
    def get_user_card_allocations(user_id: int, current_deck_id: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        """
        Scans all saved decks for the user to determine physical card allocations.
        Returns a mapping from lowercase card name (and match keys) to allocation info,
        backed by per-process deck-fingerprint caching and per-request context caching.
        """
        if not user_id:
            return {}

        cache_key = (user_id, current_deck_id)
        if has_request_context():
            alloc_cache = getattr(g, "_user_allocations_cache", None)
            if alloc_cache is None:
                alloc_cache = {}
                g._user_allocations_cache = alloc_cache
            if cache_key in alloc_cache:
                return alloc_cache[cache_key]

        idx_data = InventoryManager._get_user_deck_index(user_id)
        allocations: Dict[str, Dict[str, Any]] = {}
        for k, entries in idx_data["by_match_key"].items():
            total_alloc = 0
            other_alloc = 0
            decks_list = []
            for e in entries:
                is_current = (current_deck_id is not None and e["deck_id"] == current_deck_id)
                qty = e["quantity"]
                total_alloc += qty
                if not is_current:
                    other_alloc += qty
                decks_list.append({
                    "deck_id": e["deck_id"],
                    "deck_name": e["deck_name"],
                    "quantity": qty,
                    "is_current": is_current,
                })
            allocations[k] = {
                "total_allocated": total_alloc,
                "other_allocated": other_alloc,
                "decks": decks_list,
            }

        if has_request_context():
            alloc_cache = getattr(g, "_user_allocations_cache", None)
            if alloc_cache is not None:
                alloc_cache[cache_key] = allocations

        return allocations

    @classmethod
    def backfill_colorless_inventory(cls, user_id: Optional[int] = None) -> int:
        """One-shot fast backfill for colorless cards, lands, and tokens whose color_identity is NULL."""
        try:
            q = UserInventoryCard.query
            if user_id:
                q = q.filter(UserInventoryCard.user_id == user_id)
            updated = q.filter(
                UserInventoryCard.color_identity.is_(None),
                or_(
                    UserInventoryCard.type_line.ilike("%Artifact%"),
                    UserInventoryCard.type_line.ilike("%Land%"),
                    UserInventoryCard.type_line.ilike("%Token%"),
                    UserInventoryCard.name.in_([
                        "Treasure", "Food", "Clue", "Blood", "Map", "Powerstone", "Incubator",
                        "Role", "Myr", "Dragon", "Saproling", "Soldier", "Hero", "Drone",
                        "Spirit", "Lander", "Zombie", "Goblin", "Knight", "Human"
                    ]),
                ),
            ).update({"color_identity": ""}, synchronize_session=False)
            db.session.commit()
            if updated > 0:
                logger.info(f"Backfilled color_identity='' for {updated} colorless/token inventory cards.")
            return updated
        except Exception as e:
            logger.warning(f"Could not backfill colorless inventory: {e}")
            try:
                db.session.rollback()
            except Exception:
                pass
            return 0

    @classmethod
    def bump_inventory_version(cls, user_id: int):
        """Bumps monotonically increasing inventory version to invalidate stale caches."""
        if not user_id:
            return
        with _enrichment_lock:
            _inventory_versions[user_id] = _inventory_versions.get(user_id, 0) + 1
            _status_cache.pop(user_id, None)
            _owned_rows_cache.pop(user_id, None)
            _owned_maps_cache.pop(user_id, None)
        if has_request_context():
            for attr in ("_owned_rows_cache", "_owned_maps_cache"):
                req_c = getattr(g, attr, None)
                if isinstance(req_c, dict):
                    req_c.pop(user_id, None)

    @classmethod
    def get_inventory_version(cls, user_id: int) -> int:
        """Returns the current inventory data version for cache validation."""
        if not user_id:
            return 0
        with _enrichment_lock:
            return _inventory_versions.get(user_id, 0)

    @classmethod
    def get_enrichment_status(cls, user_id: int) -> Dict[str, Any]:
        """Returns live telemetry on collection enrichment progress and unresolved counts."""
        if not user_id:
            return {"is_running": False, "total_inventory": 0, "unresolved_count": 0, "enriched_count": 0, "percent": 100.0}

        now = time.time()
        with _enrichment_lock:
            cached = _status_cache.get(user_id)
            active = _enrichment_status.get(user_id, {})
            is_running = bool(active.get("is_running", False))
            if cached and (is_running or (now - cached[0] < _ENRICHMENT_STATUS_CACHE_TTL)):
                if is_running:
                    processed = active.get("processed", 0)
                    total_job = active.get("total", cached[1].get("unresolved_count", 0))
                    updated = active.get("updated", 0)
                    pct = round((processed / total_job) * 100.0, 1) if total_job > 0 else cached[1].get("percent", 0.0)
                    live = dict(cached[1])
                    live.update({
                        "is_running": True,
                        "job_total": total_job,
                        "job_processed": processed,
                        "job_updated": updated,
                        "percent": pct,
                        "started_at": active.get("started_at"),
                        "finished_at": active.get("finished_at"),
                        "error": active.get("error"),
                    })
                    return live
                return dict(cached[1])

        counts_row = db.session.query(
            func.count(UserInventoryCard.id),
            func.coalesce(
                func.sum(
                    case(
                        (
                            or_(
                                UserInventoryCard.color_identity.is_(None),
                                UserInventoryCard.image_uri.is_(None),
                                UserInventoryCard.type_line.is_(None),
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        ).filter(UserInventoryCard.user_id == user_id).first()
        total_cards = int(counts_row[0] or 0) if counts_row else 0
        unresolved_count = int(counts_row[1] or 0) if counts_row else 0
        enriched_count = max(0, total_cards - unresolved_count)

        with _enrichment_lock:
            active = _enrichment_status.get(user_id, {})
            is_running = bool(active.get("is_running", False))
            processed = active.get("processed", 0)
            total_job = active.get("total", unresolved_count)
            updated = active.get("updated", 0)
            started_at = active.get("started_at")
            finished_at = active.get("finished_at")
            error = active.get("error")

        percent = 100.0 if total_cards > 0 and unresolved_count == 0 else (
            round((processed / total_job) * 100.0, 1) if (is_running and total_job > 0) else (
                round((enriched_count / total_cards) * 100.0, 1) if total_cards > 0 else 100.0
            )
        )

        status_res = {
            "is_running": is_running,
            "total_inventory": total_cards,
            "unresolved_count": unresolved_count,
            "enriched_count": enriched_count,
            "job_total": total_job,
            "job_processed": processed,
            "job_updated": updated,
            "percent": percent,
            "started_at": started_at,
            "finished_at": finished_at,
            "error": error,
        }

        with _enrichment_lock:
            _status_cache[user_id] = (now, status_res)

        return status_res

    @classmethod
    def start_background_enrichment(
        cls,
        user_id: int,
        card_names: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Launches throttled background worker to enrich cards lacking metadata/images in batches of 75.
        Guarantees non-blocking execution, throttled Scryfall requests (100ms pause), and incremental DB commits.
        """
        if not user_id:
            return {"error": "user_id is required", "is_running": False}

        try:
            from flask import current_app
            app = current_app._get_current_object()
        except Exception:
            app = None

        if not app:
            logger.warning(f"Cannot start background enrichment for user {user_id}: no Flask app context.")
            return {"error": "No Flask app context available", "is_running": False}

        if app.config.get("TESTING") and not force:
            return {"is_running": False, "skipped_in_testing": True}

        with _enrichment_lock:
            current = _enrichment_status.get(user_id)
            if current and current.get("is_running"):
                if card_names:
                    pending = current.setdefault("pending_names", set())
                    pending.update([c.strip() for c in card_names if c and str(c).strip()])
                return cls.get_enrichment_status(user_id)

        # Backfill any obvious colorless cards/lands/tokens that have color_identity IS NULL
        cls.backfill_colorless_inventory(user_id)

        # Collect unique names needing enrichment
        names_to_enrich: List[str] = []
        if card_names:
            names_to_enrich = list(dict.fromkeys([c.strip() for c in card_names if c and str(c).strip()]))
        else:
            try:
                unresolved = db.session.query(distinct(UserInventoryCard.name)).filter(
                    UserInventoryCard.user_id == user_id,
                    or_(
                        UserInventoryCard.color_identity.is_(None),
                        UserInventoryCard.image_uri.is_(None),
                        UserInventoryCard.type_line.is_(None),
                    ),
                    func.coalesce(UserInventoryCard.enrichment_attempts, 0) < 3,
                ).all()
                names_to_enrich = [r[0] for r in unresolved if r and r[0]]
            except Exception as e:
                logger.error(f"Error querying unresolved cards for user {user_id}: {e}")
                return {"error": str(e), "is_running": False}

        if not names_to_enrich:
            with _enrichment_lock:
                _enrichment_status[user_id] = {
                    "is_running": False,
                    "total": 0,
                    "processed": 0,
                    "updated": 0,
                    "percent": 100.0,
                    "started_at": utc_now().isoformat(),
                    "finished_at": utc_now().isoformat(),
                    "error": None,
                }
            return cls.get_enrichment_status(user_id)

        with _enrichment_lock:
            _enrichment_status[user_id] = {
                "is_running": True,
                "total": len(names_to_enrich),
                "processed": 0,
                "updated": 0,
                "percent": 0.0,
                "started_at": utc_now().isoformat(),
                "finished_at": None,
                "error": None,
                "pending_names": set(),
            }

        def _worker():
            with app.app_context():
                try:
                    logger.info(f"Background Scryfall enrichment started for user {user_id}: {len(names_to_enrich)} cards to enrich.")
                    scryfall = ScryfallProvider()
                    batch_size = 75
                    total_updated = 0
                    current_queue = list(names_to_enrich)

                    while current_queue:
                        total_count = len(current_queue)
                        for i in range(0, total_count, batch_size):
                            chunk = current_queue[i:i + batch_size]
                            try:
                                found_map, _ = scryfall.get_cards_collection(chunk, fallback_named=False)
                                chunk_lower = [n.lower() for n in chunk]
                                matched_cards = UserInventoryCard.query.filter(
                                    UserInventoryCard.user_id == user_id,
                                    func.lower(UserInventoryCard.name).in_(chunk_lower),
                                ).all()

                                if matched_cards:
                                    chunk_updated = 0
                                    lower_found_map = {k.lower(): v for k, v in found_map.items()} if found_map else {}
                                    for c in matched_cards:
                                        c_lower = (c.name or "").strip().lower()
                                        meta = lower_found_map.get(c_lower)
                                        changed = False
                                        if meta and isinstance(meta, dict):
                                            if not c.image_uri and (meta.get("image_uri") or meta.get("small_image_uri")):
                                                c.image_uri = meta.get("image_uri") or meta.get("small_image_uri")
                                                changed = True
                                            if not c.type_line and meta.get("type_line"):
                                                c.type_line = meta.get("type_line")
                                                changed = True
                                            if not c.mana_cost and meta.get("mana_cost"):
                                                c.mana_cost = meta.get("mana_cost")
                                                changed = True
                                            if (c.cmc is None or c.cmc == 0) and meta.get("cmc") is not None:
                                                c.cmc = float(meta["cmc"])
                                                changed = True
                                            if c.color_identity is None:
                                                cid = meta.get("color_identity")
                                                c.color_identity = ",".join(cid) if isinstance(cid, list) else (str(cid) if cid is not None else "")
                                                changed = True
                                            if not c.oracle_text and meta.get("oracle_text"):
                                                c.oracle_text = meta.get("oracle_text")
                                                changed = True
                                            if not c.price_usd and meta.get("prices", {}).get("usd"):
                                                try:
                                                    c.price_usd = float(meta["prices"]["usd"])
                                                    changed = True
                                                except Exception:
                                                    pass
                                            if not c.price_usd_foil and meta.get("prices", {}).get("usd_foil"):
                                                try:
                                                    c.price_usd_foil = float(meta["prices"]["usd_foil"])
                                                    changed = True
                                                except Exception:
                                                    pass
                                            c.enrichment_attempts = 0
                                        else:
                                            # Not returned by Scryfall; track attempts
                                            cur_attempts = (getattr(c, "enrichment_attempts", 0) or 0) + 1
                                            c.enrichment_attempts = cur_attempts
                                            changed = True
                                            if cur_attempts >= 3 and c.color_identity is None:
                                                c.color_identity = ""
                                        if changed:
                                            chunk_updated += 1
                                    db.session.commit()
                                    total_updated += chunk_updated
                                    if chunk_updated > 0:
                                        cls.bump_inventory_version(user_id)
                            except Exception as batch_err:
                                logger.warning(f"Error enriching batch {i // batch_size + 1} for user {user_id}: {batch_err}")
                                try:
                                    db.session.rollback()
                                except Exception:
                                    pass

                            processed_so_far = min(i + batch_size, total_count)
                            with _enrichment_lock:
                                if user_id in _enrichment_status:
                                    _enrichment_status[user_id]["processed"] = processed_so_far
                                    _enrichment_status[user_id]["updated"] = total_updated
                                    _enrichment_status[user_id]["percent"] = round((processed_so_far / total_count) * 100.0, 1)

                            # Respect Scryfall 10 req/s guidelines with a 100ms pause
                            time.sleep(0.1)

                        # Check if any new pending names were queued while worker was running
                        with _enrichment_lock:
                            active_info = _enrichment_status.get(user_id, {})
                            pending_set = active_info.get("pending_names", set())
                            if pending_set:
                                current_queue = list(pending_set)
                                active_info["pending_names"] = set()
                                active_info["total"] += len(current_queue)
                            else:
                                current_queue = []

                    with _enrichment_lock:
                        if user_id in _enrichment_status:
                            _enrichment_status[user_id]["is_running"] = False
                            _enrichment_status[user_id]["finished_at"] = utc_now().isoformat()
                            _enrichment_status[user_id]["percent"] = 100.0
                            if user_id in _status_cache:
                                del _status_cache[user_id]
                    logger.info(f"Background Scryfall enrichment completed for user {user_id}: {total_updated} cards updated.")
                except Exception as ex:
                    logger.error(f"Error in background Scryfall enrichment worker for user {user_id}: {ex}", exc_info=True)
                    with _enrichment_lock:
                        if user_id in _enrichment_status:
                            _enrichment_status[user_id]["is_running"] = False
                            _enrichment_status[user_id]["error"] = str(ex)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        return cls.get_enrichment_status(user_id)

    @classmethod
    def resume_pending_enrichment(cls, app_obj=None):
        """Checks if any users have pending unenriched inventory cards and kicks off background enrichment."""
        try:
            unresolved_users = db.session.query(distinct(UserInventoryCard.user_id)).filter(
                or_(
                    UserInventoryCard.color_identity.is_(None),
                    UserInventoryCard.image_uri.is_(None),
                    UserInventoryCard.type_line.is_(None),
                ),
                func.coalesce(UserInventoryCard.enrichment_attempts, 0) < 3,
            ).all()
            for row in unresolved_users:
                uid = row[0] if row else None
                if uid:
                    logger.info(f"Resuming background collection enrichment for user {uid}")
                    cls.start_background_enrichment(uid)
        except Exception as e:
            logger.warning(f"Could not auto-resume collection enrichment: {e}")

    @classmethod
    def _trigger_background_enrichment(cls, user_id: int, card_names: List[str]):
        """Legacy helper pointing to start_background_enrichment."""
        return cls.start_background_enrichment(user_id=user_id, card_names=card_names)

    def get_collection_telemetry(self, user_id: int) -> Dict[str, Any]:
        """Fast SQL aggregation for collection metrics: total copies, unique cards, total value, foils."""
        if not user_id:
            return {
                "total_cards": 0,
                "unique_cards": 0,
                "total_value": 0.0,
                "foil_count": 0,
            }

        effective_price_sum = func.coalesce(
            func.sum(
                case(
                    (
                        UserInventoryCard.foil.in_(["foil", "etched"]),
                        func.coalesce(UserInventoryCard.price_usd_foil, UserInventoryCard.price_usd, UserInventoryCard.purchase_price, 0.0) * UserInventoryCard.quantity,
                    ),
                    else_=func.coalesce(UserInventoryCard.price_usd, UserInventoryCard.purchase_price, 0.0) * UserInventoryCard.quantity,
                )
            ),
            0.0,
        )

        row = db.session.query(
            func.coalesce(func.sum(UserInventoryCard.quantity), 0).label("total_cards"),
            func.count(UserInventoryCard.id).label("unique_cards"),
            effective_price_sum.label("total_value"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            UserInventoryCard.foil.in_(["foil", "etched"]),
                            UserInventoryCard.quantity,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("foil_count"),
        ).filter(UserInventoryCard.user_id == user_id).first()

        total_cards = int(row.total_cards) if row else 0
        unique_cards = int(row.unique_cards) if row else 0
        total_value = round(float(row.total_value), 2) if row else 0.0
        foil_count = int(row.foil_count) if row else 0

        return {
            "total_cards": total_cards,
            "unique_cards": unique_cards,
            "total_value": total_value,
            "foil_count": foil_count,
        }

    def get_allocated_cards_count(self, user_id: int) -> int:
        """Counts how many inventory cards for this user are currently allocated to any saved deck."""
        if not user_id:
            return 0
        names = self._get_user_deck_index(user_id)["exact_lower_names"]
        if not names:
            return 0
        return UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(UserInventoryCard.name).in_(list(names)),
        ).count()

    def get_paginated_inventory(
        self,
        user_id: int,
        page: int = 1,
        per_page: int = 50,
        q: Optional[str] = None,
        allocation: str = "all",
        foil: str = "all",
        sort: str = "name_asc",
        current_deck_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Server-side paginated, searchable, filtered inventory retrieval.
        Returns a dictionary with:
        - cards: list of serialized dicts for the current page with allocation data
        - total_count: total matching rows for pagination calculations
        - page: current page (1-indexed)
        - per_page: page size
        - total_pages: max(1, ceil(total_count / per_page))
        """
        page = max(1, int(page or 1))
        per_page = max(1, min(200, int(per_page or 50)))

        query = UserInventoryCard.query.filter_by(user_id=user_id)

        # 1. Text Search across name, set_code, type_line, binder_name
        if q and str(q).strip():
            term = f"%{str(q).strip()}%"
            query = query.filter(
                or_(
                    UserInventoryCard.name.ilike(term),
                    UserInventoryCard.set_code.ilike(term),
                    UserInventoryCard.type_line.ilike(term),
                    UserInventoryCard.binder_name.ilike(term),
                )
            )

        # 2. Finish / Foil Filter
        if foil == "normal":
            query = query.filter(UserInventoryCard.foil.notin_(["foil", "etched"]))
        elif foil in ("foil", "etched"):
            query = query.filter(UserInventoryCard.foil.in_(["foil", "etched"]))

        # 3. Allocation / Status Filter
        if allocation == "ordered":
            query = query.filter(func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == "ordered")
        elif allocation in ("allocated", "free"):
            allocated_names = self._get_user_deck_index(user_id)["exact_lower_names"]

            if allocation == "allocated":
                if allocated_names:
                    query = query.filter(func.lower(UserInventoryCard.name).in_(list(allocated_names)))
                else:
                    query = query.filter(db.false())
            elif allocation == "free":
                if allocated_names:
                    query = query.filter(~func.lower(UserInventoryCard.name).in_(list(allocated_names)))

        # 4. Sorting
        effective_price_expr = case(
            (
                UserInventoryCard.foil.in_(["foil", "etched"]),
                func.coalesce(UserInventoryCard.price_usd_foil, UserInventoryCard.price_usd, UserInventoryCard.purchase_price, 0.0),
            ),
            else_=func.coalesce(UserInventoryCard.price_usd, UserInventoryCard.purchase_price, 0.0),
        )

        if sort == "name_asc":
            query = query.order_by(UserInventoryCard.name.asc(), UserInventoryCard.id.asc())
        elif sort == "name_desc":
            query = query.order_by(UserInventoryCard.name.desc(), UserInventoryCard.id.asc())
        elif sort == "price_desc":
            query = query.order_by(effective_price_expr.desc(), UserInventoryCard.name.asc())
        elif sort == "price_asc":
            query = query.order_by(effective_price_expr.asc(), UserInventoryCard.name.asc())
        elif sort == "qty_desc":
            query = query.order_by(UserInventoryCard.quantity.desc(), UserInventoryCard.name.asc())
        elif sort == "qty_asc":
            query = query.order_by(UserInventoryCard.quantity.asc(), UserInventoryCard.name.asc())
        elif sort == "cmc_asc":
            query = query.order_by(UserInventoryCard.cmc.asc(), UserInventoryCard.name.asc())
        elif sort == "cmc_desc":
            query = query.order_by(UserInventoryCard.cmc.desc(), UserInventoryCard.name.asc())
        else:
            query = query.order_by(UserInventoryCard.name.asc(), UserInventoryCard.id.asc())

        total_count = query.count()
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages

        card_rows = query.offset((page - 1) * per_page).limit(per_page).all()

        # Build allocation mappings only for current deck / user context
        allocations = self.get_user_card_allocations(user_id, current_deck_id=current_deck_id)

        # Precompute total owned copies only for cards on this page
        page_card_names = {c.name for c in card_rows}
        page_match_keys = set()
        for cname in page_card_names:
            page_match_keys.update(get_card_match_keys(cname))

        # Query total owned for these keys
        total_owned_map = {}
        if page_match_keys:
            owned_rows = (
                db.session.query(func.lower(UserInventoryCard.name), func.sum(UserInventoryCard.quantity))
                .filter(UserInventoryCard.user_id == user_id, func.lower(UserInventoryCard.name).in_(list(page_match_keys)))
                .group_by(func.lower(UserInventoryCard.name))
                .all()
            )
            total_owned_map = {row[0]: int(row[1]) for row in owned_rows}

        cards = []
        for c in card_rows:
            c_dict = c.to_dict()
            alloc_info = {"total_allocated": 0, "other_allocated": 0, "decks": []}
            for k in get_card_match_keys(c.name):
                if k in allocations:
                    alloc_info = allocations[k]
                    break

            total_owned_of_name = c.quantity
            for k in get_card_match_keys(c.name):
                if k in total_owned_map:
                    total_owned_of_name = total_owned_map[k]
                    break

            other_allocated = alloc_info.get("other_allocated", 0)
            total_allocated = alloc_info.get("total_allocated", 0)
            available_copies = max(0, total_owned_of_name - other_allocated)

            c_dict["allocated_decks"] = alloc_info.get("decks", [])
            c_dict["total_allocated"] = total_allocated
            c_dict["other_allocated"] = other_allocated
            c_dict["available_copies"] = available_copies
            c_dict["is_allocated"] = (total_allocated > 0)
            c_dict["already_allocated_elsewhere"] = (other_allocated >= total_owned_of_name)

            cards.append(c_dict)

        return {
            "cards": cards,
            "total_count": total_count,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
        }

    def get_inventory_summary(
        self,
        user_id: int,
        current_deck_id: Optional[int] = None,
        include_cards: bool = True,
    ) -> Dict[str, Any]:
        """Calculates total card count, unique cards, total value, and attaches allocation status."""
        if not include_cards:
            telemetry = self.get_collection_telemetry(user_id)
            telemetry["cards"] = []
            return telemetry

        cards = UserInventoryCard.query.filter_by(user_id=user_id).order_by(UserInventoryCard.name.asc()).all()
        allocations = self.get_user_card_allocations(user_id, current_deck_id=current_deck_id)

        total_cards = sum(c.quantity for c in cards)
        unique_cards = len(cards)
        total_value = 0.0
        foil_count = 0

        # Precompute total owned copies per card name across all match keys in O(N)
        total_owned_map: Dict[str, int] = {}
        for item in cards:
            for k in get_card_match_keys(item.name):
                total_owned_map[k] = total_owned_map.get(k, 0) + item.quantity

        card_list = []
        for c in cards:
            c_dict = c.to_dict()
            alloc_info = {"total_allocated": 0, "other_allocated": 0, "decks": []}
            for k in get_card_match_keys(c.name):
                if k in allocations:
                    alloc_info = allocations[k]
                    break

            # Calculate availability in O(1)
            total_owned_of_name = c.quantity
            for k in get_card_match_keys(c.name):
                if k in total_owned_map:
                    total_owned_of_name = total_owned_map[k]
                    break

            other_allocated = alloc_info.get("other_allocated", 0)
            total_allocated = alloc_info.get("total_allocated", 0)
            available_copies = max(0, total_owned_of_name - other_allocated)

            c_dict["allocated_decks"] = alloc_info.get("decks", [])
            c_dict["total_allocated"] = total_allocated
            c_dict["other_allocated"] = other_allocated
            c_dict["available_copies"] = available_copies
            c_dict["is_allocated"] = (total_allocated > 0)
            c_dict["already_allocated_elsewhere"] = (other_allocated >= total_owned_of_name)

            total_value += c_dict["total_value"]
            if c.foil and c.foil.lower() in ("foil", "etched"):
                foil_count += c.quantity

            card_list.append(c_dict)

        return {
            "total_cards": total_cards,
            "unique_cards": unique_cards,
            "total_value": round(total_value, 2),
            "foil_count": foil_count,
            "cards": card_list,
        }

    def add_ordered_cards_to_binder(
        self,
        user_id: int,
        purchased_items: List[Dict[str, Any]],
        binder_name: str = "Ordered",
    ) -> int:
        """
        Adds or merges purchased order items into UserInventoryCard under binder_name (default 'Ordered').
        Populates available metadata and kicks off background Scryfall enrichment.
        """
        if not user_id or not purchased_items:
            return 0

        existing_in_binder = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == binder_name.lower(),
        ).all()
        existing_map = {
            self._build_card_key(c.name, c.set_code, c.collector_number, c.foil): c
            for c in existing_in_binder
        }

        added_or_updated = 0
        names_to_enrich: List[str] = []

        for p in purchased_items:
            c_name = (p.get("card_name") or p.get("name") or "").strip()
            if not c_name:
                continue
            set_code = (p.get("set_code") or "").strip().upper()
            col_num = str(p.get("collector_number") or "").strip()
            finish_raw = (p.get("finish") or p.get("foil") or "normal").strip().lower()
            foil_val = "foil" if "foil" in finish_raw and "non" not in finish_raw else ("etched" if "etched" in finish_raw else "normal")
            qty = max(1, int(p.get("quantity") or 1))
            key = self._build_card_key(c_name, set_code, col_num, foil_val)

            if key in existing_map:
                existing_card = existing_map[key]
                existing_card.quantity += qty
                existing_card.updated_at = utc_now()
            else:
                cid_raw = p.get("color_identity")
                cid_str = ",".join(cid_raw) if isinstance(cid_raw, list) else (str(cid_raw) if cid_raw is not None else None)
                inv_card = UserInventoryCard(
                    user_id=user_id,
                    name=c_name,
                    raw_name=p.get("raw_name") or c_name,
                    set_code=set_code,
                    set_name=p.get("set_name") or "",
                    collector_number=col_num,
                    scryfall_id=p.get("scryfall_id"),
                    quantity=qty,
                    foil=foil_val,
                    condition=p.get("condition") or "Near Mint",
                    language="en",
                    purchase_price=p.get("price"),
                    binder_name=binder_name,
                    mana_cost=p.get("mana_cost"),
                    cmc=float(p["cmc"]) if p.get("cmc") is not None else None,
                    type_line=p.get("type_line"),
                    color_identity=cid_str,
                    image_uri=p.get("image_uri"),
                    price_usd=p.get("price_usd"),
                    price_usd_foil=p.get("price_usd_foil"),
                )
                db.session.add(inv_card)
                existing_map[key] = inv_card
                if not inv_card.image_uri or inv_card.color_identity is None:
                    names_to_enrich.append(c_name)
            added_or_updated += 1

        db.session.commit()
        self.bump_inventory_version(user_id)
        if names_to_enrich:
            self.start_background_enrichment(user_id, card_names=names_to_enrich)
        return added_or_updated

    def complete_order_cards_in_binder(
        self,
        user_id: int,
        order_items: List[Dict[str, Any]],
        destination_binder: str = "Acquired",
    ) -> Dict[str, int]:
        """
        Transitions cards belonging to a completed TCGPlayerOrder from binder_name='Ordered'
        into destination_binder (default 'Acquired'), merging quantities if already present.
        """
        destination_binder = (destination_binder or "Acquired").strip() or "Acquired"
        if destination_binder.lower() == "ordered":
            destination_binder = "Acquired"

        ordered_rows = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == "ordered",
        ).all()

        dest_rows = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == destination_binder.lower(),
        ).all()
        dest_map = {
            self._build_card_key(c.name, c.set_code, c.collector_number, c.foil): c
            for c in dest_rows
        }

        promoted_cards = 0
        total_qty_moved = 0
        names_to_enrich: List[str] = []

        for item in order_items:
            c_name = (item.get("card_name") or item.get("name") or "").strip()
            if not c_name:
                continue
            qty_needed = max(1, int(item.get("quantity") or 1))
            set_code = (item.get("set_code") or "").strip().upper()
            col_num = str(item.get("collector_number") or "").strip()
            finish_raw = (item.get("finish") or item.get("foil") or "normal").strip().lower()
            foil_val = "foil" if "foil" in finish_raw and "non" not in finish_raw else ("etched" if "etched" in finish_raw else "normal")

            match_keys = get_card_match_keys(c_name)
            source_meta = None
            to_deduct = qty_needed
            for r in ordered_rows:
                if r.quantity <= 0:
                    continue
                if bool(get_card_match_keys(r.name) & match_keys):
                    if source_meta is None:
                        source_meta = r
                    take = min(r.quantity, to_deduct)
                    r.quantity -= take
                    to_deduct -= take
                    if r.quantity <= 0:
                        db.session.delete(r)
                    if to_deduct <= 0:
                        break

            eff_set_code = set_code or (source_meta.set_code if source_meta else "") or ""
            eff_col_num = col_num or (source_meta.collector_number if source_meta else "") or ""
            eff_foil = (source_meta.foil if source_meta else None) or foil_val
            dest_key = self._build_card_key(c_name, eff_set_code, eff_col_num, eff_foil)

            if dest_key in dest_map:
                dest_card = dest_map[dest_key]
                dest_card.quantity += qty_needed
                dest_card.updated_at = utc_now()
            else:
                new_card = UserInventoryCard(
                    user_id=user_id,
                    name=source_meta.name if source_meta else c_name,
                    raw_name=(source_meta.raw_name if source_meta else None) or item.get("raw_name") or c_name,
                    set_code=eff_set_code,
                    set_name=(source_meta.set_name if source_meta else None) or item.get("set_name") or "",
                    collector_number=eff_col_num,
                    scryfall_id=(source_meta.scryfall_id if source_meta else None) or item.get("scryfall_id"),
                    quantity=qty_needed,
                    foil=eff_foil,
                    condition=(source_meta.condition if source_meta else None) or item.get("condition") or "Near Mint",
                    language="en",
                    purchase_price=(source_meta.purchase_price if source_meta else None) or item.get("price"),
                    binder_name=destination_binder,
                    rarity=source_meta.rarity if source_meta else None,
                    mana_cost=(source_meta.mana_cost if source_meta else None) or item.get("mana_cost"),
                    cmc=(source_meta.cmc if source_meta else None) or item.get("cmc"),
                    type_line=(source_meta.type_line if source_meta else None) or item.get("type_line"),
                    oracle_text=source_meta.oracle_text if source_meta else None,
                    color_identity=source_meta.color_identity if source_meta else None,
                    image_uri=(source_meta.image_uri if source_meta else None) or item.get("image_uri"),
                    price_usd=(source_meta.price_usd if source_meta else None) or item.get("price_usd"),
                    price_usd_foil=(source_meta.price_usd_foil if source_meta else None) or item.get("price_usd_foil"),
                )
                db.session.add(new_card)
                dest_map[dest_key] = new_card
                if not new_card.image_uri or new_card.color_identity is None:
                    names_to_enrich.append(c_name)

            promoted_cards += 1
            total_qty_moved += qty_needed

        db.session.commit()
        self.bump_inventory_version(user_id)
        if names_to_enrich:
            self.start_background_enrichment(user_id, card_names=names_to_enrich)

        return {
            "promoted_cards": promoted_cards,
            "total_quantity_moved": total_qty_moved,
        }

    def revert_order_cards_to_ordered(
        self,
        user_id: int,
        order_items: List[Dict[str, Any]],
        source_binder: str = "Acquired",
    ) -> Dict[str, int]:
        """
        Reverts specified cards from `source_binder` back into binder_name='Ordered'
        (used when unchecking a received item in the partial delivery checklist).
        """
        source_binder = (source_binder or "Acquired").strip() or "Acquired"
        if source_binder.lower() == "ordered":
            return {"reverted_cards": 0, "total_quantity_reverted": 0}

        src_rows = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == source_binder.lower(),
        ).all()

        ordered_rows = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == "ordered",
        ).all()
        ordered_map = {
            self._build_card_key(c.name, c.set_code, c.collector_number, c.foil): c
            for c in ordered_rows
        }

        reverted_cards = 0
        total_qty_reverted = 0
        names_to_enrich: List[str] = []

        for item in order_items:
            c_name = (item.get("card_name") or item.get("name") or "").strip()
            if not c_name:
                continue
            qty_needed = max(1, int(item.get("quantity") or 1))
            set_code = (item.get("set_code") or "").strip().upper()
            col_num = str(item.get("collector_number") or "").strip()
            finish_raw = (item.get("finish") or item.get("foil") or "normal").strip().lower()
            foil_val = "foil" if "foil" in finish_raw and "non" not in finish_raw else ("etched" if "etched" in finish_raw else "normal")

            match_keys = get_card_match_keys(c_name)
            source_meta = None
            to_deduct = qty_needed
            for r in src_rows:
                if r.quantity <= 0:
                    continue
                if bool(get_card_match_keys(r.name) & match_keys):
                    if source_meta is None:
                        source_meta = r
                    take = min(r.quantity, to_deduct)
                    r.quantity -= take
                    to_deduct -= take
                    if r.quantity <= 0:
                        db.session.delete(r)
                    if to_deduct <= 0:
                        break

            eff_set_code = set_code or (source_meta.set_code if source_meta else "") or ""
            eff_col_num = col_num or (source_meta.collector_number if source_meta else "") or ""
            eff_foil = (source_meta.foil if source_meta else None) or foil_val
            ord_key = self._build_card_key(c_name, eff_set_code, eff_col_num, eff_foil)

            if ord_key in ordered_map:
                ord_card = ordered_map[ord_key]
                ord_card.quantity += qty_needed
                ord_card.updated_at = utc_now()
            else:
                new_card = UserInventoryCard(
                    user_id=user_id,
                    name=source_meta.name if source_meta else c_name,
                    raw_name=(source_meta.raw_name if source_meta else None) or item.get("raw_name") or c_name,
                    set_code=eff_set_code,
                    set_name=(source_meta.set_name if source_meta else None) or item.get("set_name") or "",
                    collector_number=eff_col_num,
                    scryfall_id=(source_meta.scryfall_id if source_meta else None) or item.get("scryfall_id"),
                    quantity=qty_needed,
                    foil=eff_foil,
                    condition=(source_meta.condition if source_meta else None) or item.get("condition") or "Near Mint",
                    language="en",
                    purchase_price=(source_meta.purchase_price if source_meta else None) or item.get("price"),
                    binder_name="Ordered",
                    rarity=source_meta.rarity if source_meta else None,
                    mana_cost=(source_meta.mana_cost if source_meta else None) or item.get("mana_cost"),
                    cmc=(source_meta.cmc if source_meta else None) or item.get("cmc"),
                    type_line=(source_meta.type_line if source_meta else None) or item.get("type_line"),
                    oracle_text=source_meta.oracle_text if source_meta else None,
                    color_identity=source_meta.color_identity if source_meta else None,
                    image_uri=(source_meta.image_uri if source_meta else None) or item.get("image_uri"),
                    price_usd=(source_meta.price_usd if source_meta else None) or item.get("price_usd"),
                    price_usd_foil=(source_meta.price_usd_foil if source_meta else None) or item.get("price_usd_foil"),
                )
                db.session.add(new_card)
                ordered_map[ord_key] = new_card
                if not new_card.image_uri or new_card.color_identity is None:
                    names_to_enrich.append(c_name)

            reverted_cards += 1
            total_qty_reverted += qty_needed

        db.session.commit()
        self.bump_inventory_version(user_id)
        if names_to_enrich:
            self.start_background_enrichment(user_id, card_names=names_to_enrich)

        return {
            "reverted_cards": reverted_cards,
            "total_quantity_reverted": total_qty_reverted,
        }

    def reconcile_ordered_binder(
        self,
        user_id: int,
        expected_unreceived_items: List[Dict[str, Any]],
    ) -> Dict[str, int]:
        """
        Reconciles all UserInventoryCard rows in binder_name='Ordered' against the exact
        remaining unreceived quantities across the user's active TCGPlayerOrder rows.
        Fixes double-counted quantities created by past duplicate imports.
        """
        if not user_id:
            return {"removed_excess_qty": 0, "added_missing_qty": 0, "final_ordered_qty": 0}

        expected_by_name: Dict[str, int] = defaultdict(int)
        sample_item_by_name: Dict[str, Dict[str, Any]] = {}
        for item in expected_unreceived_items or []:
            c_name = (item.get("card_name") or item.get("name") or "").strip()
            if not c_name:
                continue
            qty = max(0, int(item.get("quantity") or 0))
            if qty <= 0:
                continue
            norm = normalize_card_name(c_name).lower().strip()
            if not norm:
                continue
            expected_by_name[norm] += qty
            if norm not in sample_item_by_name:
                sample_item_by_name[norm] = dict(item)

        ordered_rows = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            func.lower(func.coalesce(UserInventoryCard.binder_name, "")) == "ordered",
        ).order_by(UserInventoryCard.id.asc()).all()

        rows_by_name: Dict[str, List[UserInventoryCard]] = defaultdict(list)
        for r in ordered_rows:
            norm = normalize_card_name(r.name).lower().strip()
            rows_by_name[norm].append(r)

        removed_excess_qty = 0
        added_missing_qty = 0
        items_to_add: List[Dict[str, Any]] = []

        # 1. Trim or delete excess / unexpected rows
        for norm, r_list in rows_by_name.items():
            exp_qty = expected_by_name.get(norm, 0)
            cur_qty = sum(max(0, int(r.quantity or 0)) for r in r_list)
            if cur_qty > exp_qty:
                excess = cur_qty - exp_qty
                removed_excess_qty += excess
                # Trim from newest rows backwards so earliest enriched row survives
                for r in reversed(r_list):
                    if excess <= 0:
                        break
                    r_q = max(0, int(r.quantity or 0))
                    if r_q <= excess:
                        excess -= r_q
                        r.quantity = 0
                        db.session.delete(r)
                    else:
                        r.quantity = r_q - excess
                        r.updated_at = utc_now()
                        excess = 0
            elif cur_qty < exp_qty:
                deficit = exp_qty - cur_qty
                added_missing_qty += deficit
                primary = next((r for r in r_list if (r.quantity or 0) > 0), r_list[0])
                primary.quantity = max(0, int(primary.quantity or 0)) + deficit
                primary.updated_at = utc_now()

        # 2. Add any expected cards missing completely from Ordered binder
        for norm, exp_qty in expected_by_name.items():
            if norm not in rows_by_name and exp_qty > 0:
                sample = dict(sample_item_by_name[norm])
                sample["quantity"] = exp_qty
                items_to_add.append(sample)
                added_missing_qty += exp_qty

        db.session.flush()
        if items_to_add:
            self.add_ordered_cards_to_binder(
                user_id=user_id,
                purchased_items=items_to_add,
                binder_name="Ordered",
            )
        else:
            db.session.commit()
            self.bump_inventory_version(user_id)

        final_ordered_qty = sum(expected_by_name.values())
        return {
            "removed_excess_qty": removed_excess_qty,
            "added_missing_qty": added_missing_qty,
            "final_ordered_qty": final_ordered_qty,
        }

