import logging
import time
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait, ALL_COMPLETED
from datetime import datetime, timezone
from flask import current_app, has_app_context
import requests
from sqlalchemy.exc import OperationalError, DBAPIError
from sqlalchemy.orm import joinedload
from config import Config
from models import db, WatchlistItem, VendorPrice, SystemSetting, User, MicrocenterItem, ActivityLog
from card_utils import fix_mojibake
from providers import (
    ScryfallProvider,
    MightyMeepleProvider,
    EbayProvider,
    MicrocenterProvider,
    TCGplayerSealedProvider,
    CardKingdomSealedProvider,
    CardKingdomSinglesProvider,
    StarCityGamesProvider,
    CoolStuffIncProvider,
    GetSomeGameProvider,
    TwistOfFateGamesProvider,
    ManaPoolProvider,
    ShopifyCatalogProvider,
)
from providers.sealed_trust import get_blocked_shops, get_trusted_shops

logger = logging.getLogger(__name__)


class DealEngine:
    """Core price aggregation and deal evaluation engine for Chimaera."""

    def __init__(self, app=None):
        self.app = app
        self.scryfall = ScryfallProvider()
        self.mightymeeple = MightyMeepleProvider()
        self.ebay = EbayProvider()
        self.tcgplayer_sealed = TCGplayerSealedProvider()
        self.cardkingdom_sealed = CardKingdomSealedProvider()
        self.cardkingdom_singles = CardKingdomSinglesProvider()
        self.starcitygames = StarCityGamesProvider()
        self.coolstuffinc = CoolStuffIncProvider()
        self.getsomegame = GetSomeGameProvider()
        self.twistoffategames = TwistOfFateGamesProvider()
        self.manapool = ManaPoolProvider()
        self.shopify_catalog = ShopifyCatalogProvider()
        self.microcenter = MicrocenterProvider(
            store_id=Config.MICROCENTER_STORE_ID,
            store_name=Config.MICROCENTER_STORE_NAME,
        )
        self._vendor_executor = ThreadPoolExecutor(max_workers=8)

    @staticmethod
    def _upsert_vendor_price(
        watchlist_id: int,
        vendor_name: str,
        price: float,
        condition: str,
        in_stock: bool,
        product_url: str | None,
        search_url: str | None,
        now: datetime,
    ) -> None:
        existing = VendorPrice.query.filter_by(
            watchlist_id=watchlist_id,
            vendor_name=vendor_name,
        ).first()
        if existing:
            existing.price = float(price)
            existing.condition = (condition or "Unopened")[:20]
            existing.in_stock = bool(in_stock)
            existing.product_url = product_url
            existing.search_url = search_url or product_url
            existing.last_checked = now
        else:
            db.session.add(VendorPrice(
                watchlist_id=watchlist_id,
                vendor_name=vendor_name[:50],
                price=float(price),
                condition=(condition or "Unopened")[:20],
                in_stock=bool(in_stock),
                product_url=product_url,
                search_url=search_url or product_url,
                last_checked=now,
            ))

    @staticmethod
    def _flag_bool(flags: dict[str, str], key: str, default: bool = True) -> bool:
        raw = flags.get(key)
        if raw is None:
            return default
        return str(raw).strip().lower() in ("true", "1", "yes", "on")

    def _is_testing_env(self) -> bool:
        if self.app and self.app.config.get("TESTING"):
            return True
        try:
            if has_app_context() and current_app.config.get("TESTING"):
                return True
        except Exception:
            pass
        return False

    def _load_poll_flags(self, include_shop_lists: bool = True) -> dict:
        keys = [
            "singles_cardkingdom_enabled",
            "singles_starcitygames_enabled",
            "singles_coolstuffinc_enabled",
            "singles_getsomegame_enabled",
            "singles_twistoffategames_enabled",
            "singles_manapool_enabled",
            "singles_shopify_enabled",
            "singles_shopify_min_value",
            "sealed_cardkingdom_enabled",
            "sealed_starcitygames_enabled",
            "sealed_coolstuffinc_enabled",
            "sealed_getsomegame_enabled",
            "sealed_manapool_enabled",
            "sealed_shopify_enabled",
            "notify_mm_stock_enabled",
            "notify_ck_stock_enabled",
            "notify_scg_stock_enabled",
            "notify_csi_stock_enabled",
            "notify_gsg_stock_enabled",
            "notify_tof_stock_enabled",
            "notify_mp_stock_enabled",
        ]
        raw = SystemSetting.get_many(keys)
        flags = {
            "singles_ck": self._flag_bool(raw, "singles_cardkingdom_enabled", True),
            "singles_scg": self._flag_bool(raw, "singles_starcitygames_enabled", True),
            "singles_csi": self._flag_bool(raw, "singles_coolstuffinc_enabled", True),
            "singles_gsg": self._flag_bool(raw, "singles_getsomegame_enabled", True),
            "singles_tof": self._flag_bool(raw, "singles_twistoffategames_enabled", True),
            "singles_mp": self._flag_bool(raw, "singles_manapool_enabled", True),
            "singles_shop": self._flag_bool(raw, "singles_shopify_enabled", True),
            "singles_shop_min_value": (
                float(raw["singles_shopify_min_value"])
                if raw.get("singles_shopify_min_value") not in (None, "")
                else float(getattr(Config, "SINGLES_SHOPIFY_MIN_VALUE", 15.0))
            ),
            "sealed_ck": self._flag_bool(raw, "sealed_cardkingdom_enabled", True),
            "sealed_scg": self._flag_bool(raw, "sealed_starcitygames_enabled", True),
            "sealed_csi": self._flag_bool(raw, "sealed_coolstuffinc_enabled", True),
            "sealed_gsg": self._flag_bool(raw, "sealed_getsomegame_enabled", True),
            "sealed_mp": self._flag_bool(raw, "sealed_manapool_enabled", True),
            "sealed_shop": self._flag_bool(raw, "sealed_shopify_enabled", True),
            "notify_mm": self._flag_bool(raw, "notify_mm_stock_enabled", True),
            "notify_ck": self._flag_bool(raw, "notify_ck_stock_enabled", True),
            "notify_scg": self._flag_bool(raw, "notify_scg_stock_enabled", True),
            "notify_csi": self._flag_bool(raw, "notify_csi_stock_enabled", True),
            "notify_gsg": self._flag_bool(raw, "notify_gsg_stock_enabled", True),
            "notify_tof": self._flag_bool(raw, "notify_tof_stock_enabled", True),
            "notify_mp": self._flag_bool(raw, "notify_mp_stock_enabled", True),
            "trusted_shops": [],
            "blocked_shops": [],
        }
        if include_shop_lists and (flags["sealed_shop"] or flags["singles_shop"]):
            flags["trusted_shops"] = get_trusted_shops()
            flags["blocked_shops"] = get_blocked_shops()
        return flags

    @staticmethod
    def _snapshot_item(item: WatchlistItem) -> dict:
        is_any = item.is_any_version
        vps = list(item.vendor_prices or [])
        was_in_stock = {
            "mm": any(vp.vendor_name.lower() == "mighty meeple" and vp.in_stock and vp.price > 0 for vp in vps),
            "ck": any(vp.vendor_name.lower() == "card kingdom" and vp.in_stock and vp.price > 0 for vp in vps),
            "scg": any(vp.vendor_name.lower() == "star city games" and vp.in_stock and vp.price > 0 for vp in vps),
            "csi": any(vp.vendor_name.lower() == "coolstuffinc" and vp.in_stock and vp.price > 0 for vp in vps),
            "gsg": any(vp.vendor_name.lower() == "get some game" and vp.in_stock and vp.price > 0 for vp in vps),
            "tof": any(vp.vendor_name.lower() == "twist of fate games" and vp.in_stock and vp.price > 0 for vp in vps),
            "mp": any(vp.vendor_name.lower() == "manapool" and vp.in_stock and vp.price > 0 for vp in vps),
        }
        return {
            "id": item.id,
            "user_id": item.user_id,
            "name": item.name,
            "is_sealed": bool(item.is_sealed),
            "is_any_version": bool(is_any),
            "scryfall_id": item.scryfall_id,
            "set_code": None if is_any else item.set_code,
            "collector_number": None if is_any else item.collector_number,
            "finish": item.finish,
            "tcgplayer_product_id": item.tcgplayer_product_id,
            "tcgplayer_market_price": item.tcgplayer_market_price,
            "target_price": item.target_price,
            "image_uri": item.image_uri,
            "notify_mm_stock": bool(item.notify_mm_stock if item.notify_mm_stock is not None else True),
            "notify_ck_stock": bool(item.notify_ck_stock if item.notify_ck_stock is not None else True),
            "notify_scg_stock": bool(item.notify_scg_stock if item.notify_scg_stock is not None else True),
            "notify_csi_stock": bool(item.notify_csi_stock if item.notify_csi_stock is not None else True),
            "notify_gsg_stock": bool(item.notify_gsg_stock if item.notify_gsg_stock is not None else True),
            "notify_tof_stock": bool(item.notify_tof_stock if item.notify_tof_stock is not None else True),
            "notify_mp_stock": bool(item.notify_mp_stock if item.notify_mp_stock is not None else True),
            "was_in_stock": was_in_stock,
        }

    @staticmethod
    def _upsert_vendor_in_map(
        existing_by_vendor: dict[str, VendorPrice],
        watchlist_id: int,
        vendor_name: str,
        price: float,
        condition: str,
        in_stock: bool,
        product_url: str | None,
        search_url: str | None,
        now: datetime,
    ) -> None:
        v_key = vendor_name[:50]
        existing = existing_by_vendor.get(v_key)
        if existing:
            existing.price = float(price)
            existing.condition = (condition or "NM")[:20]
            existing.in_stock = bool(in_stock)
            existing.product_url = product_url
            existing.search_url = search_url or product_url
            existing.last_checked = now
        else:
            new_vp = VendorPrice(
                watchlist_id=watchlist_id,
                vendor_name=v_key,
                price=float(price),
                condition=(condition or "NM")[:20],
                in_stock=bool(in_stock),
                product_url=product_url,
                search_url=search_url or product_url,
                last_checked=now,
            )
            db.session.add(new_vp)
            existing_by_vendor[v_key] = new_vp

    def _scrape_sealed_target(self, target: dict, flags: dict, fast_mode: bool = False) -> dict:
        """Pure HTTP scrape for a sealed product target (zero DB/ORM access)."""
        item_name = target["name"]
        pid = target["tcgplayer_product_id"]
        existing_market = target["tcgplayer_market_price"]

        logger.info(f"Polling sealed prices for: {item_name} (productId={pid})")

        tcg_data = None
        if pid:
            try:
                tcg_data = self.tcgplayer_sealed.poll_sealed_product(
                    product_id=pid,
                    product_name=item_name,
                    english_only=True,
                )
            except Exception as err:
                logger.warning(f"Error querying TCGplayer sealed product {pid} ({item_name}): {err}")

        effective_market = (
            tcg_data.get("market_price")
            if (tcg_data and tcg_data.get("market_price"))
            else existing_market
        )

        ck_enabled = flags.get("sealed_ck", True)
        scg_enabled = flags.get("sealed_scg", True)
        csi_enabled = flags.get("sealed_csi", True)
        gsg_enabled = flags.get("sealed_gsg", True)
        mp_enabled = flags.get("sealed_mp", True)
        shop_enabled = flags.get("sealed_shop", True)
        trusted_shops = flags.get("trusted_shops", [])
        blocked_shops = flags.get("blocked_shops", [])

        ck_data = None
        scg_data = None
        csi_data = None
        gsg_data = None
        mp_data = None
        shop_result = None

        if ck_enabled or scg_enabled or csi_enabled or gsg_enabled or mp_enabled or shop_enabled:
            def _fetch_ck():
                try:
                    return self.cardkingdom_sealed.find_offer(item_name)
                except Exception as err:
                    logger.warning(f"Error querying Card Kingdom sealed for '{item_name}': {err}")
                    return None

            def _fetch_scg():
                try:
                    return self.starcitygames.find_offer(item_name, tcgplayer_product_id=pid)
                except Exception as err:
                    logger.warning(f"Error querying Star City Games sealed for '{item_name}': {err}")
                    return None

            def _fetch_csi():
                try:
                    return self.coolstuffinc.find_offer(item_name)
                except Exception as err:
                    logger.warning(f"Error querying CoolStuffInc sealed for '{item_name}': {err}")
                    return None

            def _fetch_gsg():
                try:
                    return self.getsomegame.find_offer(item_name, tcgplayer_product_id=pid)
                except Exception as err:
                    logger.warning(f"Error querying Get Some Game sealed for '{item_name}': {err}")
                    return None

            def _fetch_mp():
                try:
                    return self.manapool.find_offer(item_name, tcgplayer_product_id=pid)
                except Exception as err:
                    logger.warning(f"Error querying ManaPool sealed for '{item_name}': {err}")
                    return None

            def _fetch_shop():
                try:
                    return self.shopify_catalog.find_offers(
                        item_name,
                        market_price=effective_market,
                        trusted_shops=trusted_shops,
                        blocked_shops=blocked_shops,
                        limit_pages=1 if fast_mode else 2,
                    )
                except Exception as err:
                    logger.warning(f"Error querying Shopify Catalog for '{item_name}': {err}")
                    return None

            fut_ck = self._vendor_executor.submit(_fetch_ck) if ck_enabled else None
            fut_scg = self._vendor_executor.submit(_fetch_scg) if scg_enabled else None
            fut_csi = self._vendor_executor.submit(_fetch_csi) if csi_enabled else None
            fut_gsg = self._vendor_executor.submit(_fetch_gsg) if gsg_enabled else None
            fut_mp = self._vendor_executor.submit(_fetch_mp) if mp_enabled else None
            fut_shop = self._vendor_executor.submit(_fetch_shop) if shop_enabled else None
            if fut_ck:
                ck_data = fut_ck.result()
            if fut_scg:
                scg_data = fut_scg.result()
            if fut_csi:
                csi_data = fut_csi.result()
            if fut_gsg:
                gsg_data = fut_gsg.result()
            if fut_mp:
                mp_data = fut_mp.result()
            if fut_shop:
                shop_result = fut_shop.result()

        return {
            "is_sealed": True,
            "tcg_data": tcg_data,
            "ck_data": ck_data,
            "scg_data": scg_data,
            "csi_data": csi_data,
            "gsg_data": gsg_data,
            "mp_data": mp_data,
            "shop_result": shop_result,
            "ck_enabled": ck_enabled,
            "scg_enabled": scg_enabled,
            "csi_enabled": csi_enabled,
            "gsg_enabled": gsg_enabled,
            "mp_enabled": mp_enabled,
            "shop_enabled": shop_enabled,
        }

    def _scrape_single_target(self, target: dict, flags: dict, fast_mode: bool = False) -> dict:
        """Pure HTTP scrape for a single card target (zero DB/ORM access)."""
        item_name = target["name"]
        repaired_name = None
        if "\ufffd" in item_name or any(marker in item_name for marker in ("\u00c3", "\u00c2")):
            repaired = fix_mojibake(item_name)
            if repaired and repaired != item_name and "\ufffd" not in repaired:
                logger.info(f"Auto-repaired card name mojibake: '{item_name}' -> '{repaired}'")
                item_name = repaired
                repaired_name = repaired
            elif "\ufffd" in item_name and target.get("scryfall_id"):
                try:
                    sf_card = self.scryfall.get_card_by_id(target["scryfall_id"])
                    if sf_card and sf_card.get("name"):
                        logger.info(f"Resolved canonical card name from Scryfall: '{item_name}' -> '{sf_card['name']}'")
                        item_name = sf_card["name"]
                        repaired_name = sf_card["name"]
                except Exception as name_err:
                    logger.debug(f"Could not resolve canonical name from Scryfall: {name_err}")

        is_any = target["is_any_version"]
        item_set_code = None if is_any else target["set_code"]
        item_collector_number = None if is_any else target["collector_number"]
        item_finish = target["finish"]
        item_scryfall_id = target["scryfall_id"]

        version_label = "Any Version" if is_any else (item_set_code or "N/A")
        logger.info(f"Polling prices for: {item_name} ({version_label}, {item_finish})")

        tcg_data = None
        try:
            if is_any:
                tcg_data = self.scryfall.get_cheapest_tcgplayer_price(item_name, finish=item_finish)
            else:
                tcg_data = self.scryfall.get_tcgplayer_price(item_scryfall_id, finish=item_finish)
                if not tcg_data or not tcg_data.get("in_stock") or tcg_data.get("price", 0) <= 0:
                    cheapest_fallback = self.scryfall.get_cheapest_tcgplayer_price(item_name, finish=item_finish)
                    if cheapest_fallback and cheapest_fallback.get("price", 0) > 0:
                        tcg_data = cheapest_fallback
        except Exception as sf_err:
            logger.warning(f"Error querying Scryfall/TCGplayer for {item_name}: {sf_err}")

        ref_price = tcg_data.get("price") if tcg_data and tcg_data.get("in_stock") else None
        set_name = None
        if not is_any and item_set_code:
            try:
                set_name = self.scryfall.get_set_name(item_set_code)
            except Exception as set_err:
                logger.debug(f"Error resolving set name for {item_set_code}: {set_err}")

        ck_singles_enabled = flags.get("singles_ck", True)
        scg_singles_enabled = flags.get("singles_scg", True)
        csi_singles_enabled = flags.get("singles_csi", True)
        gsg_singles_enabled = flags.get("singles_gsg", True)
        tof_singles_enabled = flags.get("singles_tof", True)
        mp_singles_enabled = flags.get("singles_mp", True)

        # Resolve exact TCGplayer printing ID from cached Scryfall card when tracking a specific printing
        gsg_tcg_id = None
        if not is_any and item_scryfall_id:
            try:
                cached_sf = self.scryfall._id_cache.get(item_scryfall_id)
                if isinstance(cached_sf, dict):
                    fin_low = (item_finish or "nonfoil").strip().lower()
                    if fin_low == "etched" and cached_sf.get("tcgplayer_etched_id"):
                        gsg_tcg_id = int(cached_sf["tcgplayer_etched_id"])
                    elif cached_sf.get("tcgplayer_id"):
                        gsg_tcg_id = int(cached_sf["tcgplayer_id"])
            except Exception:
                gsg_tcg_id = None

        def _fetch_mm():
            return self.mightymeeple.search_card(
                card_name=item_name,
                set_name=set_name,
                set_code=item_set_code,
                collector_number=item_collector_number,
                finish=item_finish,
                fast_mode=fast_mode,
                max_seconds=5.0 if fast_mode else None,
            )

        def _fetch_ebay():
            return self.ebay.search_card(
                card_name=item_name,
                set_code=item_set_code,
                finish=item_finish,
                reference_price=ref_price,
                timeout=4.0 if fast_mode else 8.0,
            )

        def _fetch_ck_single():
            return self.cardkingdom_singles.search_card(
                card_name=item_name,
                scryfall_id=item_scryfall_id,
                finish=item_finish,
                is_any_version=is_any,
                timeout=5.0 if fast_mode else 25.0,
            )

        def _fetch_scg_single():
            return self.starcitygames.search_card(
                card_name=item_name,
                set_name=set_name,
                set_code=item_set_code,
                collector_number=item_collector_number,
                finish=item_finish,
                is_any_version=is_any,
                fast_mode=fast_mode,
                timeout=5.0 if fast_mode else 8.0,
            )

        def _fetch_csi_single():
            return self.coolstuffinc.search_card(
                card_name=item_name,
                set_name=set_name,
                set_code=item_set_code,
                collector_number=item_collector_number,
                finish=item_finish,
                is_any_version=is_any,
                fast_mode=fast_mode,
                timeout=5.0 if fast_mode else 8.0,
            )

        def _fetch_gsg_single():
            return self.getsomegame.search_card(
                card_name=item_name,
                set_name=set_name,
                set_code=item_set_code,
                collector_number=item_collector_number,
                finish=item_finish,
                is_any_version=is_any,
                tcgplayer_id=gsg_tcg_id,
                fast_mode=fast_mode,
                timeout=5.0 if fast_mode else 8.0,
            )

        def _fetch_tof_single():
            return self.twistoffategames.search_card(
                card_name=item_name,
                set_name=set_name,
                set_code=item_set_code,
                collector_number=item_collector_number,
                finish=item_finish,
                is_any_version=is_any,
                fast_mode=fast_mode,
                timeout=5.0 if fast_mode else 8.0,
            )

        def _fetch_mp_single():
            return self.manapool.search_card(
                card_name=item_name,
                scryfall_id=item_scryfall_id,
                tcgplayer_product_id=gsg_tcg_id,
                set_code=item_set_code,
                collector_number=item_collector_number,
                finish=item_finish,
                is_any_version=is_any,
                timeout=15.0 if fast_mode else 25.0,
            )

        effective_value = max(
            float(ref_price or 0.0),
            float(target.get("target_price") or 0.0),
            float(target.get("tcgplayer_market_price") or 0.0),
        )
        shop_singles_enabled = bool(
            flags.get("singles_shop", True)
            and effective_value >= float(flags.get("singles_shop_min_value", 15.0))
        )

        def _fetch_shop_single():
            return self.shopify_catalog.find_single_offers(
                item_name,
                set_code=item_set_code,
                set_name=set_name,
                collector_number=item_collector_number,
                finish=item_finish,
                is_any_version=is_any,
                market_price=ref_price,
                trusted_shops=flags.get("trusted_shops", []),
                blocked_shops=flags.get("blocked_shops", []),
                limit_pages=1,
            )

        mm_data = None
        ebay_data = None
        ck_data = None
        scg_data = None
        csi_data = None
        gsg_data = None
        tof_data = None
        mp_data = None
        shop_result = None
        executor = self._vendor_executor
        mm_fut = executor.submit(_fetch_mm)
        ebay_fut = executor.submit(_fetch_ebay)
        ck_fut = executor.submit(_fetch_ck_single) if ck_singles_enabled else None
        scg_fut = executor.submit(_fetch_scg_single) if scg_singles_enabled else None
        csi_fut = executor.submit(_fetch_csi_single) if csi_singles_enabled else None
        gsg_fut = executor.submit(_fetch_gsg_single) if gsg_singles_enabled else None
        tof_fut = executor.submit(_fetch_tof_single) if tof_singles_enabled else None
        mp_fut = executor.submit(_fetch_mp_single) if mp_singles_enabled else None
        shop_fut = executor.submit(_fetch_shop_single) if shop_singles_enabled else None
        all_futs = [
            f for f in (mm_fut, ebay_fut, ck_fut, scg_fut, csi_fut, gsg_fut, tof_fut, mp_fut, shop_fut)
            if f is not None
        ]

        if fast_mode:
            futures_wait(all_futs, timeout=5.5, return_when=ALL_COMPLETED)
            for f in all_futs:
                if not f.done():
                    f.cancel()
            if mm_fut.done() and not mm_fut.cancelled():
                try:
                    mm_data = mm_fut.result()
                except Exception as mm_err:
                    logger.warning(f"Error querying Mighty Meeple for {item_name}: {mm_err}")
            else:
                logger.warning(f"Mighty Meeple fast_mode poll timed out for {item_name}")
            if ebay_fut.done() and not ebay_fut.cancelled():
                try:
                    ebay_data = ebay_fut.result()
                except Exception as ebay_err:
                    logger.warning(f"Error querying eBay for {item_name}: {ebay_err}")
            else:
                logger.warning(f"eBay fast_mode poll timed out for {item_name}")
            if ck_fut is not None:
                if ck_fut.done() and not ck_fut.cancelled():
                    try:
                        ck_data = ck_fut.result()
                    except Exception as ck_err:
                        logger.warning(f"Error querying Card Kingdom for {item_name}: {ck_err}")
                else:
                    logger.warning(f"Card Kingdom fast_mode poll timed out for {item_name}")
            if scg_fut is not None:
                if scg_fut.done() and not scg_fut.cancelled():
                    try:
                        scg_data = scg_fut.result()
                    except Exception as scg_err:
                        logger.warning(f"Error querying Star City Games for {item_name}: {scg_err}")
                else:
                    logger.warning(f"Star City Games fast_mode poll timed out for {item_name}")
            if csi_fut is not None:
                if csi_fut.done() and not csi_fut.cancelled():
                    try:
                        csi_data = csi_fut.result()
                    except Exception as csi_err:
                        logger.warning(f"Error querying CoolStuffInc for {item_name}: {csi_err}")
                else:
                    logger.warning(f"CoolStuffInc fast_mode poll timed out for {item_name}")
            if gsg_fut is not None:
                if gsg_fut.done() and not gsg_fut.cancelled():
                    try:
                        gsg_data = gsg_fut.result()
                    except Exception as gsg_err:
                        logger.warning(f"Error querying Get Some Game for {item_name}: {gsg_err}")
                else:
                    logger.warning(f"Get Some Game fast_mode poll timed out for {item_name}")
            if tof_fut is not None:
                if tof_fut.done() and not tof_fut.cancelled():
                    try:
                        tof_data = tof_fut.result()
                    except Exception as tof_err:
                        logger.warning(f"Error querying Twist of Fate Games for {item_name}: {tof_err}")
                else:
                    logger.warning(f"Twist of Fate Games fast_mode poll timed out for {item_name}")
            if mp_fut is not None:
                if mp_fut.done() and not mp_fut.cancelled():
                    try:
                        mp_data = mp_fut.result()
                    except Exception as mp_err:
                        logger.warning(f"Error querying ManaPool for {item_name}: {mp_err}")
                else:
                    logger.warning(f"ManaPool fast_mode poll timed out for {item_name}")
            if shop_fut is not None:
                if shop_fut.done() and not shop_fut.cancelled():
                    try:
                        shop_result = shop_fut.result()
                    except Exception as shop_err:
                        logger.warning(f"Error querying Shopify Catalog singles for {item_name}: {shop_err}")
                else:
                    logger.warning(f"Shopify Catalog singles fast_mode poll timed out for {item_name}")
        else:
            try:
                mm_data = mm_fut.result()
            except Exception as mm_err:
                logger.warning(f"Error querying Mighty Meeple for {item_name}: {mm_err}")
            try:
                ebay_data = ebay_fut.result()
            except Exception as ebay_err:
                logger.warning(f"Error querying eBay for {item_name}: {ebay_err}")
            if ck_fut is not None:
                try:
                    ck_data = ck_fut.result()
                except Exception as ck_err:
                    logger.warning(f"Error querying Card Kingdom for {item_name}: {ck_err}")
            if scg_fut is not None:
                try:
                    scg_data = scg_fut.result()
                except Exception as scg_err:
                    logger.warning(f"Error querying Star City Games for {item_name}: {scg_err}")
            if csi_fut is not None:
                try:
                    csi_data = csi_fut.result()
                except Exception as csi_err:
                    logger.warning(f"Error querying CoolStuffInc for {item_name}: {csi_err}")
            if gsg_fut is not None:
                try:
                    gsg_data = gsg_fut.result()
                except Exception as gsg_err:
                    logger.warning(f"Error querying Get Some Game for {item_name}: {gsg_err}")
            if tof_fut is not None:
                try:
                    tof_data = tof_fut.result()
                except Exception as tof_err:
                    logger.warning(f"Error querying Twist of Fate Games for {item_name}: {tof_err}")
            if mp_fut is not None:
                try:
                    mp_data = mp_fut.result()
                except Exception as mp_err:
                    logger.warning(f"Error querying ManaPool for {item_name}: {mp_err}")
            if shop_fut is not None:
                try:
                    shop_result = shop_fut.result()
                except Exception as shop_err:
                    logger.warning(f"Error querying Shopify Catalog singles for {item_name}: {shop_err}")

        return {
            "is_sealed": False,
            "repaired_name": repaired_name,
            "tcg_data": tcg_data,
            "mm_data": mm_data,
            "ebay_data": ebay_data,
            "ck_data": ck_data,
            "scg_data": scg_data,
            "csi_data": csi_data,
            "gsg_data": gsg_data,
            "tof_data": tof_data,
            "mp_data": mp_data,
            "shop_result": shop_result,
            "shop_enabled": shop_singles_enabled,
        }

    def _apply_scraped_updates(
        self,
        item: WatchlistItem,
        scraped: dict,
        existing_by_vendor: dict[str, VendorPrice],
        now: datetime,
    ) -> None:
        """Applies scraped HTTP vendor results for a single WatchlistItem into the current DB session."""
        item_id = item.id
        if scraped.get("is_sealed"):
            tcg_data = scraped.get("tcg_data")
            ck_data = scraped.get("ck_data")
            scg_data = scraped.get("scg_data")
            csi_data = scraped.get("csi_data")
            gsg_data = scraped.get("gsg_data")
            mp_data = scraped.get("mp_data")
            shop_result = scraped.get("shop_result")
            ck_enabled = scraped.get("ck_enabled", True)
            scg_enabled = scraped.get("scg_enabled", True)
            csi_enabled = scraped.get("csi_enabled", True)
            gsg_enabled = scraped.get("gsg_enabled", True)
            mp_enabled = scraped.get("mp_enabled", True)
            shop_enabled = scraped.get("shop_enabled", True)

            best_trusted_shop = shop_result.get("best_trusted") if isinstance(shop_result, dict) else None
            best_unverified_shop = shop_result.get("best_unverified") if isinstance(shop_result, dict) else None

            if tcg_data:
                mkt = tcg_data.get("market_price")
                if mkt is not None and mkt > 0:
                    item.tcgplayer_market_price = round(float(mkt), 2)
                if not item.image_uri and tcg_data.get("image_url"):
                    item.image_uri = tcg_data["image_url"]

                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name="TCGplayer",
                    price=float(tcg_data.get("price", 0.0)),
                    condition=tcg_data.get("condition", "Unopened"),
                    in_stock=bool(tcg_data.get("in_stock", False)),
                    product_url=tcg_data.get("product_url"),
                    search_url=tcg_data.get("search_url") or tcg_data.get("product_url"),
                    now=now,
                )

            if ck_enabled and ck_data:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name="Card Kingdom",
                    price=float(ck_data.get("price", 0.0)),
                    condition=ck_data.get("condition", "Unopened"),
                    in_stock=bool(ck_data.get("in_stock", False)),
                    product_url=ck_data.get("product_url"),
                    search_url=ck_data.get("search_url") or ck_data.get("product_url"),
                    now=now,
                )

            if scg_enabled and scg_data:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name="Star City Games",
                    price=float(scg_data.get("price", 0.0)),
                    condition=scg_data.get("condition", "Unopened"),
                    in_stock=bool(scg_data.get("in_stock", False)),
                    product_url=scg_data.get("product_url"),
                    search_url=scg_data.get("search_url") or scg_data.get("product_url"),
                    now=now,
                )

            if csi_enabled and csi_data:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name="CoolStuffInc",
                    price=float(csi_data.get("price", 0.0)),
                    condition=csi_data.get("condition", "Unopened"),
                    in_stock=bool(csi_data.get("in_stock", False)),
                    product_url=csi_data.get("product_url"),
                    search_url=csi_data.get("search_url") or csi_data.get("product_url"),
                    now=now,
                )

            if gsg_enabled and gsg_data:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name="Get Some Game",
                    price=float(gsg_data.get("price", 0.0)),
                    condition=gsg_data.get("condition", "Unopened"),
                    in_stock=bool(gsg_data.get("in_stock", False)),
                    product_url=gsg_data.get("product_url"),
                    search_url=gsg_data.get("search_url") or gsg_data.get("product_url"),
                    now=now,
                )

            if mp_enabled and mp_data:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name="ManaPool",
                    price=float(mp_data.get("price", 0.0)),
                    condition=mp_data.get("condition", "Unopened"),
                    in_stock=bool(mp_data.get("in_stock", False)),
                    product_url=mp_data.get("product_url"),
                    search_url=mp_data.get("search_url") or mp_data.get("product_url"),
                    now=now,
                )

            if shop_enabled and shop_result is not None:
                trusted_vname = best_trusted_shop["vendor_name"] if best_trusted_shop else None
                unverified_vname = best_unverified_shop["vendor_name"] if best_unverified_shop else None
                for vname, row in list(existing_by_vendor.items()):
                    if vname.startswith("Shop · ") and vname != trusted_vname:
                        db.session.delete(row)
                        existing_by_vendor.pop(vname, None)
                    elif vname.startswith("Shop (unverified) · ") and vname != unverified_vname:
                        db.session.delete(row)
                        existing_by_vendor.pop(vname, None)

                if best_trusted_shop:
                    self._upsert_vendor_in_map(
                        existing_by_vendor=existing_by_vendor,
                        watchlist_id=item_id,
                        vendor_name=best_trusted_shop["vendor_name"],
                        price=float(best_trusted_shop.get("price", 0.0)),
                        condition=best_trusted_shop.get("condition", "Unopened"),
                        in_stock=True,
                        product_url=best_trusted_shop.get("product_url"),
                        search_url=best_trusted_shop.get("search_url") or best_trusted_shop.get("product_url"),
                        now=now,
                    )

                if best_unverified_shop:
                    self._upsert_vendor_in_map(
                        existing_by_vendor=existing_by_vendor,
                        watchlist_id=item_id,
                        vendor_name=best_unverified_shop["vendor_name"],
                        price=float(best_unverified_shop.get("price", 0.0)),
                        condition="Unverified",
                        in_stock=False,
                        product_url=best_unverified_shop.get("product_url"),
                        search_url=best_unverified_shop.get("search_url") or best_unverified_shop.get("product_url"),
                        now=now,
                    )
            return

        # Singles update
        repaired_name = scraped.get("repaired_name")
        if repaired_name and repaired_name != item.name:
            item.name = repaired_name

        for vendor_data in (
            scraped.get("tcg_data"),
            scraped.get("mm_data"),
            scraped.get("ebay_data"),
            scraped.get("ck_data"),
            scraped.get("scg_data"),
            scraped.get("csi_data"),
            scraped.get("gsg_data"),
            scraped.get("tof_data"),
            scraped.get("mp_data"),
        ):
            if not vendor_data:
                continue
            v_name = vendor_data.get("vendor_name")
            if not v_name:
                continue
            self._upsert_vendor_in_map(
                existing_by_vendor=existing_by_vendor,
                watchlist_id=item_id,
                vendor_name=v_name,
                price=float(vendor_data.get("price", 0.0)),
                condition=vendor_data.get("condition", "NM"),
                in_stock=bool(vendor_data.get("in_stock", True)),
                product_url=vendor_data.get("product_url"),
                search_url=vendor_data.get("search_url") or vendor_data.get("product_url"),
                now=now,
            )

        shop_enabled = scraped.get("shop_enabled", False)
        shop_result = scraped.get("shop_result")
        if shop_enabled and shop_result is not None:
            best_trusted_shop = shop_result.get("best_trusted") if isinstance(shop_result, dict) else None
            best_unverified_shop = shop_result.get("best_unverified") if isinstance(shop_result, dict) else None
            trusted_vname = best_trusted_shop["vendor_name"] if best_trusted_shop else None
            unverified_vname = best_unverified_shop["vendor_name"] if best_unverified_shop else None
            for vname, row in list(existing_by_vendor.items()):
                if vname.startswith("Shop · ") and vname != trusted_vname:
                    db.session.delete(row)
                    existing_by_vendor.pop(vname, None)
                elif vname.startswith("Shop (unverified) · ") and vname != unverified_vname:
                    db.session.delete(row)
                    existing_by_vendor.pop(vname, None)

            if best_trusted_shop:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name=best_trusted_shop["vendor_name"],
                    price=float(best_trusted_shop.get("price", 0.0)),
                    condition=best_trusted_shop.get("condition", "NM"),
                    in_stock=True,
                    product_url=best_trusted_shop.get("product_url"),
                    search_url=best_trusted_shop.get("search_url") or best_trusted_shop.get("product_url"),
                    now=now,
                )

            if best_unverified_shop:
                self._upsert_vendor_in_map(
                    existing_by_vendor=existing_by_vendor,
                    watchlist_id=item_id,
                    vendor_name=best_unverified_shop["vendor_name"],
                    price=float(best_unverified_shop.get("price", 0.0)),
                    condition="Unverified",
                    in_stock=False,
                    product_url=best_unverified_shop.get("product_url"),
                    search_url=best_unverified_shop.get("search_url") or best_unverified_shop.get("product_url"),
                    now=now,
                )

    def _dispatch_item_alerts(
        self,
        item: WatchlistItem,
        scraped: dict,
        was_in_stock: dict[str, bool],
        flags: dict,
        fast_mode: bool = False,
    ) -> None:
        """Dispatches Discord restock and deal alerts for a WatchlistItem."""
        try:
            if not scraped.get("is_sealed"):
                mm_data = scraped.get("mm_data")
                ck_data = scraped.get("ck_data")
                scg_data = scraped.get("scg_data")
                csi_data = scraped.get("csi_data")
                gsg_data = scraped.get("gsg_data")
                tof_data = scraped.get("tof_data")
                mp_data = scraped.get("mp_data")

                mm_now = bool(mm_data and mm_data.get("in_stock") and mm_data.get("price", 0) > 0)
                if mm_now and not was_in_stock.get("mm") and flags.get("notify_mm", True) and bool(item.notify_mm_stock if item.notify_mm_stock is not None else True):
                    logger.info(f"Mighty Meeple restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_mm_stock_alert(item=item, mm_data=mm_data, fast_mode=fast_mode)

                ck_now = bool(ck_data and ck_data.get("in_stock") and ck_data.get("price", 0) > 0)
                if ck_now and not was_in_stock.get("ck") and flags.get("notify_ck", True) and bool(item.notify_ck_stock if item.notify_ck_stock is not None else True):
                    logger.info(f"Card Kingdom restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_ck_stock_alert(item=item, ck_data=ck_data, fast_mode=fast_mode)

                scg_now = bool(scg_data and scg_data.get("in_stock") and scg_data.get("price", 0) > 0)
                if scg_now and not was_in_stock.get("scg") and flags.get("notify_scg", True) and bool(item.notify_scg_stock if item.notify_scg_stock is not None else True):
                    logger.info(f"Star City Games restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_scg_stock_alert(item=item, scg_data=scg_data, fast_mode=fast_mode)

                csi_now = bool(csi_data and csi_data.get("in_stock") and csi_data.get("price", 0) > 0)
                if csi_now and not was_in_stock.get("csi") and flags.get("notify_csi", True) and bool(item.notify_csi_stock if item.notify_csi_stock is not None else True):
                    logger.info(f"CoolStuffInc restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_csi_stock_alert(item=item, csi_data=csi_data, fast_mode=fast_mode)

                gsg_now = bool(gsg_data and gsg_data.get("in_stock") and gsg_data.get("price", 0) > 0)
                if gsg_now and not was_in_stock.get("gsg") and flags.get("notify_gsg", True) and bool(item.notify_gsg_stock if item.notify_gsg_stock is not None else True):
                    logger.info(f"Get Some Game restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_gsg_stock_alert(item=item, gsg_data=gsg_data, fast_mode=fast_mode)

                tof_now = bool(tof_data and tof_data.get("in_stock") and tof_data.get("price", 0) > 0)
                if tof_now and not was_in_stock.get("tof") and flags.get("notify_tof", True) and bool(item.notify_tof_stock if item.notify_tof_stock is not None else True):
                    logger.info(f"Twist of Fate Games restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_tof_stock_alert(item=item, tof_data=tof_data, fast_mode=fast_mode)

                mp_now = bool(mp_data and mp_data.get("in_stock") and mp_data.get("price", 0) > 0)
                if mp_now and not was_in_stock.get("mp") and flags.get("notify_mp", True) and bool(item.notify_mp_stock if item.notify_mp_stock is not None else True):
                    logger.info(f"ManaPool restock detected for {item.name}! Dispatching stock alert...")
                    self.send_discord_mp_stock_alert(item=item, mp_data=mp_data, fast_mode=fast_mode)

            if item.is_deal:
                best = item.best_vendor
                if best:
                    self.send_discord_deal_alert(
                        item=item,
                        best_vendor=best,
                        savings_amount=item.savings_amount,
                        savings_percent=item.savings_percent,
                        fast_mode=fast_mode,
                    )
        except Exception as notify_err:
            logger.warning(f"Error dispatching Discord alert for {item.name}: {notify_err}")

    def poll_sealed_item(self, item: WatchlistItem, notify: bool = True, fast_mode: bool = False) -> dict:
        """
        Polls live prices for a watched sealed MTG product across:
          1. TCGplayer (lowest landed price + official market baseline)
          2. Card Kingdom (public sealed pricelist)
          3. Shopify Global Catalog / Shop app (trusted + unverified offers with scam filter)
        """
        item_id = item.id
        item_name = item.name
        target = self._snapshot_item(item)
        flags = self._load_poll_flags(include_shop_lists=True)
        scraped = self._scrape_sealed_target(target, flags, fast_mode=fast_mode)

        now = datetime.now(timezone.utc)
        for db_attempt in range(2):
            try:
                existing_rows = VendorPrice.query.filter_by(watchlist_id=item_id).all()
                existing_by_vendor = {vp.vendor_name: vp for vp in existing_rows}
                self._apply_scraped_updates(item, scraped, existing_by_vendor, now)
                db.session.commit()
                break
            except (OperationalError, DBAPIError) as db_err:
                logger.warning(f"DB error committing sealed VendorPrice for {item_name}: {db_err}")
                try:
                    db.session.rollback()
                except Exception:
                    pass
                if db_attempt == 0 and item_id is not None:
                    item = db.session.get(WatchlistItem, item_id)
                    if item is None:
                        return {
                            "card_id": item_id,
                            "card_name": item_name,
                            "is_deal": False,
                            "lowest_price": None,
                            "mm_in_stock": False,
                            "ck_in_stock": False,
                            "scg_in_stock": False,
                            "csi_in_stock": False,
                            "gsg_in_stock": False,
                            "tof_in_stock": False,
                            "mp_in_stock": False,
                            "vendors": [],
                        }
                    continue
                raise

        if item is None and item_id is not None:
            item = db.session.get(WatchlistItem, item_id)

        if notify and item is not None:
            self._dispatch_item_alerts(item, scraped, target["was_in_stock"], flags, fast_mode=fast_mode)

        return {
            "card_id": item.id if item else item_id,
            "card_name": item.name if item else item_name,
            "is_deal": item.is_deal if item else False,
            "lowest_price": item.lowest_in_stock_price if item else None,
            "mm_in_stock": False,
            "ck_in_stock": item.ck_in_stock if item else False,
            "scg_in_stock": item.scg_in_stock if item else False,
            "csi_in_stock": item.csi_in_stock if item else False,
            "gsg_in_stock": item.gsg_in_stock if item else False,
            "tof_in_stock": item.tof_in_stock if item else False,
            "mp_in_stock": item.mp_in_stock if item else False,
            "vendors": [v.to_dict() for v in item.vendor_prices] if item else [],
        }

    def poll_card(self, item: WatchlistItem, notify: bool = True, fast_mode: bool = False) -> dict:
        """
        Polls all providers for a single WatchlistItem, upserts VendorPrice records,
        and dispatches a Discord deal alert if a new deal threshold is met.
        """
        if item.is_sealed and item.tcgplayer_product_id:
            return self.poll_sealed_item(item, notify=notify, fast_mode=fast_mode)

        item_id = item.id
        item_name = item.name
        target = self._snapshot_item(item)
        flags = self._load_poll_flags(include_shop_lists=True)
        scraped = self._scrape_single_target(target, flags, fast_mode=fast_mode)

        now = datetime.now(timezone.utc)
        for db_attempt in range(2):
            try:
                existing_rows = VendorPrice.query.filter_by(watchlist_id=item_id).all()
                existing_by_vendor = {vp.vendor_name: vp for vp in existing_rows}
                self._apply_scraped_updates(item, scraped, existing_by_vendor, now)
                db.session.commit()
                break
            except (OperationalError, DBAPIError) as db_err:
                logger.warning(f"DB error committing VendorPrice for {item_name} (attempt {db_attempt + 1}/2): {db_err}")
                try:
                    db.session.rollback()
                except Exception:
                    pass
                if db_attempt == 0 and item_id is not None:
                    item = db.session.get(WatchlistItem, item_id)
                    if item is None:
                        return {
                            "card_id": item_id,
                            "card_name": item_name,
                            "is_deal": False,
                            "lowest_price": None,
                            "mm_in_stock": False,
                            "ck_in_stock": False,
                            "scg_in_stock": False,
                            "csi_in_stock": False,
                            "gsg_in_stock": False,
                            "tof_in_stock": False,
                            "mp_in_stock": False,
                            "vendors": [],
                        }
                    continue
                raise

        if item is None and item_id is not None:
            item = db.session.get(WatchlistItem, item_id)

        if notify and item is not None:
            self._dispatch_item_alerts(item, scraped, target["was_in_stock"], flags, fast_mode=fast_mode)

        return {
            "card_id": item.id if item else item_id,
            "card_name": item.name if item else item_name,
            "is_deal": item.is_deal if item else False,
            "lowest_price": item.lowest_in_stock_price if item else None,
            "mm_in_stock": item.mm_in_stock if item else False,
            "ck_in_stock": item.ck_in_stock if item else False,
            "scg_in_stock": item.scg_in_stock if item else False,
            "csi_in_stock": item.csi_in_stock if item else False,
            "gsg_in_stock": item.gsg_in_stock if item else False,
            "tof_in_stock": item.tof_in_stock if item else False,
            "mp_in_stock": item.mp_in_stock if item else False,
            "vendors": [v.to_dict() for v in item.vendor_prices] if item else [],
        }

    def _prefetch_scryfall_batch_targets(self, targets: list[dict]) -> None:
        """Batch-prefetches Scryfall metadata and specific printing IDs from plain target dicts."""
        try:
            singles = [t for t in targets if not t.get("is_sealed")]
            if not singles:
                return
            names = [t["name"] for t in singles if t.get("name")]
            if names:
                self.scryfall.get_cards_collection(names, fallback_named=False)
            spec_ids = [t["scryfall_id"] for t in singles if not t.get("is_any_version") and t.get("scryfall_id")]
            if spec_ids:
                self.scryfall.prefetch_cards_by_ids(spec_ids)
        except Exception as e:
            logger.debug(f"Scryfall batch prefetch skipped: {e}")

    def _prefetch_scryfall_batch(self, items: list[WatchlistItem]) -> None:
        """Batch-prefetches Scryfall metadata and specific printing IDs prior to polling loops."""
        try:
            singles = [it for it in items if not it.is_sealed]
            if not singles:
                return
            names = [it.name for it in singles if it.name]
            if names:
                self.scryfall.get_cards_collection(names, fallback_named=False)
            spec_ids = [it.scryfall_id for it in singles if not it.is_any_version and it.scryfall_id]
            if spec_ids:
                self.scryfall.prefetch_cards_by_ids(spec_ids)
        except Exception as e:
            logger.debug(f"Scryfall batch prefetch skipped: {e}")

    def poll_all_cards(self, notify: bool = True) -> list[dict]:
        """
        Polls prices for all cards in the database using 3 decoupled phases:
          1. Short DB read (snapshot targets & flags, then release Postgres connection)
          2. Pure HTTP scraping across all vendors (zero DB queries/commits)
          3. Single bulk DB commit + telemetry update + Discord alerts
        """
        is_testing = self._is_testing_env()

        # Phase 1: Short DB read
        items = WatchlistItem.query.filter_by(is_active=True).all()
        targets = [self._snapshot_item(it) for it in items]
        has_sealed = any(t["is_sealed"] and t["tcgplayer_product_id"] for t in targets)
        flags = self._load_poll_flags(include_shop_lists=has_sealed)

        if not is_testing and db.engine.dialect.name != "sqlite":
            try:
                db.session.remove()
                db.engine.dispose()
            except Exception as disp_err:
                logger.debug(f"DB engine dispose before scrape skipped: {disp_err}")

        logger.info(f"Starting scheduled poll for {len(targets)} watchlist items...")

        # Phase 2: Pure HTTP scraping (zero DB calls)
        self._prefetch_scryfall_batch_targets(targets)
        scraped_pairs: list[tuple[dict, dict | None]] = []
        for idx, target in enumerate(targets):
            scraped = None
            try:
                if target["is_sealed"] and target["tcgplayer_product_id"]:
                    scraped = self._scrape_sealed_target(target, flags, fast_mode=False)
                else:
                    scraped = self._scrape_single_target(target, flags, fast_mode=False)
            except Exception as e:
                logger.error(f"Error polling card {target['name']} (ID: {target['id']}): {e}")
            scraped_pairs.append((target, scraped))

            # Polite inter-target pacing to avoid vendor 429 rate limits
            if idx < len(targets) - 1 and not is_testing:
                time.sleep(0.5)

        # Phase 3: Single bulk DB write + telemetry + alerts
        now = datetime.now(timezone.utc)
        items_by_id: dict[int, WatchlistItem] = {}
        committed_pairs: list[tuple[dict, dict, WatchlistItem]] = []
        for db_attempt in range(2):
            try:
                all_items = WatchlistItem.query.options(joinedload(WatchlistItem.user)).filter_by(is_active=True).all()
                items_by_id = {it.id: it for it in all_items}

                committed_pairs = []
                for target, scraped in scraped_pairs:
                    if scraped is None:
                        continue
                    item = items_by_id.get(target["id"])
                    if item is None:
                        continue
                    existing_map = {vp.vendor_name: vp for vp in (item.vendor_prices or [])}
                    self._apply_scraped_updates(item, scraped, existing_map, now)
                    committed_pairs.append((target, scraped, item))

                db.session.commit()
                break
            except (OperationalError, DBAPIError) as db_err:
                logger.warning(f"DB error during bulk surveillance commit (attempt {db_attempt + 1}/2): {db_err}")
                try:
                    db.session.rollback()
                except Exception:
                    pass
                if db_attempt == 0:
                    continue
                raise

        summary: list[dict] = []
        for target, scraped, item in committed_pairs:
            is_sealed_item = bool(scraped.get("is_sealed"))
            summary.append({
                "card_id": item.id,
                "card_name": item.name,
                "is_deal": item.is_deal,
                "lowest_price": item.lowest_in_stock_price,
                "mm_in_stock": False if is_sealed_item else item.mm_in_stock,
                "ck_in_stock": item.ck_in_stock,
                "scg_in_stock": item.scg_in_stock,
                "csi_in_stock": item.csi_in_stock,
                "gsg_in_stock": item.gsg_in_stock,
                "tof_in_stock": item.tof_in_stock,
                "mp_in_stock": item.mp_in_stock,
                "vendors": [v.to_dict() for v in item.vendor_prices],
            })

        deals_found = sum(1 for s in summary if s.get("is_deal"))
        try:
            SystemSetting.record_successful_run(
                "registry",
                dt=now,
                extra_updates={
                    "last_poll_count": len(summary),
                    "last_poll_deals": deals_found,
                    "last_poll_status": (
                        f"Surveillance cycle complete: {len(summary)} targets monitored, "
                        f"{deals_found} active deals triggered."
                    ),
                },
            )
        except Exception as e:
            logger.debug(f"Could not persist telemetry to SystemSetting: {e}")

        # Record persistent audit telemetry in ActivityLog for historical tracking
        try:
            target_user_id = targets[0]["user_id"] if targets else None
            admin_user = User.query.filter_by(is_admin=True).first() if not target_user_id else None
            effective_uid = target_user_id or (admin_user.id if admin_user else None)
            admin_email = admin_user.email if admin_user else "system.worker@chimera.local"
            sweep_log = ActivityLog(
                user_id=effective_uid,
                user_email=admin_email,
                action="SURVEILLANCE_SWEEP",
                endpoint="worker.poll_all_cards",
                details=(
                    f"Surveillance cycle complete: {len(summary)} targets monitored, "
                    f"{deals_found} active deals detected."
                ),
                created_at=now,
            )
            db.session.add(sweep_log)
            db.session.commit()
        except Exception as log_err:
            logger.debug(f"Could not record ActivityLog for surveillance sweep: {log_err}")

        if notify:
            for target, scraped, item in committed_pairs:
                self._dispatch_item_alerts(
                    item,
                    scraped,
                    target["was_in_stock"],
                    flags,
                    fast_mode=False,
                )

        logger.info(f"Completed poll for all watchlist items ({len(summary)} scanned, {deals_found} deals).")
        return summary

    def poll_user_cards(
        self,
        items: list[WatchlistItem],
        notify: bool = True,
        fast_mode: bool = False,
        progress_cb=None,
    ) -> list[dict]:
        """Polls prices for a specific user's WatchlistItems."""
        items = [it for it in (items or []) if getattr(it, "is_active", True)]
        summary = []
        total = len(items)
        self._prefetch_scryfall_batch(items)
        for idx, item in enumerate(items):
            try:
                res = self.poll_card(item, notify=notify, fast_mode=fast_mode)
                summary.append(res)
            except Exception as e:
                logger.error(f"Error polling card {item.name} (ID: {item.id}): {e}")

            if progress_cb is not None:
                try:
                    progress_cb(idx + 1, total)
                except Exception:
                    pass

            # Polite inter-target pacing to avoid vendor 429 rate limits
            if idx < total - 1:
                time.sleep(0.15 if fast_mode else 0.5)
        return summary

    def get_effective_webhook_url(
        self,
        user: User | None = None,
        override_url: str | None = None,
        is_test_event: bool = False,
    ) -> str | None:
        """
        Determines the target Discord webhook URL using the following priority hierarchy:
        1. Explicit override URL (e.g. from UI verification test field before saving)
        2. Testing / automated test environment (routes to DISCORD_TEST_WEBHOOK_URL)
        3. Per-user configured discord_webhook_url (if user/owner is present)
        4. Global default DISCORD_WEBHOOK_URL from configuration / environment
        """
        # 1. Explicit override / testing argument
        if override_url and str(override_url).strip():
            valid, clean_url = User.validate_discord_webhook_url(override_url)
            if valid and clean_url:
                return clean_url

        # Check if running in automated test mode
        is_testing = False
        if self.app and self.app.config.get("TESTING"):
            is_testing = True
        elif is_test_event:
            is_testing = True

        # 2. Automated test environment
        if is_testing:
            test_url = (
                (self.app.config.get("DISCORD_TEST_WEBHOOK_URL") if self.app else "")
                or Config.DISCORD_TEST_WEBHOOK_URL
            )
            if test_url:
                return test_url
            if self.app and self.app.config.get("TESTING"):
                return None  # In testing without test webhook configured, avoid hitting production URLs

        # 3. Per-user configured webhook
        if user and user.discord_webhook_url:
            valid, clean_url = User.validate_discord_webhook_url(user.discord_webhook_url)
            if valid and clean_url:
                return clean_url

        # 4. System default fallback
        global_url = (
            (self.app.config.get("DISCORD_WEBHOOK_URL") if self.app else "")
            or Config.DISCORD_WEBHOOK_URL
        )
        return global_url if global_url else None

    def send_discord_deal_alert(
        self,
        item: WatchlistItem,
        best_vendor: VendorPrice,
        savings_amount: float,
        savings_percent: float,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed for an active deal."""
        target_user = user or (item.user if item else None)
        dest_url = self.get_effective_webhook_url(user=target_user, override_url=webhook_url)

        if not dest_url:
            logger.debug(f"No Discord webhook configured for user/system; skipping deal alert for {item.name if item else 'target'}.")
            return False

        try:
            # Build multi-vendor price comparison string
            comparison_lines = []
            if item:
                for vp in item.vendor_prices:
                    stock_tag = "✓ In Stock" if vp.in_stock else "✗ Out of Stock"
                    price_tag = f"${vp.price:.2f}" if vp.price > 0 else "N/A"
                    prefix = "★ **" if vp.id == best_vendor.id else ""
                    suffix = "** (Best Deal)" if vp.id == best_vendor.id else ""
                    comparison_lines.append(f"{prefix}{vp.vendor_name}: {price_tag} [{stock_tag}] ({vp.condition}){suffix}")

            comparison_text = "\n".join(comparison_lines) if comparison_lines else "No vendor data"

            fields = [
                {
                    "name": "Target Price",
                    "value": f"${item.target_price:.2f}" if item and item.target_price else "Not set",
                    "inline": True,
                },
                {
                    "name": "Deal Price",
                    "value": f"**${best_vendor.price:.2f}** ({best_vendor.vendor_name})",
                    "inline": True,
                },
                {
                    "name": "Savings",
                    "value": f"**${savings_amount:.2f}** ({savings_percent:.1f}%)",
                    "inline": True,
                },
            ]
            if item:
                liq = item.supply_liquidity
                if liq.get("status") != "unknown" and liq.get("label"):
                    icon = {"scarce": "🔥", "limited": "⚡", "easy": "✓", "out_of_stock": "✗"}.get(liq["status"], "•")
                    fields.append({
                        "name": "Supply",
                        "value": f"{icon} {liq['label']} ({liq['in_stock_count']}/{liq['tracked_store_count']} stores)",
                        "inline": True,
                    })
            fields.append({
                "name": "Live Price Comparison",
                "value": comparison_text,
                "inline": False,
            })

            if best_vendor.product_url:
                fields.append({
                    "name": "Direct Purchase",
                    "value": f"[Click here to buy on {best_vendor.vendor_name}]({best_vendor.product_url})",
                    "inline": False,
                })

            set_label = "Any Version" if (item and item.is_any_version) else (item.set_code if item else "Unknown")
            finish_label = item.finish.capitalize() if item else "Nonfoil"
            item_name = item.name if item else "Monitored Card"
            embed = {
                "title": f"🚨 Priority Deal: {item_name}",
                "description": f"**Set:** {set_label} | **Finish:** {finish_label}",
                "color": 0xDC143C,  # Tactical Crimson
                "fields": fields,
                "footer": {
                    "text": "Chimaera MTG Tactical Intelligence",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            if item and item.image_uri:
                embed["thumbnail"] = {"url": item.image_uri}

            payload = {
                "username": "Chimaera Deal Tracker",
                "embeds": [embed],
            }

            max_attempts = 1 if fast_mode else 2
            req_timeout = 5 if fast_mode else 10
            for attempt in range(max_attempts):
                resp = requests.post(dest_url, json=payload, timeout=req_timeout)
                if resp.status_code in (200, 204):
                    logger.info(f"Discord deal alert sent successfully for {item_name} to {dest_url[:45]}...")
                    if not fast_mode:
                        time.sleep(0.5)
                    return True
                elif resp.status_code == 429:
                    if fast_mode or attempt + 1 >= max_attempts:
                        break
                    retry_sec = 2.0
                    try:
                        retry_sec = float(resp.json().get("retry_after", 2.0))
                    except Exception:
                        pass
                    logger.warning(f"Discord webhook rate limited (429) for {dest_url[:45]}. Retrying in {retry_sec:.1f}s...")
                    time.sleep(retry_sec)
                    continue
                elif resp.status_code in (401, 404):
                    logger.warning(f"Discord webhook invalid/unauthorized ({resp.status_code}) for {dest_url[:45]}...")
                    break
                else:
                    logger.warning(f"Discord webhook failed with status code {resp.status_code}: {resp.text}")
                    break
        except Exception as e:
            logger.error(f"Failed to send Discord webhook deal alert: {e}")

        return False

    def _send_discord_vendor_stock_alert(
        self,
        vendor_name: str,
        emoji: str,
        color: int,
        item: WatchlistItem,
        vendor_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Shared helper to dispatch a rich Discord Webhook embed for vendor in-stock restocks."""
        target_user = user or (item.user if item else None)
        dest_url = self.get_effective_webhook_url(user=target_user, override_url=webhook_url)

        if not dest_url:
            logger.debug(f"No Discord Webhook URL configured; skipping {vendor_name} stock alert for {item.name if item else 'target'}.")
            return False

        try:
            price_val = float(vendor_data.get("price", 0.0))
            condition_val = vendor_data.get("condition", "NM")
            product_url = vendor_data.get("product_url")
            set_label = "Any Version" if (item and item.is_any_version) else (item.set_code if item else "Unknown")
            item_name = item.name if item else "Monitored Card"
            finish_label = item.finish.capitalize() if item else "Nonfoil"

            fields = [
                {
                    "name": f"{vendor_name} Price",
                    "value": f"**${price_val:.2f}** ({condition_val})",
                    "inline": True,
                },
                {
                    "name": "Stock Status",
                    "value": "✓ **IN STOCK NOW**",
                    "inline": True,
                },
            ]

            if item and item.target_price:
                fields.append({
                    "name": "Your Target Threshold",
                    "value": f"${item.target_price:.2f}",
                    "inline": True,
                })

            if item and item.market_price:
                fields.append({
                    "name": "TCGplayer Market Ref",
                    "value": f"${item.market_price:.2f}",
                    "inline": True,
                })

            if product_url:
                fields.append({
                    "name": "Direct Purchase",
                    "value": f"[🛒 Buy Now on {vendor_name}]({product_url})",
                    "inline": False,
                })

            fields.append({
                "name": "Alert Configuration",
                "value": f"You can toggle {vendor_name} stock alerts on or off anytime in the Chimaera Target Registry.",
                "inline": False,
            })

            embed = {
                "title": f"{emoji} {vendor_name} In-Stock: {item_name}",
                "description": f"**Set:** {set_label} | **Finish:** {finish_label}",
                "color": color,
                "fields": fields,
                "footer": {
                    "text": f"Chimaera MTG Tactical Intelligence // {vendor_name} Surveillance",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            if item and item.image_uri:
                embed["thumbnail"] = {"url": item.image_uri}

            payload = {
                "username": "Chimaera Stock Monitor",
                "embeds": [embed],
            }

            max_attempts = 1 if fast_mode else 2
            req_timeout = 5 if fast_mode else 10
            for attempt in range(max_attempts):
                resp = requests.post(dest_url, json=payload, timeout=req_timeout)
                if resp.status_code in (200, 204):
                    logger.info(f"Discord {vendor_name} stock alert sent successfully for {item_name} to {dest_url[:45]}...")
                    if not fast_mode:
                        time.sleep(0.5)
                    return True
                elif resp.status_code == 429:
                    if fast_mode or attempt + 1 >= max_attempts:
                        break
                    retry_sec = 2.0
                    try:
                        retry_sec = float(resp.json().get("retry_after", 2.0))
                    except Exception:
                        pass
                    logger.warning(f"Discord webhook rate limited (429) for {dest_url[:45]}. Retrying in {retry_sec:.1f}s...")
                    time.sleep(retry_sec)
                    continue
                elif resp.status_code in (401, 404):
                    logger.warning(f"Discord webhook invalid/unauthorized ({resp.status_code}) for {dest_url[:45]}...")
                    break
                else:
                    logger.warning(f"Discord {vendor_name} alert failed with status code {resp.status_code}: {resp.text}")
                    break
        except Exception as e:
            logger.error(f"Failed to send Discord {vendor_name} stock alert: {e}")

        return False

    def send_discord_mm_stock_alert(
        self,
        item: WatchlistItem,
        mm_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for Mighty Meeple in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="Mighty Meeple",
            emoji="🎲",
            color=0x00CED1,
            item=item,
            vendor_data=mm_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_discord_ck_stock_alert(
        self,
        item: WatchlistItem,
        ck_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for Card Kingdom in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="Card Kingdom",
            emoji="👑",
            color=0x8B5CF6,
            item=item,
            vendor_data=ck_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_discord_scg_stock_alert(
        self,
        item: WatchlistItem,
        scg_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for Star City Games in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="Star City Games",
            emoji="⭐",
            color=0xF59E0B,
            item=item,
            vendor_data=scg_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_discord_csi_stock_alert(
        self,
        item: WatchlistItem,
        csi_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for CoolStuffInc in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="CoolStuffInc",
            emoji="❄️",
            color=0x38BDF8,
            item=item,
            vendor_data=csi_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_discord_gsg_stock_alert(
        self,
        item: WatchlistItem,
        gsg_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for Get Some Game in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="Get Some Game",
            emoji="🎮",
            color=0xEC4899,
            item=item,
            vendor_data=gsg_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_discord_tof_stock_alert(
        self,
        item: WatchlistItem,
        tof_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for Twist of Fate Games in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="Twist of Fate Games",
            emoji="🌀",
            color=0x84CC16,
            item=item,
            vendor_data=tof_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_discord_mp_stock_alert(
        self,
        item: WatchlistItem,
        mp_data: dict,
        user: User | None = None,
        webhook_url: str | None = None,
        fast_mode: bool = False,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed specifically for ManaPool in-stock restocks."""
        return self._send_discord_vendor_stock_alert(
            vendor_name="ManaPool",
            emoji="💧",
            color=0xF97316,
            item=item,
            vendor_data=mp_data,
            user=user,
            webhook_url=webhook_url,
            fast_mode=fast_mode,
        )

    def send_test_discord_notification(
        self,
        webhook_url: str | None = None,
        user: User | None = None,
    ) -> tuple[bool, str]:
        """Sends a verification ping to the specified, user, or test Discord Webhook."""
        dest_url = self.get_effective_webhook_url(user=user, override_url=webhook_url, is_test_event=True)
        if not dest_url:
            return False, "No Discord Webhook URL is configured or provided for testing."

        valid, clean_url = User.validate_discord_webhook_url(dest_url)
        if not valid:
            return False, clean_url

        try:
            dest_label = "User Channel" if (user and user.discord_webhook_url == clean_url) else ("Custom Test Webhook" if webhook_url else "Dedicated Test Channel")
            payload = {
                "username": "Chimaera Tactical Intelligence",
                "embeds": [
                    {
                        "title": "🛰️ Chimaera Webhook Telemetry Test",
                        "description": "Tactical market surveillance webhook integration is successfully configured and operational!",
                        "color": 0x008080,  # Sophisticated Teal
                        "fields": [
                            {"name": "Status", "value": "✓ Online & Monitoring", "inline": True},
                            {"name": "Engine", "value": "Chimaera v1.0", "inline": True},
                            {"name": "Routing", "value": dest_label, "inline": False},
                        ],
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "footer": {"text": "Chimaera MTG Market Surveillance"},
                    }
                ],
            }
            resp = requests.post(clean_url, json=payload, timeout=8)
            if resp.status_code in (200, 204):
                return True, "Test webhook delivered successfully to Discord!"
            elif resp.status_code == 429:
                return False, "Discord returned Rate Limit (429). Please try again in a few seconds."
            elif resp.status_code in (401, 404):
                return False, f"Discord rejected webhook URL (HTTP {resp.status_code}). Please verify the webhook URL."
            return False, f"Discord returned status {resp.status_code}: {resp.text}"
        except Exception as e:
            return False, f"Connection failed: {str(e)}"

    def sync_microcenter(self, notify: bool = True) -> dict:
        """Executes a full scrape and sync of MicroCenter Charlotte store inventory."""
        logger.info("Executing MicroCenter Charlotte store synchronization...")
        return self.microcenter.sync_inventory(notify=notify, deal_engine=self)

    def send_discord_microcenter_price_alert(
        self,
        item: MicrocenterItem,
        old_price: float,
        new_price: float,
        user: User | None = None,
        webhook_url: str | None = None,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed when a MicroCenter product price changes."""
        dest_url = self.get_effective_webhook_url(user=user, override_url=webhook_url)
        if not dest_url:
            logger.debug(f"No Discord webhook configured; skipping MicroCenter price alert for {item.name}.")
            return False

        try:
            delta = round(new_price - old_price, 2)
            pct = round((delta / old_price) * 100.0, 1) if old_price > 0 else 0.0
            is_drop = delta < 0
            change_label = f"Price Drop ({pct:+.1f}%)" if is_drop else f"Price Increase ({pct:+.1f}%)"
            embed_color = 0xDC143C if is_drop else 0x00CED1  # Crimson for deal/drop, Teal for change

            stock_label = item.stock_text or (f"{item.stock_count} IN STOCK" if item.stock_count is not None else "In Stock")
            if not item.in_stock:
                stock_label = "✗ OUT OF STOCK"

            fields = [
                {
                    "name": "Previous Price",
                    "value": f"${old_price:.2f}",
                    "inline": True,
                },
                {
                    "name": "New Price",
                    "value": f"**${new_price:.2f}**",
                    "inline": True,
                },
                {
                    "name": "Change",
                    "value": f"**{'-' if delta < 0 else '+'}${abs(delta):.2f}** ({pct:+.1f}%)",
                    "inline": True,
                },
                {
                    "name": "Charlotte Store Stock",
                    "value": f"📍 {stock_label}",
                    "inline": True,
                },
                {
                    "name": "Store Location",
                    "value": f"MicroCenter Store #{item.store_id} ({item.store_name}, NC)",
                    "inline": True,
                },
                {
                    "name": "SKU / Item ID",
                    "value": f"`{item.sku}`",
                    "inline": True,
                },
            ]

            if item.product_url:
                fields.append({
                    "name": "Direct Product Link",
                    "value": f"[🛒 View on MicroCenter.com]({item.product_url})",
                    "inline": False,
                })

            embed = {
                "title": f"🏷️ MicroCenter Price Alert: {item.name}",
                "description": f"**{change_label}** detected at MicroCenter Charlotte store.",
                "color": embed_color,
                "fields": fields,
                "footer": {
                    "text": "Chimaera MTG Tactical Intelligence // MicroCenter Charlotte Surveillance",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            if item.image_url:
                embed["thumbnail"] = {"url": item.image_url}

            payload = {
                "username": "Chimaera MicroCenter Monitor",
                "embeds": [embed],
            }

            resp = requests.post(dest_url, json=payload, timeout=8)
            if resp.status_code in (200, 204):
                logger.info(f"Discord MicroCenter price alert sent for {item.name} to {dest_url[:45]}...")
                return True
            else:
                logger.warning(f"Discord MicroCenter alert failed with status code {resp.status_code}: {resp.text}")
        except Exception as e:
            logger.error(f"Failed to send Discord MicroCenter price alert: {e}")

        return False

    def send_discord_microcenter_restock_alert(
        self,
        item: MicrocenterItem,
        user: User | None = None,
        webhook_url: str | None = None,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed when a MicroCenter product restocks."""
        dest_url = self.get_effective_webhook_url(user=user, override_url=webhook_url)
        if not dest_url:
            return False

        try:
            stock_label = item.stock_text or (f"{item.stock_count} IN STOCK" if item.stock_count is not None else "In Stock")
            fields = [
                {
                    "name": "Current Price",
                    "value": f"**${item.current_price:.2f}**",
                    "inline": True,
                },
                {
                    "name": "Stock Level",
                    "value": f"✓ **{stock_label}**",
                    "inline": True,
                },
                {
                    "name": "Store Location",
                    "value": f"MicroCenter Store #{item.store_id} ({item.store_name}, NC)",
                    "inline": True,
                },
            ]

            if item.product_url:
                fields.append({
                    "name": "Direct Product Link",
                    "value": f"[🛒 Buy Now on MicroCenter.com]({item.product_url})",
                    "inline": False,
                })

            embed = {
                "title": f"📦 MicroCenter Restock: {item.name}",
                "description": "Product is back in stock at MicroCenter Charlotte!",
                "color": 0x00CED1,  # Tactical Teal
                "fields": fields,
                "footer": {
                    "text": "Chimaera MTG Tactical Intelligence // MicroCenter Charlotte Surveillance",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            if item.image_url:
                embed["thumbnail"] = {"url": item.image_url}

            payload = {
                "username": "Chimaera Stock Monitor",
                "embeds": [embed],
            }

            resp = requests.post(dest_url, json=payload, timeout=8)
            return resp.status_code in (200, 204)
        except Exception as e:
            logger.error(f"Failed to send Discord MicroCenter restock alert: {e}")
            return False

    def send_discord_microcenter_low_stock_alert(
        self,
        item: MicrocenterItem,
        user: User | None = None,
        webhook_url: str | None = None,
    ) -> bool:
        """Dispatches a rich Discord Webhook embed when a MicroCenter product first hits low stock (<= 5 units)."""
        dest_url = self.get_effective_webhook_url(user=user, override_url=webhook_url)
        if not dest_url:
            return False

        try:
            stock_count_val = item.stock_count if item.stock_count is not None else "Low"
            item_display = item.display_name if hasattr(item, "display_name") else item.name
            fields = [
                {
                    "name": "Current Price",
                    "value": f"**${item.current_price:.2f}**",
                    "inline": True,
                },
                {
                    "name": "Charlotte Inventory Level",
                    "value": f"⚠️ **{stock_count_val} UNITS REMAINING**",
                    "inline": True,
                },
                {
                    "name": "Store Location",
                    "value": f"MicroCenter Store #{item.store_id} ({item.store_name}, NC)",
                    "inline": True,
                },
                {
                    "name": "SKU / Item ID",
                    "value": f"`{item.sku}`",
                    "inline": True,
                },
            ]

            if item.product_url:
                fields.append({
                    "name": "MicroCenter Product Link",
                    "value": f"[🛒 View on MicroCenter.com]({item.product_url})",
                    "inline": False,
                })

            embed = {
                "title": f"⚠️ MicroCenter Low Stock Alert: {item_display}",
                "description": f"Inventory running low at MicroCenter Charlotte! Only **{stock_count_val} units left** in store.",
                "color": 0xF59E0B,  # Tactical Amber
                "fields": fields,
                "footer": {
                    "text": "Chimaera MTG Tactical Intelligence // MicroCenter Charlotte Surveillance",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            payload = {
                "username": "Chimaera Stock Monitor",
                "embeds": [embed],
            }

            resp = requests.post(dest_url, json=payload, timeout=8)
            return resp.status_code in (200, 204)
        except Exception as e:
            logger.error(f"Failed to send Discord MicroCenter low stock alert: {e}")
            return False
