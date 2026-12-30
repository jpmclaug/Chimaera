import json
import re
import secrets
import statistics
import threading
import time
from datetime import datetime, timezone, timedelta
from flask import current_app, has_app_context
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func
from sqlalchemy.orm import deferred, column_property, validates

db = SQLAlchemy()


def utc_now():
    """Returns current UTC datetime."""
    return datetime.now(timezone.utc)


class User(db.Model):
    """Registered user account authenticated via Google OAuth."""

    __tablename__ = "user"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, index=True, nullable=False)
    name = db.Column(db.String(255), nullable=True)
    picture = db.Column(db.Text, nullable=True)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    discord_webhook_url = db.Column(db.String(500), nullable=True)
    inventory_gdrive_url = db.Column(db.Text, nullable=True)
    inventory_gdrive_file_id = db.Column(db.String(128), nullable=True)
    inventory_gdrive_file_name = db.Column(db.String(255), nullable=True)
    inventory_gdrive_sha256 = db.Column(db.String(64), nullable=True)
    api_token = db.Column(db.String(64), unique=True, index=True, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    last_login = db.Column(db.DateTime, nullable=True)

    # Relationships
    watchlist_items = db.relationship(
        "WatchlistItem",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )
    deck_analyses = db.relationship(
        "DeckAnalysis",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )
    inventory_cards = db.relationship(
        "UserInventoryCard",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )
    secret_lair_analyses = db.relationship(
        "SecretLairAnalysis",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )
    card_add_analyses = db.relationship(
        "CardAddAnalysis",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )
    playtest_sessions = db.relationship(
        "CommanderPlaytestSession",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )
    tcgplayer_orders = db.relationship(
        "TCGPlayerOrder",
        backref=db.backref("user", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
    )


    DISCORD_WEBHOOK_REGEX = re.compile(
        r"^https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]+/?$"
    )

    @staticmethod
    def validate_discord_webhook_url(url: str | None) -> tuple[bool, str]:
        """
        Validates whether a URL is a valid, secure Discord webhook endpoint.
        Returns (is_valid, sanitized_url_or_error_message).
        """
        if not url or not str(url).strip():
            return True, ""
        clean = str(url).strip()
        if not User.DISCORD_WEBHOOK_REGEX.match(clean):
            return False, "Invalid Discord webhook URL format. Expected: https://discord.com/api/webhooks/<id>/<token>"
        return True, clean

    def ensure_api_token(self) -> str:
        """Returns existing API token or generates a new 64-char hex token for MCP / Gemini mobile integration."""
        if not self.api_token or not str(self.api_token).strip():
            self.api_token = secrets.token_hex(32)
        return self.api_token

    def regenerate_api_token(self) -> str:
        """Generates a fresh 64-char hex API token for MCP / Gemini mobile integration."""
        self.api_token = secrets.token_hex(32)
        return self.api_token

    @property
    def card_count(self):
        """Returns total count of active cards monitored by this user."""
        try:
            return (
                db.session.query(func.count(WatchlistItem.id))
                .filter(WatchlistItem.user_id == self.id, WatchlistItem.is_active.is_(True))
                .scalar()
                or 0
            )
        except Exception:
            return sum(1 for item in self.watchlist_items if getattr(item, "is_active", True))

    @property
    def total_inventory_cards(self) -> int:
        """Returns total quantity count of cards in user's inventory."""
        try:
            return int(db.session.query(func.coalesce(func.sum(UserInventoryCard.quantity), 0)).filter(UserInventoryCard.user_id == self.id).scalar() or 0)
        except Exception:
            return 0

    @property
    def unique_inventory_cards(self) -> int:
        """Returns count of distinct card items in user's inventory."""
        try:
            return db.session.query(func.count(UserInventoryCard.id)).filter(UserInventoryCard.user_id == self.id).scalar() or 0
        except Exception:
            return 0

    @property
    def total_inventory_value(self) -> float:
        """Returns sum total market value ($ USD) of user's inventory."""
        try:
            # SQL calculation handling foil vs normal pricing
            val = db.session.query(
                func.sum(
                    UserInventoryCard.quantity * func.coalesce(
                        db.case(
                            (
                                db.and_(
                                    func.lower(UserInventoryCard.foil).in_(["foil", "etched"]),
                                    UserInventoryCard.price_usd_foil.isnot(None),
                                ),
                                UserInventoryCard.price_usd_foil,
                            ),
                            else_=UserInventoryCard.price_usd,
                        ),
                        0.0,
                    )
                )
            ).filter(UserInventoryCard.user_id == self.id).scalar()
            return round(float(val or 0.0), 2)
        except Exception:
            total = 0.0
            for c in self.inventory_cards:
                price = c.price_usd_foil if (c.foil and c.foil.lower() in ("foil", "etched") and c.price_usd_foil is not None) else c.price_usd
                if price:
                    total += price * c.quantity
            return round(total, 2)

    def get_usage_past_week(self, days: int = 7) -> int:
        """Returns count of tool activity events for this user in the past N days."""
        try:
            since = datetime.now(timezone.utc) - timedelta(days=days)
            return ActivityLog.query.filter(
                ActivityLog.user_id == self.id,
                ActivityLog.created_at >= since,
            ).count()
        except Exception:
            return 0

    def get_last_active(self):
        """Returns the most recent tool activity timestamp for this user."""
        try:
            latest = (
                ActivityLog.query.filter_by(user_id=self.id)
                .order_by(ActivityLog.created_at.desc())
                .first()
            )
            if latest and latest.created_at:
                return latest.created_at
        except Exception:
            pass
        return self.last_login

    def to_dict(self):
        """Serializes user record into a dict."""
        last_active = self.get_last_active()
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name or self.email.split("@")[0],
            "picture": self.picture,
            "is_admin": self.is_admin,
            "is_active": self.is_active,
            "discord_webhook_url": self.discord_webhook_url,
            "inventory_gdrive_url": self.inventory_gdrive_url,
            "inventory_gdrive_file_id": self.inventory_gdrive_file_id,
            "inventory_gdrive_file_name": self.inventory_gdrive_file_name,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "last_login": self.last_login.isoformat() if self.last_login else None,
            "last_active": last_active.isoformat() if last_active else None,
            "card_count": self.card_count,
            "total_inventory_cards": self.total_inventory_cards,
            "unique_inventory_cards": self.unique_inventory_cards,
            "total_inventory_value": self.total_inventory_value,
            "usage_past_week": self.get_usage_past_week(),
        }


class AllowedEmail(db.Model):
    """Whitelist of authorized Gmail addresses permitted to access Chimaera."""

    __tablename__ = "allowed_email"

    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, index=True, nullable=False)
    notes = db.Column(db.String(255), nullable=True)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    added_by = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    @classmethod
    def is_allowed(cls, email: str) -> bool:
        """Returns True if the email is on the authorized whitelist."""
        if not email:
            return False
        clean = email.strip().lower()
        return cls.query.filter(db.func.lower(cls.email) == clean).first() is not None

    @classmethod
    def get_by_email(cls, email: str) -> "AllowedEmail | None":
        """Retrieves AllowedEmail entry by email address."""
        if not email:
            return None
        clean = email.strip().lower()
        return cls.query.filter(db.func.lower(cls.email) == clean).first()

    def to_dict(self):
        """Serializes allowed email record into a dict."""
        return {
            "id": self.id,
            "email": self.email,
            "notes": self.notes or "",
            "is_admin": self.is_admin,
            "added_by": self.added_by or "System",
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class WatchlistItem(db.Model):
    """Magic: The Gathering card monitored on user's watchlist."""

    __tablename__ = "watchlist_item"
    __table_args__ = (
        db.Index("ix_watchlist_item_user_active", "user_id", "is_active"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    name = db.Column(db.String(255), index=True, nullable=False)
    scryfall_id = db.Column(db.String(64), nullable=True)
    set_code = db.Column(db.String(10), nullable=True)
    collector_number = db.Column(db.String(20), nullable=True)
    image_uri = db.Column(db.Text, nullable=True)
    finish = db.Column(db.String(20), default="nonfoil")  # nonfoil, foil, etched
    target_price = db.Column(db.Float, nullable=True)
    notify_mm_stock = db.Column(db.Boolean, default=True, nullable=False)
    notify_ck_stock = db.Column(db.Boolean, default=True, nullable=False)
    notify_scg_stock = db.Column(db.Boolean, default=True, nullable=False)
    notify_csi_stock = db.Column(db.Boolean, default=True, nullable=False)
    notify_gsg_stock = db.Column(db.Boolean, default=True, nullable=False)
    notify_tof_stock = db.Column(db.Boolean, default=True, nullable=False)
    notify_mp_stock = db.Column(db.Boolean, default=True, nullable=False)
    tag = db.Column(db.String(100), nullable=True, index=True)
    type_line = db.Column(db.String(255), nullable=True)
    color_identity = db.Column(db.String(50), nullable=True)
    colors = db.Column(db.String(50), nullable=True)
    mana_cost = db.Column(db.String(100), nullable=True)
    cmc = db.Column(db.Float, nullable=True)
    tcgplayer_product_id = db.Column(db.Integer, nullable=True, index=True)
    tcgplayer_market_price = db.Column(db.Float, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False, index=True)
    inactivated_at = db.Column(db.DateTime, nullable=True)
    inactivated_reason = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    def inactivate(self, reason: str = "removed"):
        """Marks this watchlist target inactive while preserving its history and vendor prices."""
        self.is_active = False
        self.inactivated_at = utc_now()
        self.inactivated_reason = reason

    def reactivate(self):
        """Restores an inactive watchlist target back to active monitoring."""
        self.is_active = True
        self.inactivated_at = None
        self.inactivated_reason = None

    # Relationships
    vendor_prices = db.relationship(
        "VendorPrice",
        backref=db.backref("watchlist_item", lazy=True),
        cascade="all, delete-orphan",
        lazy="selectin",
        passive_deletes=True,
    )

    @property
    def is_any_version(self):
        """Returns True if this card monitors any version / set."""
        return not self.set_code or self.set_code.strip().upper() in ("ANY", "")

    @is_any_version.setter
    def is_any_version(self, value):
        if value:
            self.set_code = None
            self.collector_number = None

    @property
    def in_stock_prices(self):
        """Returns list of vendor prices that are currently in stock."""
        return [vp for vp in self.vendor_prices if vp.in_stock and vp.price > 0]

    @property
    def lowest_in_stock_price(self):
        """Returns lowest live in-stock price across all vendors, or None."""
        in_stock = self.in_stock_prices
        if not in_stock:
            return None
        return min(vp.price for vp in in_stock)

    @property
    def best_vendor(self):
        """Returns the VendorPrice object with the lowest in-stock price."""
        in_stock = self.in_stock_prices
        if not in_stock:
            return None
        return min(in_stock, key=lambda vp: vp.price)

    @property
    def is_deal(self):
        """Returns True if any in-stock vendor price is <= target_price."""
        if self.target_price is None or self.target_price <= 0:
            return False
        lowest = self.lowest_in_stock_price
        return lowest is not None and lowest <= self.target_price

    @property
    def savings_amount(self):
        """Returns monetary difference below target price."""
        if not self.is_deal:
            return 0.0
        return max(0.0, round(self.target_price - self.lowest_in_stock_price, 2))

    @property
    def savings_percent(self):
        """Returns percentage savings below target price."""
        if not self.is_deal or not self.target_price or self.target_price <= 0:
            return 0.0
        diff = self.target_price - self.lowest_in_stock_price
        return max(0.0, round((diff / self.target_price) * 100, 1))

    @property
    def mm_vendor_price(self):
        """Returns Mighty Meeple VendorPrice record or None."""
        return self.get_vendor_price("Mighty Meeple")

    @property
    def mm_in_stock(self):
        """Returns True if Mighty Meeple currently has this card in stock."""
        mm = self.mm_vendor_price
        return bool(mm and mm.in_stock and mm.price > 0)

    @property
    def ck_vendor_price(self):
        """Returns Card Kingdom VendorPrice record or None."""
        return self.get_vendor_price("Card Kingdom")

    @property
    def ck_in_stock(self):
        """Returns True if Card Kingdom currently has this card in stock."""
        ck = self.ck_vendor_price
        return bool(ck and ck.in_stock and ck.price > 0)

    @property
    def scg_vendor_price(self):
        """Returns Star City Games VendorPrice record or None."""
        return self.get_vendor_price("Star City Games")

    @property
    def scg_in_stock(self):
        """Returns True if Star City Games currently has this card in stock."""
        scg = self.scg_vendor_price
        return bool(scg and scg.in_stock and scg.price > 0)

    @property
    def csi_vendor_price(self):
        """Returns CoolStuffInc VendorPrice record or None."""
        return self.get_vendor_price("CoolStuffInc")

    @property
    def csi_in_stock(self):
        """Returns True if CoolStuffInc currently has this card in stock."""
        csi = self.csi_vendor_price
        return bool(csi and csi.in_stock and csi.price > 0)

    @property
    def gsg_vendor_price(self):
        """Returns Get Some Game VendorPrice record or None."""
        return self.get_vendor_price("Get Some Game")

    @property
    def gsg_in_stock(self):
        """Returns True if Get Some Game currently has this card in stock."""
        gsg = self.gsg_vendor_price
        return bool(gsg and gsg.in_stock and gsg.price > 0)

    @property
    def tof_vendor_price(self):
        """Returns Twist of Fate Games VendorPrice record or None."""
        return self.get_vendor_price("Twist of Fate Games")

    @property
    def tof_in_stock(self):
        """Returns True if Twist of Fate Games currently has this card in stock."""
        tof = self.tof_vendor_price
        return bool(tof and tof.in_stock and tof.price > 0)

    @property
    def mp_vendor_price(self):
        """Returns ManaPool VendorPrice record or None."""
        return self.get_vendor_price("ManaPool")

    @property
    def mp_in_stock(self):
        """Returns True if ManaPool currently has this card in stock."""
        mp = self.mp_vendor_price
        return bool(mp and mp.in_stock and mp.price > 0)

    @property
    def is_sealed(self) -> bool:
        """Returns True if this watchlist item is a sealed MTG product tracked via TCGplayer."""
        if self.tcgplayer_product_id is not None:
            return True
        if (self.finish or "").strip().lower() == "sealed":
            return True
        if (self.type_line or "").strip().lower().startswith("sealed"):
            return True
        return False

    @property
    def market_price(self):
        """Returns TCGplayer market reference baseline price or None."""
        if self.tcgplayer_market_price is not None and self.tcgplayer_market_price > 0:
            return round(float(self.tcgplayer_market_price), 2)
        tcg = self.get_vendor_price("TCGplayer")
        if tcg and tcg.price > 0:
            return tcg.price
        return None

    @property
    def vendor_median_price(self) -> float | None:
        """Returns statistical median price across in-stock vendors (or all positive vendor prices as fallback)."""
        in_stock_vals = [vp.price for vp in self.vendor_prices if vp.in_stock and vp.price and vp.price > 0]
        if in_stock_vals:
            return round(float(statistics.median(in_stock_vals)), 2)
        all_positive = [vp.price for vp in self.vendor_prices if vp.price and vp.price > 0]
        if all_positive:
            return round(float(statistics.median(all_positive)), 2)
        return None

    @property
    def median_price(self) -> float | None:
        """Returns baseline market/median price (TCGplayer market baseline, falling back to vendor median or lowest price)."""
        if self.market_price is not None and self.market_price > 0:
            return round(float(self.market_price), 2)
        v_med = self.vendor_median_price
        if v_med is not None:
            return v_med
        return self.lowest_in_stock_price

    @property
    def tcgplayer_price(self) -> float | None:
        """Returns latest TCGplayer price or None."""
        vp = self.get_vendor_price("TCGplayer")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def mighty_meeple_price(self) -> float | None:
        """Returns latest Mighty Meeple price or None."""
        vp = self.get_vendor_price("Mighty Meeple")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def card_kingdom_price(self) -> float | None:
        """Returns latest Card Kingdom price or None."""
        vp = self.get_vendor_price("Card Kingdom")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def star_city_games_price(self) -> float | None:
        """Returns latest Star City Games price or None."""
        vp = self.get_vendor_price("Star City Games")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def coolstuffinc_price(self) -> float | None:
        """Returns latest CoolStuffInc price or None."""
        vp = self.get_vendor_price("CoolStuffInc")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def get_some_game_price(self) -> float | None:
        """Returns latest Get Some Game price or None."""
        vp = self.get_vendor_price("Get Some Game")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def twist_of_fate_games_price(self) -> float | None:
        """Returns latest Twist of Fate Games price or None."""
        vp = self.get_vendor_price("Twist of Fate Games")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def manapool_price(self) -> float | None:
        """Returns latest ManaPool price or None."""
        vp = self.get_vendor_price("ManaPool")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def ebay_price(self) -> float | None:
        """Returns latest eBay price or None."""
        vp = self.get_vendor_price("eBay")
        return round(float(vp.price), 2) if (vp and vp.price > 0) else None

    @property
    def best_vendor_name(self) -> str | None:
        """Returns the name of the vendor with the lowest in-stock price."""
        bv = self.best_vendor
        return bv.vendor_name if bv else None

    @property
    def suggested_good_price(self):
        """Returns target price representing a solid 10% discount from market."""
        mp = self.market_price
        return round(mp * 0.90, 2) if mp and mp > 0 else None

    @property
    def suggested_great_price(self):
        """Returns target price representing a high-value 20% discount from market."""
        mp = self.market_price
        return round(mp * 0.80, 2) if mp and mp > 0 else None

    @property
    def price_rating(self):
        """Evaluates price rating compared to market baseline: Great Deal, Good Deal, Fair Market, Above Market."""
        lowest = self.lowest_in_stock_price
        market = self.market_price
        if not lowest or not market or market <= 0:
            return "Unknown"
        ratio = lowest / market
        if ratio <= 0.80:
            return "Great Deal"
        elif ratio <= 0.92:
            return "Good Deal"
        elif ratio <= 1.05:
            return "Fair Market"
        else:
            return "Above Market"

    @property
    def supply_liquidity(self) -> dict:
        """Computes cross-store supply liquidity / scarcity across dedicated stores and trusted Shop offers."""
        if self.is_sealed:
            base_pool = (
                "Card Kingdom",
                "Star City Games",
                "CoolStuffInc",
                "Get Some Game",
                "ManaPool",
            )
            limited_max = 2
        else:
            base_pool = (
                "Card Kingdom",
                "Star City Games",
                "CoolStuffInc",
                "Mighty Meeple",
                "Get Some Game",
                "Twist of Fate Games",
                "ManaPool",
            )
            limited_max = 3

        vps = list(self.vendor_prices or [])
        if not vps:
            return {
                "status": "unknown",
                "label": None,
                "in_stock_count": 0,
                "nm_in_stock_count": 0,
                "tracked_store_count": len(base_pool),
                "in_stock_stores": [],
                "tooltip": "Not yet polled across tracked stores.",
            }

        base_lower = {name.lower(): name for name in base_pool}
        in_stock_stores: list[str] = []
        nm_in_stock_count = 0
        trusted_shop_in_stock_count = 0
        seen_stores: set[str] = set()

        for vp in vps:
            vname = (vp.vendor_name or "").strip()
            vlow = vname.lower()
            if not (vp.in_stock and vp.price and vp.price > 0):
                continue

            display_name = None
            is_trusted_shop = False
            if vlow in base_lower:
                display_name = base_lower[vlow]
            elif vname.startswith("Shop · "):
                display_name = vname[7:].strip() or vname
                is_trusted_shop = True
            else:
                continue

            dedupe_key = display_name.lower()
            if dedupe_key in seen_stores:
                continue
            seen_stores.add(dedupe_key)
            in_stock_stores.append(display_name)
            if is_trusted_shop:
                trusted_shop_in_stock_count += 1
            cond = (vp.condition or "").strip().upper()
            if cond in ("", "NM", "UNOPENED"):
                nm_in_stock_count += 1

        in_stock_count = len(in_stock_stores)
        tracked_store_count = len(base_pool) + trusted_shop_in_stock_count
        stores_label = ", ".join(in_stock_stores)
        unit_label = "unopened" if self.is_sealed else "NM"

        if in_stock_count == 0:
            status = "out_of_stock"
            label = "No Store Stock"
            tooltip = f"0 of {tracked_store_count} tracked stores currently have stock."
        elif in_stock_count == 1:
            status = "scarce"
            label = "Scarce"
            tooltip = (
                f"1 of {tracked_store_count} tracked stores in stock "
                f"({nm_in_stock_count} {unit_label}): {stores_label}. "
                f"Low supply — higher buyout/spike risk."
            )
        elif in_stock_count <= limited_max:
            status = "limited"
            label = "Limited"
            tooltip = (
                f"{in_stock_count} of {tracked_store_count} tracked stores in stock "
                f"({nm_in_stock_count} {unit_label}): {stores_label}."
            )
        else:
            status = "easy"
            label = "Easy to find"
            tooltip = (
                f"{in_stock_count} of {tracked_store_count} tracked stores in stock "
                f"({nm_in_stock_count} {unit_label}): {stores_label}."
            )

        return {
            "status": status,
            "label": label,
            "in_stock_count": in_stock_count,
            "nm_in_stock_count": nm_in_stock_count,
            "tracked_store_count": tracked_store_count,
            "in_stock_stores": in_stock_stores,
            "tooltip": tooltip,
        }

    def get_vendor_price(self, vendor_name):
        """Helper to get a specific vendor's latest price record."""
        for vp in self.vendor_prices:
            if vp.vendor_name.lower() == vendor_name.lower():
                return vp
        return None

    @property
    def in_binder(self) -> bool:
        """Returns True if user owns this card in their inventory / binder."""
        if getattr(self, "_in_binder", None) is not None:
            return self._in_binder
        if self.user_id and self.name:
            self._compute_binder_status()
            return bool(getattr(self, "_in_binder", False))
        return False

    @in_binder.setter
    def in_binder(self, val: bool):
        self._in_binder = bool(val)

    @property
    def binder_count(self) -> int:
        """Returns number of copies the user owns in their inventory / binder."""
        if getattr(self, "_binder_count", None) is not None:
            return self._binder_count
        if self.user_id and self.name:
            self._compute_binder_status()
            return getattr(self, "_binder_count", 0) or 0
        return 0

    @binder_count.setter
    def binder_count(self, val: int):
        self._binder_count = int(val)

    @property
    def binder_names(self) -> list:
        """Returns list of binder names where this card is located."""
        if getattr(self, "_binder_names", None) is not None:
            return self._binder_names
        if self.user_id and self.name:
            self._compute_binder_status()
            return getattr(self, "_binder_names", []) or []
        return []

    @binder_names.setter
    def binder_names(self, val: list):
        self._binder_names = list(val) if val else []

    def _compute_binder_status(self):
        """Fallback on-demand computation of binder status for this single card."""
        try:
            from card_utils import get_card_match_keys
            match_keys = get_card_match_keys(self.name)
            # Efficient partial column fetch: only name, quantity, binder_name
            inv_rows = db.session.query(
                UserInventoryCard.name,
                UserInventoryCard.quantity,
                UserInventoryCard.binder_name
            ).filter(UserInventoryCard.user_id == self.user_id).all()
            total_qty = 0
            binders = []
            for c_name, c_qty, c_binder in inv_rows:
                c_keys = get_card_match_keys(c_name)
                if match_keys & c_keys:
                    qty = max(1, int(c_qty or 1))
                    total_qty += qty
                    if c_binder and c_binder.strip() and c_binder.strip() not in binders:
                        binders.append(c_binder.strip())
            self._in_binder = total_qty > 0
            self._binder_count = total_qty
            self._binder_names = sorted(binders)
        except Exception:
            self._in_binder = False
            self._binder_count = 0
            self._binder_names = []

    @property
    def primary_card_type(self) -> str:
        """Categorizes card into canonical store/binder section based on type_line."""
        tl = (self.type_line or "").lower()
        if "creature" in tl:
            return "Creature"
        if "instant" in tl:
            return "Instant"
        if "sorcery" in tl:
            return "Sorcery"
        if "artifact" in tl:
            return "Artifact"
        if "enchantment" in tl:
            return "Enchantment"
        if "planeswalker" in tl:
            return "Planeswalker"
        if "land" in tl:
            return "Land"
        if "battle" in tl:
            return "Battle"
        return "Other"

    @property
    def short_type_line(self) -> str:
        """Returns clean, concise type line for cards."""
        if not self.type_line:
            return self.primary_card_type
        tl = self.type_line
        if " — " in tl:
            return tl.split(" — ")[0].strip()
        if " // " in tl:
            return tl.split(" // ")[0].strip()
        return tl

    @property
    def color_bucket(self) -> str:
        """Resolves physical binder color section: W, U, B, R, G, Multicolor, Colorless, Land."""
        tl = (self.type_line or "").lower()
        if "land" in tl:
            return "Land"

        color_str = self.colors if (self.colors is not None and str(self.colors).strip()) else (self.color_identity or "")
        if isinstance(color_str, (list, tuple)):
            c_set = {str(c).strip().upper() for c in color_str if str(c).strip()}
        else:
            cleaned = str(color_str).replace("[", "").replace("]", "").replace("'", "").replace('"', "").replace(" ", "")
            c_set = {c.upper() for c in cleaned.split(",") if c}

        if len(c_set) == 0:
            return "Colorless"
        elif len(c_set) > 1:
            return "Multicolor"
        else:
            single = list(c_set)[0]
            if single in ("W", "U", "B", "R", "G"):
                return single
            return "Colorless"

    def to_dict(self, include_vendor_details: bool = True):
        """Serializes watchlist item and its vendor prices into a dict."""
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "name": self.name,
            "scryfall_id": self.scryfall_id,
            "set_code": self.set_code,
            "collector_number": self.collector_number,
            "image_uri": self.image_uri,
            "finish": self.finish,
            "type_line": self.type_line,
            "color_identity": self.color_identity,
            "colors": self.colors,
            "mana_cost": self.mana_cost,
            "cmc": self.cmc,
            "primary_card_type": self.primary_card_type,
            "short_type_line": self.short_type_line,
            "color_bucket": self.color_bucket,
            "target_price": self.target_price,
            "notify_mm_stock": bool(self.notify_mm_stock if self.notify_mm_stock is not None else True),
            "notify_ck_stock": bool(self.notify_ck_stock if self.notify_ck_stock is not None else True),
            "notify_scg_stock": bool(self.notify_scg_stock if self.notify_scg_stock is not None else True),
            "notify_csi_stock": bool(self.notify_csi_stock if self.notify_csi_stock is not None else True),
            "notify_gsg_stock": bool(self.notify_gsg_stock if self.notify_gsg_stock is not None else True),
            "notify_tof_stock": bool(self.notify_tof_stock if self.notify_tof_stock is not None else True),
            "notify_mp_stock": bool(self.notify_mp_stock if self.notify_mp_stock is not None else True),
            "tag": self.tag,
            "is_active": bool(self.is_active if self.is_active is not None else True),
            "inactivated_at": self.inactivated_at.isoformat() if self.inactivated_at else None,
            "inactivated_reason": self.inactivated_reason,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "is_any_version": self.is_any_version,
            "is_sealed": self.is_sealed,
            "tcgplayer_product_id": self.tcgplayer_product_id,
            "tcgplayer_market_price": self.tcgplayer_market_price,
            "is_deal": self.is_deal,
            "in_binder": self.in_binder,
            "binder_count": self.binder_count,
            "binder_names": self.binder_names,
            "lowest_price": self.lowest_in_stock_price,
            "median_price": self.median_price,
            "vendor_median_price": self.vendor_median_price,
            "market_price": self.market_price,
            "tcgplayer_price": self.tcgplayer_price,
            "mighty_meeple_price": self.mighty_meeple_price,
            "card_kingdom_price": self.card_kingdom_price,
            "star_city_games_price": self.star_city_games_price,
            "coolstuffinc_price": self.coolstuffinc_price,
            "get_some_game_price": self.get_some_game_price,
            "twist_of_fate_games_price": self.twist_of_fate_games_price,
            "manapool_price": self.manapool_price,
            "ebay_price": self.ebay_price,
            "best_vendor": self.best_vendor_name,
            "savings_amount": self.savings_amount,
            "savings_percent": self.savings_percent,
            "suggested_good_price": self.suggested_good_price,
            "suggested_great_price": self.suggested_great_price,
            "price_rating": self.price_rating,
            "mm_in_stock": self.mm_in_stock,
            "ck_in_stock": self.ck_in_stock,
            "scg_in_stock": self.scg_in_stock,
            "csi_in_stock": self.csi_in_stock,
            "gsg_in_stock": self.gsg_in_stock,
            "tof_in_stock": self.tof_in_stock,
            "mp_in_stock": self.mp_in_stock,
            "supply_liquidity": self.supply_liquidity,
        }
        if include_vendor_details:
            data["vendor_prices"] = [vp.to_dict() for vp in self.vendor_prices]
        return data


class VendorPrice(db.Model):
    """Price and stock status snapshot for a card at a specific vendor."""

    __tablename__ = "vendor_price"
    __table_args__ = (
        db.Index("idx_vendor_price_watchlist_vendor", "watchlist_id", "vendor_name"),
    )

    id = db.Column(db.Integer, primary_key=True)
    watchlist_id = db.Column(
        db.Integer,
        db.ForeignKey("watchlist_item.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    vendor_name = db.Column(db.String(50), nullable=False)  # 'TCGplayer', 'eBay', 'Mighty Meeple'
    price = db.Column(db.Float, nullable=False)
    condition = db.Column(db.String(20), default="NM")
    in_stock = db.Column(db.Boolean, default=True)
    product_url = db.Column(db.Text, nullable=True)
    search_url = db.Column(db.Text, nullable=True)
    last_checked = db.Column(db.DateTime, default=utc_now)

    _TCG_SELLER_KEY_URL_RE = re.compile(
        r"(?:[?&]seller=|/sellerfeedback/)([0-9a-fA-F]{6,16})(?:[&#/?]|$)",
        re.IGNORECASE,
    )

    @property
    def tcg_seller_key(self) -> str | None:
        """Extracts a TCGplayer sellerKey from product_url when this offer points to a specific TCG seller."""
        if (self.vendor_name or "").strip().lower() != "tcgplayer":
            return None
        url = (self.product_url or "").strip()
        if not url:
            return None
        m = self._TCG_SELLER_KEY_URL_RE.search(url)
        return m.group(1) if m else None

    def to_dict(self):
        """Serializes vendor price record into a dict."""
        return {
            "id": self.id,
            "watchlist_id": self.watchlist_id,
            "vendor_name": self.vendor_name,
            "price": self.price,
            "condition": self.condition,
            "in_stock": self.in_stock,
            "product_url": self.product_url,
            "search_url": self.search_url or self.product_url,
            "seller_key": self.tcg_seller_key,
            "last_checked": self.last_checked.isoformat() if self.last_checked else None,
        }


class SystemSetting(db.Model):
    """Global key-value configuration and telemetry store for Chimaera."""

    __tablename__ = "system_setting"

    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.Text, nullable=True)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    _cache: dict[str, tuple[float, str | None]] = {}
    _cache_lock = threading.Lock()
    _CACHE_TTL = 300.0

    @classmethod
    def _use_cache(cls) -> bool:
        try:
            if has_app_context() and current_app.config.get("TESTING"):
                return False
        except Exception:
            pass
        return True

    @classmethod
    def invalidate_cache(cls, key: str | None = None) -> None:
        with cls._cache_lock:
            if key is None:
                cls._cache.clear()
            else:
                cls._cache.pop(key, None)

    @classmethod
    def get_many(cls, keys: list[str]) -> dict[str, str]:
        """Retrieves a dict of setting key-value pairs for the requested keys in a single query."""
        if not keys:
            return {}
        use_cache = cls._use_cache()
        result: dict[str, str] = {}
        missing_keys: list[str] = []
        now = time.monotonic()

        if use_cache:
            with cls._cache_lock:
                for k in keys:
                    entry = cls._cache.get(k)
                    if entry and (now - entry[0]) < cls._CACHE_TTL:
                        if entry[1] is not None:
                            result[k] = entry[1]
                    else:
                        missing_keys.append(k)
        else:
            missing_keys = list(keys)

        if missing_keys:
            try:
                rows = cls.query.filter(cls.key.in_(missing_keys)).all()
                fetched = {r.key: (r.value or "") for r in rows}
                result.update(fetched)
                if use_cache:
                    store_ts = time.monotonic()
                    with cls._cache_lock:
                        for k in missing_keys:
                            cls._cache[k] = (store_ts, fetched.get(k))
            except Exception:
                pass
        return result

    @classmethod
    def get_val(cls, key: str, default: str | None = None) -> str | None:
        """Retrieves a setting value string or default if not found."""
        use_cache = cls._use_cache()
        if use_cache:
            now = time.monotonic()
            with cls._cache_lock:
                entry = cls._cache.get(key)
                if entry and (now - entry[0]) < cls._CACHE_TTL:
                    return entry[1] if entry[1] is not None else default
        try:
            row = cls.query.filter_by(key=key).first()
            val = row.value if row and row.value is not None else None
            if use_cache:
                with cls._cache_lock:
                    cls._cache[key] = (time.monotonic(), val)
            return val if val is not None else default
        except Exception:
            return default

    @classmethod
    def get_float(cls, key: str, default: float = 6.0) -> float:
        """Retrieves a setting value parsed as a float."""
        val = cls.get_val(key)
        if val is not None:
            try:
                return float(val)
            except (ValueError, TypeError):
                pass
        return default

    @classmethod
    def get_bool(cls, key: str, default: bool = True) -> bool:
        """Retrieves a setting value parsed as a boolean."""
        val = cls.get_val(key)
        if val is not None:
            return val.strip().lower() in ("true", "1", "yes", "on")
        return default

    @classmethod
    def set_val(cls, key: str, value: any) -> "SystemSetting":
        """Upserts a setting key-value pair and commits to the database."""
        row = cls.query.filter_by(key=key).first()
        str_val = str(value) if value is not None else ""
        if not row:
            row = cls(key=key, value=str_val)
            db.session.add(row)
        else:
            row.value = str_val
            row.updated_at = utc_now()
        db.session.commit()
        with cls._cache_lock:
            cls._cache[key] = (time.monotonic(), str_val)
        return row

    @classmethod
    def set_many(cls, updates: dict[str, any]) -> None:
        """Upserts multiple setting key-value pairs in a single database transaction."""
        if not updates:
            return
        keys = list(updates.keys())
        existing_rows = {r.key: r for r in cls.query.filter(cls.key.in_(keys)).all()}
        now_dt = utc_now()
        str_updates: dict[str, str] = {}
        for k, v in updates.items():
            str_val = str(v) if v is not None else ""
            str_updates[k] = str_val
            row = existing_rows.get(k)
            if not row:
                db.session.add(cls(key=k, value=str_val))
            else:
                row.value = str_val
                row.updated_at = now_dt
        db.session.commit()
        now_ts = time.monotonic()
        with cls._cache_lock:
            for k, sv in str_updates.items():
                cls._cache[k] = (now_ts, sv)

    @classmethod
    def record_successful_run(
        cls,
        process_name: str,
        dt: datetime | None = None,
        max_keep: int = 10,
        extra_updates: dict[str, any] | None = None,
    ) -> list[str]:
        """
        Records a successful run timestamp for the given process ('microcenter' or 'registry').
        Maintains a JSON list of ISO timestamp strings ordered from newest to oldest.
        Also updates the legacy single-timestamp setting ('microcenter_last_scan_time' or 'last_poll_time')
        plus any optional extra_updates in a single batch transaction.
        Returns the updated list of recent ISO timestamp strings.
        """
        if dt is None:
            dt = utc_now()
        iso_str = dt.isoformat()

        if process_name == "microcenter":
            list_key = "microcenter_recent_scan_times"
            legacy_key = "microcenter_last_scan_time"
        else:
            list_key = "registry_recent_poll_times"
            legacy_key = "last_poll_time"

        # Load existing list
        raw = cls.get_val(list_key)
        existing = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    existing = [str(x) for x in parsed if x]
            except Exception:
                existing = []

        # If list was empty, check if legacy key has an existing timestamp to preserve
        if not existing:
            legacy_val = cls.get_val(legacy_key)
            if legacy_val and legacy_val != iso_str:
                existing.append(legacy_val)

        # Prepend new timestamp, avoiding duplicates at index 0
        if not existing or existing[0] != iso_str:
            existing.insert(0, iso_str)

        # Limit to max_keep
        trimmed = existing[:max_keep]

        # Save both keys (plus any extra telemetry updates) in a single batch transaction
        updates = {
            list_key: json.dumps(trimmed),
            legacy_key: iso_str,
        }
        if extra_updates:
            updates.update(extra_updates)
        cls.set_many(updates)
        return trimmed

    @classmethod
    def get_recent_successful_runs(cls, process_name: str, limit: int = 3) -> list[str]:
        """
        Retrieves the last `limit` successful run ISO timestamp strings for the process (newest first).
        Falls back to legacy single timestamp and/or ActivityLog if the recent list is empty.
        """
        if process_name == "microcenter":
            list_key = "microcenter_recent_scan_times"
            legacy_key = "microcenter_last_scan_time"
        else:
            list_key = "registry_recent_poll_times"
            legacy_key = "last_poll_time"

        raw = cls.get_val(list_key)
        results: list[str] = []
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    results = [str(x) for x in parsed if x]
            except Exception:
                results = []

        # If we have enough results, return them
        if len(results) >= limit:
            return results[:limit]

        # Fallback 1: Include legacy key if not already present
        legacy_val = cls.get_val(legacy_key)
        if legacy_val and legacy_val not in results:
            results.append(legacy_val)

        # Fallback 2: Check ActivityLog for past successful runs if still needed
        if len(results) < limit:
            try:
                if process_name == "microcenter":
                    logs = ActivityLog.query.filter(
                        ActivityLog.action.in_(["MICROCENTER_SYNC", "MICROCENTER_SWEEP"])
                    ).order_by(ActivityLog.created_at.desc()).limit(limit * 2).all()
                    for l in logs:
                        if l.created_at:
                            iso = l.created_at.isoformat()
                            if iso not in results:
                                results.append(iso)
                                if len(results) >= limit:
                                    break
                else:
                    logs = ActivityLog.query.filter(
                        ActivityLog.action.in_(["SURVEILLANCE_SWEEP", "PRICE_REFRESH"])
                    ).order_by(ActivityLog.created_at.desc()).limit(limit * 2).all()
                    for l in logs:
                        if l.created_at:
                            iso = l.created_at.isoformat()
                            if iso not in results:
                                results.append(iso)
                                if len(results) >= limit:
                                    break
            except Exception:
                pass

        return results[:limit]

    def to_dict(self):
        """Serializes setting record into a dict."""
        return {
            "key": self.key,
            "value": self.value,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ActivityLog(db.Model):
    """Activity tracking, tool usage analytics, and authentication security audit log."""

    __tablename__ = "activity_log"
    __table_args__ = (
        db.Index("idx_activity_user_created", "user_id", "created_at"),
        db.Index("idx_activity_action_created", "action", "created_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_email = db.Column(db.String(255), nullable=True, index=True)
    ip_address = db.Column(db.String(64), nullable=True, index=True)
    action = db.Column(db.String(100), nullable=False, index=True)  # LOGIN_SUCCESS, LOGIN_FAILED, CARD_ADD, etc.
    endpoint = db.Column(db.String(255), nullable=True)
    details = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)

    # Relationships
    user = db.relationship(
        "User",
        backref=db.backref("activity_logs", lazy=True, cascade="all, delete-orphan", passive_deletes=True),
    )

    def to_dict(self):
        """Serializes activity log record into a dict."""
        return {
            "id": self.id,
            "user_id": self.user_id,
            "user_email": self.user_email,
            "ip_address": self.ip_address,
            "action": self.action,
            "endpoint": self.endpoint,
            "details": self.details,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class MicrocenterItem(db.Model):
    """Magic: The Gathering product monitored at MicroCenter (Charlotte Store #175)."""

    __tablename__ = "microcenter_item"

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(50), unique=True, index=True, nullable=False)
    product_id = db.Column(db.String(50), index=True, nullable=True)
    name = db.Column(db.String(255), index=True, nullable=False)
    product_url = db.Column(db.Text, nullable=True)
    image_url = db.Column(db.Text, nullable=True)
    current_price = db.Column(db.Float, default=0.0, nullable=False)
    previous_price = db.Column(db.Float, nullable=True)
    original_price = db.Column(db.Float, nullable=True)  # List / strike price if discounted
    in_stock = db.Column(db.Boolean, default=True, nullable=False)
    stock_count = db.Column(db.Integer, nullable=True)  # e.g. 25, 4, 0
    stock_text = db.Column(db.String(100), nullable=True)  # e.g. "25+ IN STOCK at Charlotte Store"
    store_id = db.Column(db.String(20), default="175", nullable=False, index=True)  # 175 = Charlotte
    store_name = db.Column(db.String(100), default="Charlotte", nullable=False)
    category = db.Column(db.String(100), default="Tabletop Games / Trading Card Game", nullable=True)
    target_price = db.Column(db.Float, nullable=True)
    notify_on_price_change = db.Column(db.Boolean, default=True, nullable=False)
    notify_on_restock = db.Column(db.Boolean, default=True, nullable=False)
    notify_on_low_stock = db.Column(db.Boolean, default=True, nullable=False)
    first_seen_at = db.Column(db.DateTime, default=utc_now)
    last_scanned_at = db.Column(db.DateTime, default=utc_now)
    last_price_change_at = db.Column(db.DateTime, nullable=True)
    last_stock_change_at = db.Column(db.DateTime, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)

    # Relationships
    history_entries = db.relationship(
        "MicrocenterHistory",
        backref=db.backref("item", lazy=True),
        cascade="all, delete-orphan",
        lazy=True,
        passive_deletes=True,
        order_by="MicrocenterHistory.recorded_at.desc()",
    )

    @staticmethod
    def clean_name_text(raw_name: str | None) -> str:
        """Strips redundant company/brand prefixes like 'Wizards of the Coast Magic: The Gathering -'."""
        if not raw_name:
            return ""
        name = str(raw_name).strip()
        # Strip common verbose brand prefixes from MicroCenter titles
        prefixes = [
            r"^Wizards\s+of\s+the\s+Coast\s+Magic:\s+The\s+Gathering\s*[-–—:]\s*",
            r"^Wizards\s+of\s+the\s+Coast\s+Magic\s+The\s+Gathering\s*[-–—:]\s*",
            r"^Wizards\s+of\s+the\s+Coast\s*",
            r"^Magic:\s+The\s+Gathering\s*[-–—:]\s*",
            r"^Magic\s+The\s+Gathering\s*[-–—:]\s*",
            r"^MTG\s*[-–—:]\s*",
        ]
        for pattern in prefixes:
            name = re.sub(pattern, "", name, flags=re.IGNORECASE).strip()
        return name

    @property
    def display_name(self) -> str:
        """Returns clean human-readable product title without verbose brand prefixes."""
        return self.clean_name_text(self.name) or self.name

    @property
    def price_change_amount(self) -> float:
        """Returns monetary difference from previous price (negative indicates a price drop)."""
        if self.previous_price is not None and self.previous_price > 0:
            return round(self.current_price - self.previous_price, 2)
        return 0.0

    @property
    def price_change_percent(self) -> float:
        """Returns percentage difference from previous price (negative indicates a price drop)."""
        if self.previous_price is not None and self.previous_price > 0:
            diff = self.current_price - self.previous_price
            return round((diff / self.previous_price) * 100.0, 1)
        return 0.0

    @property
    def has_price_dropped(self) -> bool:
        """Returns True if current price is lower than previous price or original price."""
        if self.previous_price is not None and self.current_price < self.previous_price:
            return True
        if self.original_price is not None and self.current_price < self.original_price:
            return True
        return False

    @property
    def savings_from_original(self) -> float:
        """Returns dollar savings compared to original list price if discounted."""
        if self.original_price is not None and self.original_price > self.current_price:
            return round(self.original_price - self.current_price, 2)
        return 0.0

    @property
    def savings_from_original_percent(self) -> float:
        """Returns percentage savings compared to original list price."""
        if self.original_price is not None and self.original_price > 0 and self.original_price > self.current_price:
            diff = self.original_price - self.current_price
            return round((diff / self.original_price) * 100.0, 1)
        return 0.0

    @property
    def is_deal(self) -> bool:
        """Returns True if item meets user target price or has a recorded price drop."""
        if self.target_price is not None and self.target_price > 0:
            return bool(self.in_stock and self.current_price <= self.target_price)
        return self.has_price_dropped

    def get_day_over_day_change(self) -> dict:
        """
        Calculates day-over-day price and stock level differences
        by looking for historical snapshot entries from ~24 hours ago.
        """
        try:
            now = datetime.now(timezone.utc)
            one_day_ago = now - timedelta(hours=24)
            # Find history entry closest to 24h ago
            past_entry = (
                MicrocenterHistory.query.filter(
                    MicrocenterHistory.item_id == self.id,
                    MicrocenterHistory.recorded_at <= one_day_ago,
                )
                .order_by(MicrocenterHistory.recorded_at.desc())
                .first()
            )
            # If no entry >=24h ago, pick the oldest available entry
            if not past_entry:
                past_entry = (
                    MicrocenterHistory.query.filter(MicrocenterHistory.item_id == self.id)
                    .order_by(MicrocenterHistory.recorded_at.asc())
                    .first()
                )

            if past_entry and past_entry.recorded_at:
                past_rec = past_entry.recorded_at
                if past_rec.tzinfo is None:
                    past_rec = past_rec.replace(tzinfo=timezone.utc)
                if (now - past_rec).total_seconds() > 3600:
                    price_delta = round(self.current_price - past_entry.price, 2)
                    stock_delta = 0
                    if self.stock_count is not None and past_entry.stock_count is not None:
                        stock_delta = self.stock_count - past_entry.stock_count
                    return {
                        "has_baseline": True,
                        "baseline_date": past_entry.recorded_at.isoformat(),
                        "baseline_price": past_entry.price,
                        "price_delta": price_delta,
                        "price_delta_percent": round((price_delta / past_entry.price) * 100.0, 1) if past_entry.price > 0 else 0.0,
                        "baseline_stock": past_entry.stock_count,
                        "stock_delta": stock_delta,
                    }
        except Exception:
            pass

        return {
            "has_baseline": False,
            "baseline_date": None,
            "baseline_price": self.current_price,
            "price_delta": 0.0,
            "price_delta_percent": 0.0,
            "baseline_stock": self.stock_count,
            "stock_delta": 0,
        }

    def to_dict(self, include_history: bool = False, history_limit: int = 30, day_over_day: dict | None = None) -> dict:
        """Serializes MicroCenter product item into a dict."""
        if day_over_day is not None:
            dod = day_over_day
        elif getattr(self, "_prefetched_dod", None) is not None:
            dod = self._prefetched_dod
        else:
            dod = self.get_day_over_day_change()
        data = {
            "id": self.id,
            "sku": self.sku,
            "product_id": self.product_id,
            "name": self.name,
            "display_name": self.display_name,
            "product_url": self.product_url,
            "image_url": self.image_url,
            "current_price": self.current_price,
            "previous_price": self.previous_price,
            "original_price": self.original_price,
            "in_stock": self.in_stock,
            "stock_count": self.stock_count,
            "stock_text": self.stock_text,
            "store_id": self.store_id,
            "store_name": self.store_name,
            "category": self.category,
            "target_price": self.target_price,
            "notify_on_price_change": self.notify_on_price_change,
            "notify_on_restock": self.notify_on_restock,
            "notify_on_low_stock": self.notify_on_low_stock,
            "first_seen_at": self.first_seen_at.isoformat() if self.first_seen_at else None,
            "last_scanned_at": self.last_scanned_at.isoformat() if self.last_scanned_at else None,
            "last_price_change_at": self.last_price_change_at.isoformat() if self.last_price_change_at else None,
            "last_stock_change_at": self.last_stock_change_at.isoformat() if self.last_stock_change_at else None,
            "is_active": self.is_active,
            "price_change_amount": self.price_change_amount,
            "price_change_percent": self.price_change_percent,
            "has_price_dropped": self.has_price_dropped,
            "savings_from_original": self.savings_from_original,
            "savings_from_original_percent": self.savings_from_original_percent,
            "is_deal": self.is_deal,
            "day_over_day": dod,
        }
        if include_history:
            entries = self.history_entries[:history_limit]
            data["history"] = [h.to_dict() for h in entries]
        return data


class MicrocenterHistory(db.Model):
    """Historical timestamped snapshot of price and inventory for a MicroCenter product."""

    __tablename__ = "microcenter_history"
    __table_args__ = (
        db.Index("idx_mc_history_item_recorded", "item_id", "recorded_at"),
    )

    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(
        db.Integer,
        db.ForeignKey("microcenter_item.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    price = db.Column(db.Float, nullable=False)
    original_price = db.Column(db.Float, nullable=True)
    in_stock = db.Column(db.Boolean, default=True, nullable=False)
    stock_count = db.Column(db.Integer, nullable=True)
    stock_text = db.Column(db.String(100), nullable=True)
    price_change = db.Column(db.Float, default=0.0, nullable=False)
    stock_change = db.Column(db.Integer, default=0, nullable=False)
    recorded_at = db.Column(db.DateTime, default=utc_now, index=True)

    def to_dict(self):
        """Serializes historical snapshot into a dict."""
        return {
            "id": self.id,
            "item_id": self.item_id,
            "price": self.price,
            "original_price": self.original_price,
            "in_stock": self.in_stock,
            "stock_count": self.stock_count,
            "stock_text": self.stock_text,
            "price_change": self.price_change,
            "stock_change": self.stock_change,
            "recorded_at": self.recorded_at.isoformat() if self.recorded_at else None,
        }


class DeckAnalysis(db.Model):
    """Saved Commander deck analysis generated by Gemini AI with Scryfall metadata and instant stats."""

    __tablename__ = "deck_analysis"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    deck_name = db.Column(db.String(255), nullable=False, default="Commander Deck")
    commander_name = db.Column(db.String(255), nullable=True)
    commander_art = db.Column(db.Text, nullable=True)
    source_url = db.Column(db.Text, nullable=True)
    source_type = db.Column(db.String(50), default="text")
    raw_decklist = deferred(db.Column(db.Text, nullable=True))
    cards_data = db.Column(db.Text, nullable=True)  # JSON string of parsed cards + scryfall metadata
    stats_json = db.Column(db.Text, nullable=True)  # JSON string of pre-computed stats (curve, types, value)
    analysis_json = deferred(db.Column(db.Text, nullable=True), group="ai_blobs")  # JSON string of Gemini analysis (nullable if pre-AI)
    upgrades_json = deferred(db.Column(db.Text, nullable=True), group="ai_blobs")  # JSON string of dual-tier upgrade recommendations & cuts
    tactics_json = deferred(db.Column(db.Text, nullable=True), group="ai_blobs")  # JSON string of per-section Gemini Commander Tactics & fingerprints
    tactics_fingerprints = db.Column(db.Text, nullable=True)  # JSON mapping {"section_name": "decklist_fingerprint"}
    model_used = db.Column(db.String(100), default="gemini-4-hydrogen")

    # Lightweight length properties loaded with the row to avoid fetching blobs for flags
    _analysis_len = column_property(func.coalesce(func.length(analysis_json.expression), 0))
    _upgrades_len = column_property(func.coalesce(func.length(upgrades_json.expression), 0))
    _tactics_len = column_property(func.coalesce(func.length(tactics_json.expression), 0))
    power_level = db.Column(db.Float, nullable=True)
    power_bracket = db.Column(db.String(50), nullable=True)
    archetype = db.Column(db.String(100), nullable=True)
    total_cards = db.Column(db.Integer, default=100)
    total_value = db.Column(db.Float, nullable=True)
    avg_cmc = db.Column(db.Float, nullable=True)
    color_identity = db.Column(db.String(50), nullable=True)  # Comma-separated e.g. "W,U,B,R,G"
    is_pauper = db.Column(db.Boolean, default=False, nullable=False)
    deck_format = db.Column(db.String(50), default="commander", nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    def _blob_loaded(self, attr: str) -> bool:
        """Returns True if the deferred attribute is already populated in-memory."""
        return attr in self.__dict__

    @validates("tactics_json")
    def _sync_tactics_fingerprints(self, key, value):
        """Automatically populates tactics_fingerprints whenever tactics_json is set."""
        try:
            if not value:
                self.tactics_fingerprints = None
            else:
                data = json.loads(value) if isinstance(value, str) else value
                sections = data.get("sections", {}) if isinstance(data, dict) else {}
                if sections:
                    fps = {sec: (s_val or {}).get("deck_fingerprint") for sec, s_val in sections.items()}
                    self.tactics_fingerprints = json.dumps(fps)
                else:
                    self.tactics_fingerprints = None
        except Exception:
            self.tactics_fingerprints = None
        return value

    @property
    def is_pauper_commander(self) -> bool:
        """Returns True if this deck is designated as Pauper Commander."""
        return bool(self.is_pauper or (self.deck_format and "pauper" in str(self.deck_format).lower()))

    @property
    def has_ai_analysis(self) -> bool:
        """Returns True if Gemini analysis has been generated for this deck."""
        if self._blob_loaded("analysis_json"):
            return bool(self.analysis_json and self.analysis_json.strip() and self.analysis_json.strip() != "{}")
        return (getattr(self, "_analysis_len", 0) or 0) > 2

    @property
    def has_upgrades(self) -> bool:
        """Returns True if tactical upgrades evaluation has been stored for this deck."""
        if self._blob_loaded("upgrades_json"):
            return bool(self.upgrades_json and self.upgrades_json.strip() and self.upgrades_json.strip() != "{}")
        return (getattr(self, "_upgrades_len", 0) or 0) > 2

    @property
    def has_tactics(self) -> bool:
        """Returns True if tactical guidance sections are stored for this deck."""
        if self._blob_loaded("tactics_json"):
            if not self.tactics_json or not self.tactics_json.strip():
                return False
            try:
                data = json.loads(self.tactics_json)
                return bool(data.get("sections"))
            except Exception:
                return False
        if self.tactics_fingerprints and self.tactics_fingerprints.strip():
            try:
                fps = json.loads(self.tactics_fingerprints)
                return bool(fps)
            except Exception:
                pass
        return (getattr(self, "_tactics_len", 0) or 0) > 2

    def compute_decklist_fingerprint(self) -> str:
        """SHA-256 of sorted (card_name, quantity) pairs and commander(s). Ignores prices/metadata."""
        import hashlib
        import json
        counts: dict[str, int] = {}
        for c in self.get_parsed_cards():
            name = (c.get("name") or "").strip().lower()
            if name:
                counts[name] = counts.get(name, 0) + int(c.get("quantity", 1) or 1)
        cmdrs = sorted(n.strip().lower() for n in (self.commander_name or "").split(",") if n.strip())
        payload = json.dumps({"cards": sorted(counts.items()), "commanders": cmdrs}, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get_tactics(self) -> dict:
        """Returns deserialized tactics dict."""
        if not self.tactics_json:
            return {}
        try:
            import json
            return json.loads(self.tactics_json)
        except Exception:
            return {}

    def get_tactics_status(self) -> dict:
        """Returns status of stored tactics including staleness against current decklist fingerprint."""
        current_fp = self.compute_decklist_fingerprint()

        # Fast path: check precomputed fingerprints without loading tactics_json blob
        fps = None
        if not self._blob_loaded("tactics_json"):
            if (getattr(self, "_tactics_len", 0) or 0) <= 2:
                return {
                    "has_tactics": False,
                    "stale": False,
                    "stale_sections": [],
                    "current_fingerprint": current_fp,
                    "total_sections": 0,
                }
            if self.tactics_fingerprints and self.tactics_fingerprints.strip():
                try:
                    fps = json.loads(self.tactics_fingerprints)
                except Exception:
                    fps = None

        if fps is not None:
            if not fps:
                return {
                    "has_tactics": False,
                    "stale": False,
                    "stale_sections": [],
                    "current_fingerprint": current_fp,
                    "total_sections": 0,
                }
            stale_sections = [
                sec_name for sec_name, sec_fp in fps.items()
                if sec_fp != current_fp
            ]
            return {
                "has_tactics": True,
                "stale": bool(stale_sections),
                "stale_sections": stale_sections,
                "current_fingerprint": current_fp,
                "total_sections": len(fps),
            }

        # Fallback: load full tactics if blob is in memory or fingerprints not yet populated
        tactics = self.get_tactics()
        sections = tactics.get("sections", {})
        if not sections:
            return {
                "has_tactics": False,
                "stale": False,
                "stale_sections": [],
                "current_fingerprint": current_fp,
                "total_sections": 0,
            }
        stale_sections = [
            sec_name for sec_name, sec_val in sections.items()
            if sec_val.get("deck_fingerprint") != current_fp
        ]
        return {
            "has_tactics": True,
            "stale": bool(stale_sections),
            "stale_sections": stale_sections,
            "current_fingerprint": current_fp,
            "total_sections": len(sections),
        }

    def get_upgrades(self) -> dict:
        """Returns deserialized upgrades dict."""
        if not self.upgrades_json:
            return {}
        try:
            import json
            return json.loads(self.upgrades_json)
        except Exception:
            return {}

    @property
    def status(self) -> str:
        """Returns clinical lifecycle status: 'ready', 'stats_only', or 'draft'."""
        if self.has_ai_analysis:
            return "ready"
        stats = self.get_stats(allow_recompute=False)
        if stats and "land_drop_probabilities" in stats:
            return "stats_only"
        return "draft"

    def get_parsed_cards(self) -> list[dict]:
        """Returns deserialized cards_data list (memoized per cards_data snapshot)."""
        raw = self.cards_data
        if not raw:
            return []
        cached_raw = getattr(self, "_cached_cards_raw", None)
        if cached_raw is raw:
            cached_val = getattr(self, "_cached_cards_val", None)
            if cached_val is not None:
                return [dict(c) for c in cached_val]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                self._cached_cards_raw = raw
                self._cached_cards_val = parsed
                return [dict(c) for c in parsed]
            return []
        except Exception:
            return []

    def get_stats(self, allow_recompute: bool = True) -> dict:
        """Returns deserialized stats dict or calculates it dynamically from cards_data."""
        raw_stats = self.stats_json
        if raw_stats:
            cached_raw = getattr(self, "_cached_stats_raw", None)
            if cached_raw is raw_stats:
                cached_val = getattr(self, "_cached_stats_val", None)
                if cached_val is not None:
                    return cached_val
            try:
                data = json.loads(raw_stats)
                if isinstance(data, dict):
                    if "pip_breakdown" in data and "land_drop_probabilities" in data and "mana_sinks" in data:
                        self._cached_stats_raw = raw_stats
                        self._cached_stats_val = data
                        return data
                    if not allow_recompute:
                        self._cached_stats_raw = raw_stats
                        self._cached_stats_val = data
                        return data
            except Exception:
                pass

        # Calculate stats dynamically using DeckAnalyzer if missing or partial
        cards = self.get_parsed_cards()
        if not cards:
            return {}

        if allow_recompute:
            try:
                from deck_analyzer import DeckAnalyzer
                analyzer = DeckAnalyzer()
                cmdrs = [c.strip() for c in (self.commander_name or "").split(",") if c.strip()]
                res = analyzer.analyze({"cards": cards, "deck_name": self.deck_name, "commander": cmdrs})
                computed_stats = res.get("stats", {})
                if computed_stats:
                    try:
                        self.stats_json = json.dumps(computed_stats)
                        self._cached_stats_raw = self.stats_json
                        self._cached_stats_val = computed_stats
                        if self.total_value is None and computed_stats.get("total_value") is not None:
                            self.total_value = float(computed_stats["total_value"])
                        if self.avg_cmc is None and computed_stats.get("avg_cmc") is not None:
                            self.avg_cmc = float(computed_stats["avg_cmc"])
                        if not self.color_identity and computed_stats.get("color_identity"):
                            self.color_identity = ",".join(computed_stats["color_identity"])
                        if self.id is not None:
                            db.session.commit()
                    except Exception:
                        try:
                            db.session.rollback()
                        except Exception:
                            pass
                return computed_stats
            except Exception:
                pass

        # Fast fallback basic calculation (also used when allow_recompute=False)
        if True:
            type_counts = {}
            cmc_curve = {"0": 0, "1": 0, "2": 0, "3": 0, "4": 0, "5": 0, "6": 0, "7+": 0}
            total_val = 0.0
            total_cmc_val = 0.0
            nonland_count = 0
            colors_set = set()

            for c in cards:
                qty = c.get("quantity", 1)
                t_line = (c.get("type_line") or "").lower()

                primary = "Other"
                if "creature" in t_line:
                    primary = "Creatures"
                elif "instant" in t_line:
                    primary = "Instants"
                elif "sorcery" in t_line:
                    primary = "Sorceries"
                elif "artifact" in t_line:
                    primary = "Artifacts"
                elif "enchantment" in t_line:
                    primary = "Enchantments"
                elif "planeswalker" in t_line:
                    primary = "Planeswalkers"
                elif "land" in t_line:
                    primary = "Lands"
                elif "battle" in t_line:
                    primary = "Battles"
                type_counts[primary] = type_counts.get(primary, 0) + qty

                if "land" not in t_line:
                    cmc = float(c.get("cmc", 0))
                    total_cmc_val += (cmc * qty)
                    nonland_count += qty
                    cmc_key = "7+" if cmc >= 7 else str(int(cmc))
                    cmc_curve[cmc_key] = cmc_curve.get(cmc_key, 0) + qty

                price_usd = c.get("price_usd")
                if price_usd:
                    try:
                        total_val += float(price_usd) * qty
                    except Exception:
                        pass

                for col in c.get("color_identity", []):
                    colors_set.add(col)

            return {
                "total_value": round(total_val, 2),
                "avg_cmc": round(total_cmc_val / nonland_count, 2) if nonland_count > 0 else 0.0,
                "type_counts": type_counts,
                "cmc_curve": cmc_curve,
                "color_identity": sorted(list(colors_set)),
            }

    def get_color_identity_list(self) -> list[str]:
        """Returns list of color identity letters e.g. ['W', 'U', 'B']."""
        if self.color_identity:
            return [c.strip() for c in self.color_identity.split(",") if c.strip()]
        stats = self.get_stats(allow_recompute=False)
        return stats.get("color_identity", [])

    def get_analysis(self) -> dict:
        """Returns deserialized Gemini analysis dict."""
        if not self.analysis_json:
            return {}
        try:
            import json
            return json.loads(self.analysis_json)
        except Exception:
            return {}

    def to_dict(self, include_full: bool = True, allow_recompute: bool = False):
        """Serializes deck record into a dict for JSON API responses."""
        stats = self.get_stats(allow_recompute=allow_recompute)
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "deck_name": self.deck_name,
            "commander_name": self.commander_name,
            "commander_art": self.commander_art,
            "source_url": self.source_url,
            "source_type": self.source_type,
            "model_used": self.model_used,
            "power_level": self.power_level,
            "power_bracket": self.power_bracket,
            "archetype": self.archetype,
            "total_cards": self.total_cards,
            "total_value": self.total_value if self.total_value is not None else stats.get("total_value", 0.0),
            "avg_cmc": self.avg_cmc if self.avg_cmc is not None else stats.get("avg_cmc", 0.0),
            "color_identity": self.get_color_identity_list(),
            "is_pauper": self.is_pauper_commander,
            "deck_format": "pauper_commander" if self.is_pauper_commander else (self.deck_format or "commander"),
            "has_ai_analysis": self.has_ai_analysis,
            "has_upgrades": self.has_upgrades,
            "has_tactics": self.has_tactics,
            "tactics_stale": self.get_tactics_status()["stale"],
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "stats": stats,
            "rule_evaluation": stats.get("rule_evaluation") or {},
        }
        if include_full:
            data["raw_decklist"] = self.raw_decklist
            data["cards_data"] = self.get_parsed_cards()
            data["analysis"] = self.get_analysis()
            data["upgrades"] = self.get_upgrades()
            data["tactics"] = self.get_tactics()
            data["tactics_status"] = self.get_tactics_status()
        return data


class UserInventoryCard(db.Model):
    """Magic: The Gathering card owned by user in their collection/inventory (e.g. imported from ManaBox)."""

    __tablename__ = "user_inventory_card"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = db.Column(db.String(255), index=True, nullable=False)
    raw_name = db.Column(db.String(255), nullable=True)
    set_code = db.Column(db.String(20), index=True, nullable=True)
    set_name = db.Column(db.String(255), nullable=True)
    collector_number = db.Column(db.String(50), nullable=True)
    scryfall_id = db.Column(db.String(64), index=True, nullable=True)
    quantity = db.Column(db.Integer, default=1, nullable=False)
    foil = db.Column(db.String(30), default="normal", nullable=False)
    condition = db.Column(db.String(50), nullable=True)
    language = db.Column(db.String(20), default="en", nullable=True)
    purchase_price = db.Column(db.Float, nullable=True)
    binder_name = db.Column(db.String(255), nullable=True)
    rarity = db.Column(db.String(50), nullable=True)
    mana_cost = db.Column(db.String(100), nullable=True)
    cmc = db.Column(db.Float, nullable=True)
    type_line = db.Column(db.String(255), nullable=True)
    oracle_text = db.Column(db.Text, nullable=True)
    color_identity = db.Column(db.String(50), nullable=True)
    image_uri = db.Column(db.Text, nullable=True)
    price_usd = db.Column(db.Float, nullable=True)
    price_usd_foil = db.Column(db.Float, nullable=True)
    enrichment_attempts = db.Column(db.Integer, default=0, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    def get_color_identity_list(self) -> list[str]:
        """Returns list of color identity letters e.g. ['W', 'U', 'B']."""
        if self.color_identity:
            return [c.strip() for c in self.color_identity.split(",") if c.strip()]
        return []

    def to_dict(self, include_metadata: bool = True) -> dict:
        """Serializes collection card record into a dict."""
        effective_price = (
            self.price_usd_foil
            if (self.foil and self.foil.lower() in ("foil", "etched") and self.price_usd_foil is not None)
            else self.price_usd
        )
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "name": self.name,
            "raw_name": self.raw_name or self.name,
            "set_code": self.set_code or "",
            "set_name": self.set_name or "",
            "collector_number": self.collector_number or "",
            "scryfall_id": self.scryfall_id,
            "quantity": self.quantity,
            "foil": self.foil or "normal",
            "condition": self.condition or "Near Mint",
            "language": self.language or "en",
            "purchase_price": self.purchase_price,
            "binder_name": self.binder_name or "",
            "is_ordered": (self.binder_name or "").strip().lower() == "ordered",
            "rarity": self.rarity or "",
            "mana_cost": self.mana_cost or "",
            "cmc": self.cmc or 0.0,
            "type_line": self.type_line or "",
            "color_identity": self.get_color_identity_list(),
            "image_uri": self.image_uri,
            "price_usd": self.price_usd,
            "price_usd_foil": self.price_usd_foil,
            "effective_price": effective_price,
            "total_value": round((effective_price or 0.0) * self.quantity, 2),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_metadata:
            data["oracle_text"] = self.oracle_text or ""
        return data


class EDHRECCache(db.Model):
    """Local cache for EDHREC JSON API payloads with 24-hour TTL."""

    __tablename__ = "edhrec_cache"

    id = db.Column(db.Integer, primary_key=True)
    cache_key = db.Column(db.String(255), unique=True, index=True, nullable=False)
    data_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=utc_now)
    expires_at = db.Column(db.DateTime, index=True, nullable=False)

    @classmethod
    def get_cached(cls, cache_key: str) -> dict | None:
        """Retrieves and deserializes unexpired cached data, or None if expired/missing."""
        import json
        try:
            now = utc_now()
            entry = cls.query.filter(cls.cache_key == cache_key).first()
            if not entry:
                return None
            exp = entry.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp < now:
                return None
            return json.loads(entry.data_json)
        except Exception:
            return None

    @classmethod
    def set_cached(cls, cache_key: str, data: dict, ttl_hours: int = 24) -> None:
        """Stores or updates cached data with TTL in hours."""
        import json
        try:
            now = utc_now()
            expires = now + timedelta(hours=ttl_hours)
            entry = cls.query.filter_by(cache_key=cache_key).first()
            if not entry:
                entry = cls(
                    cache_key=cache_key,
                    data_json=json.dumps(data),
                    created_at=now,
                    expires_at=expires,
                )
                db.session.add(entry)
            else:
                entry.data_json = json.dumps(data)
                entry.created_at = now
                entry.expires_at = expires
            db.session.commit()
        except Exception:
            db.session.rollback()

    @classmethod
    def clear_expired(cls) -> int:
        """Deletes expired cache records from the database."""
        try:
            now = utc_now()
            deleted = cls.query.filter(cls.expires_at < now).delete(synchronize_session=False)
            db.session.commit()
            return deleted
        except Exception:
            db.session.rollback()
            return 0


class SecretLairAnalysis(db.Model):
    """Saved Secret Lair Superdrop analysis and commander deck recommendations."""

    __tablename__ = "secret_lair_analysis"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    title = db.Column(db.String(255), nullable=False, default="Secret Lair Superdrop")
    source_url = db.Column(db.Text, nullable=True)
    banner_image = db.Column(db.Text, nullable=True)
    drops_data = db.Column(db.Text, nullable=True)  # JSON string of parsed drops, cards, and Scryfall valuations
    analysis_json = db.Column(db.Text, nullable=True)  # JSON string of Gemini tactical analysis and recommendations
    model_used = db.Column(db.String(100), default="gemini-4-hydrogen")
    target_deck_ids = db.Column(db.String(255), nullable=True)  # Comma-separated deck IDs evaluated
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    def get_drops(self) -> list[dict]:
        """Returns deserialized drops_data list."""
        if not self.drops_data:
            return []
        try:
            return json.loads(self.drops_data)
        except Exception:
            return []

    def get_analysis(self) -> dict:
        """Returns deserialized analysis_json dict."""
        if not self.analysis_json:
            return {}
        try:
            return json.loads(self.analysis_json)
        except Exception:
            return {}

    def to_dict(self, include_details: bool = True) -> dict:
        """Serializes SecretLairAnalysis record into dict."""
        drops = self.get_drops()
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "title": self.title,
            "source_url": self.source_url,
            "banner_image": self.banner_image,
            "drops": drops if include_details else [],
            "drops_count": len(drops),
            "model_used": self.model_used,
            "target_deck_ids": self.target_deck_ids,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_details:
            data["analysis"] = self.get_analysis()
        else:
            data["analysis"] = {}
        return data


class CardAddAnalysis(db.Model):
    """Saved Card Add Analysis record evaluating cards or Secret Lair drops against Commander decks."""

    __tablename__ = "card_add_analysis"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    title = db.Column(db.String(255), nullable=False, default="Card Add Analysis")
    source_type = db.Column(db.String(50), default="card_list")  # 'single_card', 'card_list', 'secret_lair'
    input_text = db.Column(db.Text, nullable=True)
    cards_data = db.Column(db.Text, nullable=True)  # JSON string of parsed and enriched candidate cards
    analysis_json = db.Column(db.Text, nullable=True)  # JSON string of full analysis output (matrix, breakdowns, etc.)
    model_used = db.Column(db.String(100), default="gemini-4-hydrogen")
    target_deck_ids = db.Column(db.String(255), nullable=True)  # Comma-separated deck IDs evaluated
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    def get_cards(self) -> list[dict]:
        """Returns deserialized cards_data list."""
        if not self.cards_data:
            return []
        try:
            return json.loads(self.cards_data)
        except Exception:
            return []

    def get_analysis(self) -> dict:
        """Returns deserialized analysis_json dict."""
        if not self.analysis_json:
            return {}
        try:
            return json.loads(self.analysis_json)
        except Exception:
            return {}

    def to_dict(self, include_details: bool = True) -> dict:
        """Serializes CardAddAnalysis record into dict."""
        cards = self.get_cards()
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "title": self.title,
            "source_type": self.source_type,
            "input_text": self.input_text if include_details else None,
            "cards": cards if include_details else [],
            "cards_count": len(cards),
            "model_used": self.model_used,
            "target_deck_ids": self.target_deck_ids,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_details:
            data["analysis"] = self.get_analysis()
        else:
            data["analysis"] = {}
        return data




class CommanderPlaytestSession(db.Model):
    """Stores full persistent state for an active or archived Commander playtesting session."""

    __tablename__ = "commander_playtest_session"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title = db.Column(db.String(255), nullable=False, default="Commander Playtest")
    deck_ids = db.Column(db.Text, nullable=False)  # JSON list of deck IDs in seat order
    num_players = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(
        db.String(20), nullable=False, default="active", index=True
    )  # active | finished | archived
    state_json = deferred(db.Column(db.Text, nullable=False), group="pt_state")  # Full JSON game state
    state_version = db.Column(db.Integer, nullable=False, default=1)
    checkpoints_json = deferred(db.Column(db.Text, nullable=True), group="pt_checkpoints")  # Named snapshots (JSON list)
    turn_number = db.Column(db.Integer, default=1, index=True)  # Denormalized for listing
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now, index=True)

    def get_deck_ids(self) -> list[int]:
        if not self.deck_ids:
            return []
        try:
            return json.loads(self.deck_ids)
        except Exception:
            return []

    def get_state(self) -> dict:
        if not self.state_json:
            return {}
        try:
            return json.loads(self.state_json)
        except Exception:
            return {}

    def get_checkpoints(self) -> list[dict]:
        if not self.checkpoints_json:
            return []
        try:
            return json.loads(self.checkpoints_json)
        except Exception:
            return []

    def to_dict(self, include_state: bool = True) -> dict:
        data = {
            "id": self.id,
            "user_id": self.user_id,
            "title": self.title,
            "deck_ids": self.get_deck_ids(),
            "num_players": self.num_players,
            "status": self.status,
            "state_version": self.state_version,
            "turn_number": self.turn_number,
            "checkpoints_count": len(self.get_checkpoints()),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_state:
            data["state"] = self.get_state()
            data["checkpoints"] = self.get_checkpoints()
        return data


class TCGPlayerOrder(db.Model):
    """Tracks a TCGplayer purchase order from 'ordered' / 'shipped' / 'partial' (in transit) to 'completed' (in binder)."""

    __tablename__ = "tcgplayer_order"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    order_number = db.Column(db.String(120), nullable=False, index=True)
    parent_order_number = db.Column(db.String(120), nullable=True, index=True)
    package_fingerprint = db.Column(db.String(64), nullable=True, index=True)
    email_message_id = db.Column(db.String(255), nullable=True, index=True)
    order_date_str = db.Column(db.String(100), nullable=True)
    seller_summary = db.Column(db.String(255), nullable=True)
    source = db.Column(db.String(50), default="manual_paste")  # 'gmail_imap' | 'manual_paste' | 'mcp_import'
    status = db.Column(db.String(30), default="ordered", nullable=False, index=True)  # 'ordered' | 'shipped' | 'partial' | 'completed'
    target_binder_name = db.Column(db.String(255), default="Acquired")
    carrier = db.Column(db.String(50), nullable=True)
    tracking_number = db.Column(db.String(120), nullable=True)
    tracking_url = db.Column(db.String(512), nullable=True)
    total_price = db.Column(db.Float, nullable=True)
    total_quantity = db.Column(db.Integer, default=0, nullable=False)
    unique_cards_count = db.Column(db.Integer, default=0, nullable=False)
    items_json = db.Column(db.Text, nullable=True)  # JSON list of ordered card items + per-item arrival telemetry
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    shipped_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

    @property
    def is_in_transit(self) -> bool:
        return (self.status or "ordered") in ("ordered", "shipped", "partial")

    def get_items(self) -> list[dict]:
        """Returns deserialized items list."""
        if not self.items_json:
            return []
        try:
            data = json.loads(self.items_json)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def to_dict(self) -> dict:
        """Serializes TCGPlayerOrder record into dict with normalized receipt and price telemetry."""
        raw_items = self.get_items()
        status_val = self.status or "ordered"
        normalized_items: list[dict] = []
        price_sum = 0.0
        has_any_price = False
        computed_total_qty = 0
        received_qty_sum = 0

        for item in raw_items:
            if not isinstance(item, dict):
                continue
            item_copy = dict(item)
            qty = max(1, int(item_copy.get("quantity") or 1))
            computed_total_qty += qty
            if status_val == "completed":
                rec_qty = qty
            else:
                try:
                    rec_qty = min(qty, max(0, int(item_copy.get("received_qty") or (qty if item_copy.get("received") else 0))))
                except (ValueError, TypeError):
                    rec_qty = 0
            item_copy["quantity"] = qty
            item_copy["received_qty"] = rec_qty
            item_copy["received"] = rec_qty >= qty
            if "received_binder" not in item_copy:
                item_copy["received_binder"] = self.target_binder_name or "Acquired" if item_copy["received"] else ""
            raw_price = item_copy.get("price")
            if raw_price is not None:
                try:
                    p_float = float(raw_price)
                    if p_float >= 0:
                        price_sum += p_float * qty
                        has_any_price = True
                except (ValueError, TypeError):
                    pass
            received_qty_sum += rec_qty
            normalized_items.append(item_copy)

        total_qty = computed_total_qty or self.total_quantity or 0
        remaining_qty = max(0, total_qty - received_qty_sum)
        computed_price = (
            round(float(self.total_price), 2)
            if self.total_price is not None
            else (round(price_sum, 2) if has_any_price else None)
        )

        return {
            "id": self.id,
            "user_id": self.user_id,
            "order_number": self.order_number,
            "parent_order_number": self.parent_order_number or "",
            "package_fingerprint": self.package_fingerprint or "",
            "email_message_id": self.email_message_id,
            "order_date_str": self.order_date_str or (self.created_at.strftime("%b %d, %Y") if self.created_at else ""),
            "seller_summary": self.seller_summary or "TCGplayer Seller",
            "source": self.source or "manual_paste",
            "status": status_val,
            "is_in_transit": status_val in ("ordered", "shipped", "partial"),
            "target_binder_name": self.target_binder_name or "Acquired",
            "carrier": self.carrier or "",
            "tracking_number": self.tracking_number or "",
            "tracking_url": self.tracking_url or "",
            "total_price": computed_price,
            "total_quantity": total_qty,
            "received_quantity": received_qty_sum,
            "remaining_quantity": remaining_qty,
            "unique_cards_count": self.unique_cards_count or len(normalized_items),
            "items": normalized_items,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "shipped_at": self.shipped_at.isoformat() if self.shipped_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }


class SavedTcgSeller(db.Model):
    """Stores favorite/recommended TCGplayer sellers for rapid Black Friday store scanning."""

    __tablename__ = "saved_tcg_seller"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    seller_key = db.Column(db.String(32), nullable=False, index=True)
    seller_name = db.Column(db.String(255), nullable=True)
    store_url = db.Column(db.String(512), nullable=True)
    note = db.Column(db.String(255), nullable=True)
    seller_rating = db.Column(db.Float, nullable=True)
    seller_sales = db.Column(db.String(64), nullable=True)
    is_direct = db.Column(db.Boolean, default=False, nullable=False)
    is_gold = db.Column(db.Boolean, default=False, nullable=False)
    is_certified_shop = db.Column(db.Boolean, default=False, nullable=False)
    last_scanned_at = db.Column(db.DateTime, nullable=True)
    last_summary_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)

    __table_args__ = (
        db.UniqueConstraint("user_id", "seller_key", name="uq_saved_tcg_seller_user_key"),
    )

    def get_last_summary(self) -> dict:
        """Returns deserialized summary dict from the most recent Seller Value Scan."""
        if not self.last_summary_json:
            return {}
        try:
            data = json.loads(self.last_summary_json)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def to_dict(self) -> dict:
        """Serializes SavedTcgSeller record for UI chips and API/MCP responses."""
        clean_key = (self.seller_key or "").strip().lower()
        default_url = (
            f"https://www.tcgplayer.com/search/magic/product?seller={clean_key}&view=grid"
            if clean_key
            else "https://www.tcgplayer.com"
        )
        return {
            "id": self.id,
            "userId": self.user_id,
            "sellerKey": clean_key,
            "sellerName": self.seller_name or f"Seller {clean_key}",
            "storeUrl": self.store_url or default_url,
            "note": self.note or "",
            "sellerRating": self.seller_rating,
            "sellerSales": self.seller_sales or "",
            "directSeller": bool(self.is_direct),
            "goldSeller": bool(self.is_gold),
            "certifiedShop": bool(self.is_certified_shop),
            "lastScannedAt": self.last_scanned_at.isoformat() if self.last_scanned_at else None,
            "lastSummary": self.get_last_summary(),
            "createdAt": self.created_at.isoformat() if self.created_at else None,
        }


