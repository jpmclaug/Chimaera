from __future__ import annotations

import json
import logging
import os
import queue
import re
import secrets
import threading
import time
import urllib.parse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List, Union, Tuple, Set
from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    redirect,
    url_for,
    flash,
    session,
    g,
    send_from_directory,
)
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from werkzeug.middleware.proxy_fix import ProxyFix
from config import Config
from models import (
    db,
    User,
    AllowedEmail,
    WatchlistItem,
    VendorPrice,
    SystemSetting,
    ActivityLog,
    MicrocenterItem,
    MicrocenterHistory,
    DeckAnalysis,
    UserInventoryCard,
    SecretLairAnalysis,
    CardAddAnalysis,
    CommanderPlaytestSession,
    TCGPlayerOrder,
    SavedTcgSeller,
    utc_now,
)
from playtest_engine import PlaytestEngine
from deal_engine import DealEngine
from tag_buyout_optimizer import TagBuyoutOptimizer, DEFAULT_STORE_SHIPPING
from providers import (
    ScryfallProvider,
    MightyMeepleProvider,
    MicrocenterProvider,
    EDHRECProvider,
    TCGplayerLotProvider,
    TCGplayerSealedProvider,
    TCGplayerSellerScanner,
    SellerNotFoundError,
)
from providers.tcgplayer_seller_scan import build_user_scout_context
from providers.scout_catalogs import POPULAR_CREATURE_TYPES
from deck_parser import DeckParser, DeckParseError
from card_classifier import MTGCardClassifier
from deck_analyzer import DeckAnalyzer
from deck_comparator import DeckComparator
from inventory_parser import ManaBoxInventoryParser, InventoryParseError
from inventory_manager import InventoryManager
from gdrive_picker import DriveClient, DrivePickerError
from deck_upgrade_engine import DualTierUpgradeEngine
from card_utils import fix_mojibake, strip_accents, get_card_match_keys, normalize_card_name, card_names_match
from gemini_analyzer import (
    GeminiAnalyzer,
    GeminiAnalysisError,
    TACTICS_SECTIONS,
    ALLOWED_MODEL_IDS as GEMINI_ALLOWED_MODEL_IDS,
    SUPPORTED_MODELS as GEMINI_SUPPORTED_MODELS,
    DEFAULT_MODEL as GEMINI_DEFAULT_MODEL,
)
from secret_lair_advisor import (
    SecretLairScraper,
    SecretLairFinancialEvaluator,
    SecretLairGeminiAdvisor,
)
from card_add_evaluator import CardAddEvaluator
from tcgplayer_parser import (
    TCGPlayerPurchaseParser,
    TCGPlayerEmailFetcher,
    extract_parenthetical_alias,
    compute_package_fingerprint,
    extract_parent_order_number,
    _is_generic_seller,
    _is_generic_order_number,
    _build_tracking_url,
    _infer_carrier_from_url_or_number,
)
from timewalked_analyzer import (
    ArchidektClient as TimewalkedArchidektClient,
    BRACKET_NAMES as TIMEWALKED_BRACKET_NAMES,
    DEFAULT_RATIO_TARGETS as TIMEWALKED_RATIO_TARGETS,
    DeckClassifier as TimewalkedDeckClassifier,
    EdhrecClient as TimewalkedEdhrecClient,
    GAME_CHANGERS as TIMEWALKED_GAME_CHANGERS,
    HttpJsonClient as TimewalkedHttpJsonClient,
    STRONG_STAPLES as TIMEWALKED_STRONG_STAPLES,
    SuggestedUpgradeEngine as TimewalkedSuggestedUpgradeEngine,
    format_analysis_report as format_timewalked_report,
    parse_decklist_text as parse_timewalked_decklist,
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

_deck_tactics_locks = defaultdict(threading.Lock)


class _CachedUser:
    """Lightweight detached snapshot of scalar User attributes for TTL auth caching."""

    __slots__ = (
        "id",
        "email",
        "name",
        "picture",
        "is_admin",
        "is_active",
        "discord_webhook_url",
        "inventory_gdrive_url",
        "inventory_gdrive_file_id",
        "inventory_gdrive_file_name",
        "inventory_gdrive_sha256",
        "api_token",
        "created_at",
        "last_login",
    )

    def __init__(self, **kwargs):
        for slot in self.__slots__:
            setattr(self, slot, kwargs.get(slot))

    @classmethod
    def from_orm(cls, user_obj: User) -> "_CachedUser":
        return cls(
            id=user_obj.id,
            email=user_obj.email,
            name=user_obj.name,
            picture=user_obj.picture,
            is_admin=bool(user_obj.is_admin),
            is_active=bool(user_obj.is_active),
            discord_webhook_url=user_obj.discord_webhook_url,
            inventory_gdrive_url=user_obj.inventory_gdrive_url,
            inventory_gdrive_file_id=user_obj.inventory_gdrive_file_id,
            inventory_gdrive_file_name=user_obj.inventory_gdrive_file_name,
            inventory_gdrive_sha256=user_obj.inventory_gdrive_sha256,
            api_token=user_obj.api_token,
            created_at=user_obj.created_at,
            last_login=user_obj.last_login,
        )


_SCHEMA_MIGRATION_VERSION = "2026-12-watchlist-mp-stock-v1"


def _migrate_db_schema(app):
    """Ensures user, allowed_email, watchlist_item, and system_setting tables are configured across dialects."""
    with app.app_context():
        try:
            # Fast-path check: skip redundant DDL statements when schema version is already current
            skip_ddl = False
            try:
                with db.engine.connect() as ver_conn:
                    ver_row = ver_conn.execute(
                        db.text("SELECT value FROM system_setting WHERE key = 'schema_migration_version'")
                    ).fetchone()
                    if ver_row and ver_row[0] == _SCHEMA_MIGRATION_VERSION:
                        skip_ddl = True
            except Exception:
                skip_ddl = False

            dialect = db.engine.dialect.name
            if not skip_ddl and dialect == "sqlite":
                with db.engine.connect() as conn:
                    result = conn.execute(db.text("SELECT sql FROM sqlite_master WHERE type='table' AND name='watchlist_item'"))
                    row = result.fetchone()
                    if row and row[0]:
                        sql = row[0]
                        if "UNIQUE (scryfall_id)" in sql or "UNIQUE(scryfall_id)" in sql or "scryfall_id VARCHAR(64) NOT NULL" in sql:
                            logger.info("Migrating SQLite watchlist_item schema to support Any Version tracking...")
                            conn.execute(db.text("PRAGMA foreign_keys=OFF"))
                            conn.execute(db.text("""
                                CREATE TABLE IF NOT EXISTS watchlist_item_migration (
                                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                                    user_id INTEGER,
                                    name VARCHAR(255) NOT NULL,
                                    scryfall_id VARCHAR(64),
                                    set_code VARCHAR(10),
                                    collector_number VARCHAR(20),
                                    image_uri TEXT,
                                    finish VARCHAR(20) DEFAULT 'nonfoil',
                                    target_price FLOAT,
                                    notify_mm_stock BOOLEAN DEFAULT 1 NOT NULL,
                                    created_at DATETIME,
                                    FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
                                )
                            """))
                            conn.execute(db.text("""
                                INSERT INTO watchlist_item_migration (id, user_id, name, scryfall_id, set_code, collector_number, image_uri, finish, target_price, notify_mm_stock, created_at)
                                SELECT id, NULL, name, scryfall_id, set_code, collector_number, image_uri, finish, target_price, 1, created_at FROM watchlist_item
                            """))
                            conn.execute(db.text("DROP TABLE watchlist_item"))
                            conn.execute(db.text("ALTER TABLE watchlist_item_migration RENAME TO watchlist_item"))
                            conn.execute(db.text("PRAGMA foreign_keys=ON"))
                            conn.commit()
                            logger.info("SQLite database migration completed successfully.")

                    # Ensure user_id column exists in watchlist_item
                    cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(watchlist_item)")).fetchall()]
                    if "user_id" not in cols:
                        logger.info("Adding user_id column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN user_id INTEGER REFERENCES user(id) ON DELETE CASCADE"))
                        conn.commit()

                    # Ensure notify_mm_stock column exists in watchlist_item
                    if "notify_mm_stock" not in cols:
                        logger.info("Adding notify_mm_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_mm_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    # Ensure notify_ck_stock column exists in watchlist_item
                    if "notify_ck_stock" not in cols:
                        logger.info("Adding notify_ck_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_ck_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    # Ensure notify_scg_stock and notify_csi_stock columns exist in watchlist_item
                    if "notify_scg_stock" not in cols:
                        logger.info("Adding notify_scg_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_scg_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    if "notify_csi_stock" not in cols:
                        logger.info("Adding notify_csi_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_csi_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    if "notify_gsg_stock" not in cols:
                        logger.info("Adding notify_gsg_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_gsg_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    if "notify_tof_stock" not in cols:
                        logger.info("Adding notify_tof_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_tof_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    if "notify_mp_stock" not in cols:
                        logger.info("Adding notify_mp_stock column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN notify_mp_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()

                    # Ensure tag column exists in watchlist_item
                    if "tag" not in cols:
                        logger.info("Adding tag column to watchlist_item...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN tag VARCHAR(100)"))
                        conn.commit()

                    # Ensure in-person card metadata and sealed product columns exist in watchlist_item
                    for col_name, col_type in [
                        ("type_line", "VARCHAR(255)"),
                        ("color_identity", "VARCHAR(50)"),
                        ("colors", "VARCHAR(50)"),
                        ("mana_cost", "VARCHAR(100)"),
                        ("cmc", "FLOAT"),
                        ("tcgplayer_product_id", "INTEGER"),
                        ("tcgplayer_market_price", "FLOAT"),
                        ("is_active", "BOOLEAN DEFAULT 1 NOT NULL"),
                        ("inactivated_at", "DATETIME"),
                        ("inactivated_reason", "VARCHAR(64)"),
                    ]:
                        if col_name not in cols:
                            logger.info(f"Adding {col_name} column to watchlist_item...")
                            conn.execute(db.text(f"ALTER TABLE watchlist_item ADD COLUMN {col_name} {col_type}"))
                            conn.commit()

                    # Ensure search_url column exists in vendor_price
                    vp_cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(vendor_price)")).fetchall()]
                    if "search_url" not in vp_cols:
                        logger.info("Adding search_url column to vendor_price...")
                        conn.execute(db.text("ALTER TABLE vendor_price ADD COLUMN search_url TEXT"))
                        conn.commit()

                    # Ensure discord_webhook_url column exists in user table
                    user_cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(user)")).fetchall()]
                    if "discord_webhook_url" not in user_cols:
                        logger.info("Adding discord_webhook_url column to user table...")
                        conn.execute(db.text("ALTER TABLE user ADD COLUMN discord_webhook_url VARCHAR(500)"))
                        conn.commit()

                    # Ensure microcenter_item table exists in SQLite
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS microcenter_item (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            sku VARCHAR(50) NOT NULL UNIQUE,
                            product_id VARCHAR(50),
                            name VARCHAR(255) NOT NULL,
                            product_url TEXT,
                            image_url TEXT,
                            current_price FLOAT NOT NULL DEFAULT 0.0,
                            previous_price FLOAT,
                            original_price FLOAT,
                            in_stock BOOLEAN NOT NULL DEFAULT 1,
                            stock_count INTEGER,
                            stock_text VARCHAR(100),
                            store_id VARCHAR(20) NOT NULL DEFAULT '175',
                            store_name VARCHAR(100) NOT NULL DEFAULT 'Charlotte',
                            category VARCHAR(100),
                            target_price FLOAT,
                            notify_on_price_change BOOLEAN NOT NULL DEFAULT 1,
                            notify_on_restock BOOLEAN NOT NULL DEFAULT 1,
                            notify_on_low_stock BOOLEAN NOT NULL DEFAULT 1,
                            first_seen_at DATETIME,
                            last_scanned_at DATETIME,
                            last_price_change_at DATETIME,
                            last_stock_change_at DATETIME,
                            is_active BOOLEAN NOT NULL DEFAULT 1
                        )
                    """))
                    # Add column if table existed previously without it
                    try:
                        conn.execute(db.text("ALTER TABLE microcenter_item ADD COLUMN notify_on_low_stock BOOLEAN DEFAULT 1 NOT NULL"))
                        conn.commit()
                    except Exception:
                        pass
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS microcenter_history (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            item_id INTEGER NOT NULL,
                            price FLOAT NOT NULL,
                            original_price FLOAT,
                            in_stock BOOLEAN NOT NULL DEFAULT 1,
                            stock_count INTEGER,
                            stock_text VARCHAR(100),
                            price_change FLOAT NOT NULL DEFAULT 0.0,
                            stock_change INTEGER NOT NULL DEFAULT 0,
                            recorded_at DATETIME,
                            FOREIGN KEY (item_id) REFERENCES microcenter_item(id) ON DELETE CASCADE
                        )
                    """))
                    # Ensure deck_analysis table and columns exist in SQLite
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS deck_analysis (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER,
                            deck_name VARCHAR(255) NOT NULL DEFAULT 'Commander Deck',
                            commander_name VARCHAR(255),
                            commander_art TEXT,
                            source_url TEXT,
                            source_type VARCHAR(50) DEFAULT 'text',
                            raw_decklist TEXT,
                            cards_data TEXT,
                            stats_json TEXT,
                            analysis_json TEXT,
                            model_used VARCHAR(100) DEFAULT 'gemini-4-hydrogen',
                            power_level FLOAT,
                            power_bracket VARCHAR(50),
                            archetype VARCHAR(100),
                            total_cards INTEGER DEFAULT 100,
                            total_value FLOAT,
                            avg_cmc FLOAT,
                            color_identity VARCHAR(50),
                            is_pauper BOOLEAN DEFAULT 0 NOT NULL,
                            deck_format VARCHAR(50) DEFAULT 'commander' NOT NULL,
                            created_at DATETIME,
                            updated_at DATETIME,
                            FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
                        )
                    """))
                    da_cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(deck_analysis)")).fetchall()]
                    if "commander_art" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN commander_art TEXT"))
                    if "stats_json" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN stats_json TEXT"))
                    if "total_value" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN total_value FLOAT"))
                    if "avg_cmc" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN avg_cmc FLOAT"))
                    if "color_identity" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN color_identity VARCHAR(50)"))
                    if "is_pauper" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN is_pauper BOOLEAN DEFAULT 0 NOT NULL"))
                    if "deck_format" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN deck_format VARCHAR(50) DEFAULT 'commander' NOT NULL"))
                    if "upgrades_json" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN upgrades_json TEXT"))
                    if "tactics_json" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN tactics_json TEXT"))
                    if "tactics_fingerprints" not in da_cols:
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN tactics_fingerprints TEXT"))
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS user_inventory_card (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER NOT NULL,
                            name VARCHAR(255) NOT NULL,
                            raw_name VARCHAR(255),
                            set_code VARCHAR(20),
                            set_name VARCHAR(255),
                            collector_number VARCHAR(50),
                            scryfall_id VARCHAR(64),
                            quantity INTEGER NOT NULL DEFAULT 1,
                            foil VARCHAR(30) NOT NULL DEFAULT 'normal',
                            condition VARCHAR(50),
                            language VARCHAR(20) DEFAULT 'en',
                            purchase_price FLOAT,
                            binder_name VARCHAR(255),
                            rarity VARCHAR(50),
                            mana_cost VARCHAR(100),
                            cmc FLOAT,
                            type_line VARCHAR(255),
                            oracle_text TEXT,
                            color_identity VARCHAR(50),
                            image_uri TEXT,
                            price_usd FLOAT,
                            price_usd_foil FLOAT,
                            created_at DATETIME,
                            updated_at DATETIME,
                            FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
                        )
                    """))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_user_id ON user_inventory_card (user_id)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_name ON user_inventory_card (name)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_user_lname ON user_inventory_card (user_id, lower(name))"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_scryfall_id ON user_inventory_card (scryfall_id)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_user_cid ON user_inventory_card (user_id, color_identity)"))
                    inv_cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(user_inventory_card)")).fetchall()]
                    if "enrichment_attempts" not in inv_cols:
                        conn.execute(db.text("ALTER TABLE user_inventory_card ADD COLUMN enrichment_attempts INTEGER DEFAULT 0"))
                    user_cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(user)")).fetchall()]
                    if "inventory_gdrive_url" not in user_cols:
                        conn.execute(db.text("ALTER TABLE user ADD COLUMN inventory_gdrive_url TEXT"))
                    if "inventory_gdrive_file_id" not in user_cols:
                        conn.execute(db.text("ALTER TABLE user ADD COLUMN inventory_gdrive_file_id VARCHAR(128)"))
                    if "inventory_gdrive_file_name" not in user_cols:
                        conn.execute(db.text("ALTER TABLE user ADD COLUMN inventory_gdrive_file_name VARCHAR(255)"))
                    if "inventory_gdrive_sha256" not in user_cols:
                        conn.execute(db.text("ALTER TABLE user ADD COLUMN inventory_gdrive_sha256 VARCHAR(64)"))
                    if "api_token" not in user_cols:
                        conn.execute(db.text("ALTER TABLE user ADD COLUMN api_token VARCHAR(64)"))
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS secret_lair_analysis (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER,
                            title VARCHAR(255) NOT NULL DEFAULT 'Secret Lair Superdrop',
                            source_url TEXT,
                            banner_image TEXT,
                            drops_data TEXT,
                            analysis_json TEXT,
                            model_used VARCHAR(100) DEFAULT 'gemini-4-hydrogen',
                            target_deck_ids VARCHAR(255),
                            created_at DATETIME,
                            updated_at DATETIME,
                            FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
                        )
                    """))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_secret_lair_user_id ON secret_lair_analysis (user_id)"))
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS card_add_analysis (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER,
                            title VARCHAR(255) NOT NULL DEFAULT 'Card Add Analysis',
                            source_type VARCHAR(50) DEFAULT 'card_list',
                            input_text TEXT,
                            cards_data TEXT,
                            analysis_json TEXT,
                            model_used VARCHAR(100) DEFAULT 'gemini-4-hydrogen',
                            target_deck_ids VARCHAR(255),
                            created_at DATETIME,
                            updated_at DATETIME,
                            FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
                        )
                    """))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_card_add_user_id ON card_add_analysis (user_id)"))
                    conn.execute(db.text("""
                        CREATE TABLE IF NOT EXISTS tcgplayer_order (
                            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER NOT NULL,
                            order_number VARCHAR(120) NOT NULL,
                            parent_order_number VARCHAR(120),
                            package_fingerprint VARCHAR(64),
                            email_message_id VARCHAR(255),
                            order_date_str VARCHAR(100),
                            seller_summary VARCHAR(255),
                            source VARCHAR(50) DEFAULT 'manual_paste',
                            status VARCHAR(30) NOT NULL DEFAULT 'ordered',
                            target_binder_name VARCHAR(255) DEFAULT 'Acquired',
                            carrier VARCHAR(50),
                            tracking_number VARCHAR(120),
                            tracking_url VARCHAR(512),
                            total_price FLOAT,
                            total_quantity INTEGER NOT NULL DEFAULT 0,
                            unique_cards_count INTEGER NOT NULL DEFAULT 0,
                            items_json TEXT,
                            created_at DATETIME,
                            shipped_at DATETIME,
                            completed_at DATETIME,
                            FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
                        )
                    """))
                    tcg_cols = [r[1] for r in conn.execute(db.text("PRAGMA table_info(tcgplayer_order)")).fetchall()]
                    for col_name, col_type in [
                        ("parent_order_number", "VARCHAR(120)"),
                        ("package_fingerprint", "VARCHAR(64)"),
                        ("carrier", "VARCHAR(50)"),
                        ("tracking_number", "VARCHAR(120)"),
                        ("tracking_url", "VARCHAR(512)"),
                        ("total_price", "FLOAT"),
                        ("shipped_at", "DATETIME"),
                    ]:
                        if col_name not in tcg_cols:
                            logger.info(f"Adding {col_name} column to tcgplayer_order...")
                            conn.execute(db.text(f"ALTER TABLE tcgplayer_order ADD COLUMN {col_name} {col_type}"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_user_id ON tcgplayer_order (user_id)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_status ON tcgplayer_order (status)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_number ON tcgplayer_order (order_number)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_fingerprint ON tcgplayer_order (package_fingerprint)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_parent ON tcgplayer_order (parent_order_number)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_vendor_price_watchlist_id ON vendor_price (watchlist_id)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_vendor_price_watchlist_vendor ON vendor_price (watchlist_id, vendor_name)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_watchlist_item_user_active ON watchlist_item (user_id, is_active)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_microcenter_item_store_id ON microcenter_item (store_id)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_mc_history_item_recorded ON microcenter_history (item_id, recorded_at)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_activity_user_created ON activity_log (user_id, created_at)"))
                    conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_activity_action_created ON activity_log (action, created_at)"))
                    conn.commit()

            elif not skip_ddl and dialect in ("postgresql", "postgres"):
                try:
                    with db.engine.connect() as conn:
                        try:
                            conn.execute(db.text("SET lock_timeout = '4s'"))
                        except Exception:
                            pass
                        logger.info("Verifying PostgreSQL watchlist_item and user constraints and columns...")
                        conn.execute(db.text("ALTER TABLE watchlist_item ALTER COLUMN scryfall_id DROP NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item DROP CONSTRAINT IF EXISTS watchlist_item_scryfall_id_key"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES \"user\"(id) ON DELETE CASCADE"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_mm_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_ck_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_scg_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_csi_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_gsg_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_tof_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS notify_mp_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS tag VARCHAR(100)"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS type_line VARCHAR(255)"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS color_identity VARCHAR(50)"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS colors VARCHAR(50)"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS mana_cost VARCHAR(100)"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS cmc FLOAT"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS tcgplayer_product_id INTEGER"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS tcgplayer_market_price FLOAT"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS inactivated_at TIMESTAMP"))
                        conn.execute(db.text("ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS inactivated_reason VARCHAR(64)"))
                        conn.execute(db.text("ALTER TABLE vendor_price ADD COLUMN IF NOT EXISTS search_url TEXT"))
                        conn.execute(db.text("ALTER TABLE \"user\" ADD COLUMN IF NOT EXISTS discord_webhook_url VARCHAR(500)"))
                        conn.execute(db.text("ALTER TABLE \"user\" ADD COLUMN IF NOT EXISTS inventory_gdrive_url TEXT"))
                        conn.execute(db.text("ALTER TABLE \"user\" ADD COLUMN IF NOT EXISTS inventory_gdrive_file_id VARCHAR(128)"))
                        conn.execute(db.text("ALTER TABLE \"user\" ADD COLUMN IF NOT EXISTS inventory_gdrive_file_name VARCHAR(255)"))
                        conn.execute(db.text("ALTER TABLE \"user\" ADD COLUMN IF NOT EXISTS inventory_gdrive_sha256 VARCHAR(64)"))
                        conn.execute(db.text("ALTER TABLE \"user\" ADD COLUMN IF NOT EXISTS api_token VARCHAR(64)"))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS microcenter_item (
                                id SERIAL PRIMARY KEY,
                                sku VARCHAR(50) NOT NULL UNIQUE,
                                product_id VARCHAR(50),
                                name VARCHAR(255) NOT NULL,
                                product_url TEXT,
                                image_url TEXT,
                                current_price FLOAT NOT NULL DEFAULT 0.0,
                                previous_price FLOAT,
                                original_price FLOAT,
                                in_stock BOOLEAN NOT NULL DEFAULT TRUE,
                                stock_count INTEGER,
                                stock_text VARCHAR(100),
                                store_id VARCHAR(20) NOT NULL DEFAULT '175',
                                store_name VARCHAR(100) NOT NULL DEFAULT 'Charlotte',
                                category VARCHAR(100),
                                target_price FLOAT,
                                notify_on_price_change BOOLEAN NOT NULL DEFAULT TRUE,
                                notify_on_restock BOOLEAN NOT NULL DEFAULT TRUE,
                                notify_on_low_stock BOOLEAN NOT NULL DEFAULT TRUE,
                                first_seen_at TIMESTAMP,
                                last_scanned_at TIMESTAMP,
                                last_price_change_at TIMESTAMP,
                                last_stock_change_at TIMESTAMP,
                                is_active BOOLEAN NOT NULL DEFAULT TRUE
                            )
                        """))
                        conn.execute(db.text("ALTER TABLE microcenter_item ADD COLUMN IF NOT EXISTS notify_on_low_stock BOOLEAN DEFAULT TRUE NOT NULL"))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS microcenter_history (
                                id SERIAL PRIMARY KEY,
                                item_id INTEGER NOT NULL REFERENCES microcenter_item(id) ON DELETE CASCADE,
                                price FLOAT NOT NULL,
                                original_price FLOAT,
                                in_stock BOOLEAN NOT NULL DEFAULT TRUE,
                                stock_count INTEGER,
                                stock_text VARCHAR(100),
                                price_change FLOAT NOT NULL DEFAULT 0.0,
                                stock_change INTEGER NOT NULL DEFAULT 0,
                                recorded_at TIMESTAMP
                            )
                        """))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS deck_analysis (
                                id SERIAL PRIMARY KEY,
                                user_id INTEGER REFERENCES \"user\"(id) ON DELETE CASCADE,
                                deck_name VARCHAR(255) NOT NULL DEFAULT 'Commander Deck',
                                commander_name VARCHAR(255),
                                commander_art TEXT,
                                source_url TEXT,
                                source_type VARCHAR(50) DEFAULT 'text',
                                raw_decklist TEXT,
                                cards_data TEXT,
                                stats_json TEXT,
                                analysis_json TEXT,
                                model_used VARCHAR(100) DEFAULT 'gemini-4-hydrogen',
                                power_level FLOAT,
                                power_bracket VARCHAR(50),
                                archetype VARCHAR(100),
                                total_cards INTEGER DEFAULT 100,
                                total_value FLOAT,
                                avg_cmc FLOAT,
                                color_identity VARCHAR(50),
                                is_pauper BOOLEAN DEFAULT FALSE NOT NULL,
                                deck_format VARCHAR(50) DEFAULT 'commander' NOT NULL,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            )
                        """))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS commander_art TEXT"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS stats_json TEXT"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS total_value FLOAT"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS avg_cmc FLOAT"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS color_identity VARCHAR(50)"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS is_pauper BOOLEAN DEFAULT FALSE NOT NULL"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS deck_format VARCHAR(50) DEFAULT 'commander' NOT NULL"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS upgrades_json TEXT"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS tactics_json TEXT"))
                        conn.execute(db.text("ALTER TABLE deck_analysis ADD COLUMN IF NOT EXISTS tactics_fingerprints TEXT"))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS user_inventory_card (
                                id SERIAL PRIMARY KEY,
                                user_id INTEGER NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
                                name VARCHAR(255) NOT NULL,
                                raw_name VARCHAR(255),
                                set_code VARCHAR(20),
                                set_name VARCHAR(255),
                                collector_number VARCHAR(50),
                                scryfall_id VARCHAR(64),
                                quantity INTEGER NOT NULL DEFAULT 1,
                                foil VARCHAR(30) NOT NULL DEFAULT 'normal',
                                condition VARCHAR(50),
                                language VARCHAR(20) DEFAULT 'en',
                                purchase_price FLOAT,
                                binder_name VARCHAR(255),
                                rarity VARCHAR(50),
                                mana_cost VARCHAR(100),
                                cmc FLOAT,
                                type_line VARCHAR(255),
                                oracle_text TEXT,
                                color_identity VARCHAR(50),
                                image_uri TEXT,
                                price_usd FLOAT,
                                price_usd_foil FLOAT,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            )
                        """))
                        conn.execute(db.text("DROP INDEX IF EXISTS idx_inventory_user_id"))
                        conn.execute(db.text("DROP INDEX IF EXISTS idx_inventory_name"))
                        conn.execute(db.text("DROP INDEX IF EXISTS idx_inventory_lname_img"))
                        conn.execute(db.text("DROP INDEX IF EXISTS idx_inventory_scryfall_id"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_user_lname ON user_inventory_card (user_id, lower(name))"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_inventory_user_cid ON user_inventory_card (user_id, color_identity)"))
                        conn.execute(db.text("ALTER TABLE user_inventory_card ADD COLUMN IF NOT EXISTS enrichment_attempts INTEGER DEFAULT 0"))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS secret_lair_analysis (
                                id SERIAL PRIMARY KEY,
                                user_id INTEGER REFERENCES "user"(id) ON DELETE CASCADE,
                                title VARCHAR(255) NOT NULL DEFAULT 'Secret Lair Superdrop',
                                source_url TEXT,
                                banner_image TEXT,
                                drops_data TEXT,
                                analysis_json TEXT,
                                model_used VARCHAR(100) DEFAULT 'gemini-4-hydrogen',
                                target_deck_ids VARCHAR(255),
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            )
                        """))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_secret_lair_user_id ON secret_lair_analysis (user_id)"))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS card_add_analysis (
                                id SERIAL PRIMARY KEY,
                                user_id INTEGER REFERENCES "user"(id) ON DELETE CASCADE,
                                title VARCHAR(255) NOT NULL DEFAULT 'Card Add Analysis',
                                source_type VARCHAR(50) DEFAULT 'card_list',
                                input_text TEXT,
                                cards_data TEXT,
                                analysis_json TEXT,
                                model_used VARCHAR(100) DEFAULT 'gemini-4-hydrogen',
                                target_deck_ids VARCHAR(255),
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            )
                        """))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_card_add_user_id ON card_add_analysis (user_id)"))
                        conn.execute(db.text("""
                            CREATE TABLE IF NOT EXISTS tcgplayer_order (
                                id SERIAL PRIMARY KEY,
                                user_id INTEGER NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
                                order_number VARCHAR(120) NOT NULL,
                                parent_order_number VARCHAR(120),
                                package_fingerprint VARCHAR(64),
                                email_message_id VARCHAR(255),
                                order_date_str VARCHAR(100),
                                seller_summary VARCHAR(255),
                                source VARCHAR(50) DEFAULT 'manual_paste',
                                status VARCHAR(30) NOT NULL DEFAULT 'ordered',
                                target_binder_name VARCHAR(255) DEFAULT 'Acquired',
                                carrier VARCHAR(50),
                                tracking_number VARCHAR(120),
                                tracking_url VARCHAR(512),
                                total_price FLOAT,
                                total_quantity INTEGER NOT NULL DEFAULT 0,
                                unique_cards_count INTEGER NOT NULL DEFAULT 0,
                                items_json TEXT,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                shipped_at TIMESTAMP,
                                completed_at TIMESTAMP
                            )
                        """))
                        for col_name, col_type in [
                            ("parent_order_number", "VARCHAR(120)"),
                            ("package_fingerprint", "VARCHAR(64)"),
                            ("carrier", "VARCHAR(50)"),
                            ("tracking_number", "VARCHAR(120)"),
                            ("tracking_url", "VARCHAR(512)"),
                            ("total_price", "FLOAT"),
                            ("shipped_at", "TIMESTAMP"),
                        ]:
                            conn.execute(db.text(f"ALTER TABLE tcgplayer_order ADD COLUMN IF NOT EXISTS {col_name} {col_type}"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_user_id ON tcgplayer_order (user_id)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_status ON tcgplayer_order (status)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_number ON tcgplayer_order (order_number)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_fingerprint ON tcgplayer_order (package_fingerprint)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_tcg_order_parent ON tcgplayer_order (parent_order_number)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_vendor_price_watchlist_id ON vendor_price (watchlist_id)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_vendor_price_watchlist_vendor ON vendor_price (watchlist_id, vendor_name)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_watchlist_item_user_active ON watchlist_item (user_id, is_active)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS ix_microcenter_item_store_id ON microcenter_item (store_id)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_mc_history_item_recorded ON microcenter_history (item_id, recorded_at)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_activity_user_created ON activity_log (user_id, created_at)"))
                        conn.execute(db.text("CREATE INDEX IF NOT EXISTS idx_activity_action_created ON activity_log (action, created_at)"))

                        # One-time backfill of tactics_fingerprints for existing decks with tactics
                        try:
                            rows = conn.execute(db.text(
                                "SELECT id, tactics_json FROM deck_analysis "
                                "WHERE tactics_json IS NOT NULL AND tactics_fingerprints IS NULL"
                            )).fetchall()
                            for r_id, t_json in rows:
                                if t_json:
                                    try:
                                        t_data = json.loads(t_json) if isinstance(t_json, str) else t_json
                                        secs = t_data.get("sections", {}) if isinstance(t_data, dict) else {}
                                        if secs:
                                            fps = {sec: (s_val or {}).get("deck_fingerprint") for sec, s_val in secs.items()}
                                            conn.execute(
                                                db.text("UPDATE deck_analysis SET tactics_fingerprints = :fps WHERE id = :id"),
                                                {"fps": json.dumps(fps), "id": r_id}
                                            )
                                    except Exception:
                                        pass
                        except Exception as bf_err:
                            logger.debug(f"tactics_fingerprints backfill skipped: {bf_err}")

                        conn.commit()
                        logger.info("PostgreSQL migration check completed.")
                except Exception as pg_err:
                    logger.warning(f"PostgreSQL migration check skipped or timed out: {pg_err}")

            if not skip_ddl or app.config.get("TESTING"):
                # Bootstrap Initial Primary Admin
                admin_email = (app.config.get("ADMIN_EMAIL") or "jpmclaug@gmail.com").strip().lower()
                if admin_email:
                    allowed = AllowedEmail.get_by_email(admin_email)
                    if not allowed:
                        allowed = AllowedEmail(
                            email=admin_email,
                            notes="Primary System Administrator (Bootstrap)",
                            is_admin=True,
                            added_by="System Bootstrap",
                        )
                        db.session.add(allowed)
                        db.session.commit()
                    else:
                        if not allowed.is_admin:
                            allowed.is_admin = True
                            db.session.commit()

                    admin_user = User.query.filter(db.func.lower(User.email) == admin_email).first()
                    if not admin_user:
                        admin_user = User(
                            email=admin_email,
                            name="Primary Administrator",
                            is_admin=True,
                            is_active=True,
                        )
                        db.session.add(admin_user)
                        db.session.commit()
                    else:
                        if not admin_user.is_admin:
                            admin_user.is_admin = True
                            admin_user.is_active = True
                            db.session.commit()

                    # Assign any orphan cards to the primary administrator
                    if admin_user.id:
                        orphans = WatchlistItem.query.filter(WatchlistItem.user_id.is_(None)).all()
                        if orphans:
                            for card in orphans:
                                card.user_id = admin_user.id
                            db.session.commit()
                            logger.info(f"Assigned {len(orphans)} legacy watchlist items to admin ({admin_email}).")

                    # Ensure default AI model is one of the two supported models (gemini-4-hydrogen or gemini-3.5-flash-lite)
                    try:
                        current_model = SystemSetting.get_val("gemini_default_model")
                        if not current_model or current_model not in GEMINI_ALLOWED_MODEL_IDS:
                            SystemSetting.set_val("gemini_default_model", GEMINI_DEFAULT_MODEL)
                            logger.info(f"Migrated default AI model in SystemSetting to {GEMINI_DEFAULT_MODEL}.")
                    except Exception as model_mig_err:
                        logger.debug(f"Gemini default model migration check skipped: {model_mig_err}")

            if not skip_ddl:
                try:
                    SystemSetting.set_val("schema_migration_version", _SCHEMA_MIGRATION_VERSION)
                except Exception as ver_err:
                    logger.debug(f"Could not persist schema_migration_version: {ver_err}")

        except Exception as e:
            logger.warning(f"Database schema migration check skipped or completed with message: {e}")


def parse_bulk_card_names(raw_input: str) -> list[str]:
    """
    Parses a string of card names separated by semicolons (;) or newlines.
    Trims whitespace and quotes, filters empty lines, and deduplicates while preserving order.
    """
    if not raw_input:
        return []
    normalized = raw_input.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    raw_names = []
    for line in lines:
        if not line:
            continue
        parts = line.split(";")
        for part in parts:
            cleaned = part.strip().strip("\"'").strip()
            if cleaned:
                raw_names.append(cleaned)

    seen = set()
    unique_names = []
    for name in raw_names:
        lower = name.lower()
        if lower not in seen:
            seen.add(lower)
            unique_names.append(name)
    return unique_names


def create_app(test_config=None):
    """Application factory for Chimaera MTG Market Tracker."""
    app = Flask(__name__)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.config.from_object(Config)
    app.config.setdefault("SEND_FILE_MAX_AGE_DEFAULT", 31536000)
    app.config.setdefault("COMPRESS_BR_LEVEL", 2)
    app.config.setdefault(
        "COMPRESS_MIMETYPES",
        [
            "text/html",
            "text/css",
            "text/xml",
            "application/json",
            "application/javascript",
            "text/javascript",
            "application/manifest+json",
            "image/svg+xml",
        ],
    )
    if test_config:
        app.config.update(test_config)

    # SQLite StaticPool/NullPool does not accept QueuePool args (pool_size, max_overflow)
    if str(app.config.get("SQLALCHEMY_DATABASE_URI", "")).startswith("sqlite"):
        eng_opts = dict(app.config.get("SQLALCHEMY_ENGINE_OPTIONS") or {})
        eng_opts.pop("pool_size", None)
        eng_opts.pop("max_overflow", None)
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = eng_opts

    # Enable Gzip / Brotli HTTP response compression when available
    try:
        from flask_compress import Compress
        Compress(app)
    except ImportError:
        logger.debug("Flask-Compress not installed; skipping response compression.")

    # Initialize Database
    db.init_app(app)

    # Initialize Deal Engine and External Store Providers
    deal_engine = DealEngine(app=app)
    scryfall_provider = ScryfallProvider()
    mightymeeple_provider = MightyMeepleProvider()
    microcenter_provider = MicrocenterProvider(
        store_id=Config.MICROCENTER_STORE_ID,
        store_name=Config.MICROCENTER_STORE_NAME,
    )
    inventory_manager = InventoryManager(scryfall_provider=scryfall_provider)
    upgrade_engine = DualTierUpgradeEngine(scryfall_provider=scryfall_provider)
    edhrec_provider = EDHRECProvider()
    tcgplayer_lot_provider = TCGplayerLotProvider(scryfall_provider=scryfall_provider)
    tcgplayer_sealed_provider = TCGplayerSealedProvider()
    tcgplayer_seller_scanner = TCGplayerSellerScanner(
        lot_provider=tcgplayer_lot_provider,
        sealed_provider=tcgplayer_sealed_provider,
    )
    tag_buyout_optimizer = TagBuyoutOptimizer(
        lot_provider=tcgplayer_lot_provider,
        deal_engine=deal_engine,
        scryfall_provider=scryfall_provider,
    )
    card_add_evaluator = CardAddEvaluator(scryfall_provider=scryfall_provider, edhrec_provider=edhrec_provider)
    app.edhrec_provider = edhrec_provider
    app.tcgplayer_lot_provider = tcgplayer_lot_provider
    app.tcgplayer_sealed_provider = tcgplayer_sealed_provider
    app.tcgplayer_seller_scanner = tcgplayer_seller_scanner
    app.tag_buyout_optimizer = tag_buyout_optimizer
    app.upgrade_engine = upgrade_engine
    app.inventory_manager = inventory_manager
    app.card_add_evaluator = card_add_evaluator

    if app.config.get("TESTING") or app.config.get("RUN_DB_MIGRATIONS_ON_BOOT", True):
        with app.app_context():
            db.create_all()
            _migrate_db_schema(app)
            logger.info("Database initialized successfully.")
    else:
        logger.info("Skipping boot-time db.create_all() / schema migration (RUN_DB_MIGRATIONS_ON_BOOT=false).")

    @app.cli.command("init-db")
    def init_db_command():
        """Create tables and run schema migrations on demand."""
        with app.app_context():
            db.create_all()
            _migrate_db_schema(app)
            logger.info("On-demand init-db completed.")

    # ---------------------------------------------------------
    # Authentication & Activity Telemetry Helpers
    # ---------------------------------------------------------
    def get_client_ip(req=None) -> str:
        """Extracts client IP address respecting X-Forwarded-For if behind a proxy."""
        if req is None:
            try:
                req = request
            except Exception:
                return "127.0.0.1"
        if not req:
            return "127.0.0.1"
        forwarded = req.headers.get("X-Forwarded-For")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return req.remote_addr or "127.0.0.1"

    _activity_queue: queue.Queue = queue.Queue(maxsize=500)

    def _activity_flush_worker():
        """Background daemon flushing non-blocking PAGE_VIEW activity entries in micro-batches."""
        while True:
            batch = []
            try:
                first = _activity_queue.get(timeout=5.0)
                batch.append(first)
                # Brief coalesce window so bursts of PAGE_VIEW writes share a single commit
                time.sleep(0.25)
                while len(batch) < 50:
                    try:
                        batch.append(_activity_queue.get_nowait())
                    except queue.Empty:
                        break
            except queue.Empty:
                continue

            if not batch:
                continue
            try:
                with app.app_context():
                    for item in batch:
                        db.session.add(ActivityLog(**item))
                    db.session.commit()
            except Exception as flush_err:
                logger.debug(f"Background activity log flush failed: {flush_err}")
                try:
                    with app.app_context():
                        db.session.rollback()
                except Exception:
                    pass
            finally:
                try:
                    with app.app_context():
                        db.session.remove()
                except Exception:
                    pass

    if not app.config.get("TESTING"):
        threading.Thread(target=_activity_flush_worker, daemon=True, name="chimaera-activity-log").start()

    def log_activity(
        action: str,
        details: str | None = None,
        user: User | None = None,
        user_id: int | None = None,
        email: str | None = None,
        ip: str | None = None,
        endpoint: str | None = None,
    ) -> ActivityLog | None:
        """
        Records an activity or security event into the audit log.
        Offloads read-only PAGE_VIEW writes to a non-blocking queue in production.
        Fails safely without breaking core application flow.
        """
        try:
            if not ip:
                ip = get_client_ip()
            if not endpoint:
                try:
                    endpoint = request.path
                except Exception:
                    endpoint = None
            if not user and not user_id:
                try:
                    user = get_current_user()
                except Exception:
                    user = None

            final_user_id = user.id if user else user_id
            final_email = email or (user.email if user else None)

            if action == "PAGE_VIEW" and not app.config.get("TESTING"):
                try:
                    _activity_queue.put_nowait({
                        "user_id": final_user_id,
                        "user_email": final_email,
                        "ip_address": ip,
                        "action": action,
                        "endpoint": endpoint,
                        "details": details,
                        "created_at": utc_now(),
                    })
                except queue.Full:
                    pass
                return None

            entry = ActivityLog(
                user_id=final_user_id,
                user_email=final_email,
                ip_address=ip,
                action=action,
                endpoint=endpoint,
                details=details,
            )
            db.session.add(entry)
            db.session.commit()
            return entry
        except Exception as e:
            logger.warning(f"Activity logging skipped or failed: {e}")
            try:
                db.session.rollback()
            except Exception:
                pass
            return None

    _user_auth_cache: dict[int, tuple[float, _CachedUser]] = {}
    _user_auth_cache_lock = threading.Lock()
    _USER_AUTH_CACHE_TTL = 180.0

    def _invalidate_user_cache(user_id: int | None = None) -> None:
        with _user_auth_cache_lock:
            if user_id is None:
                _user_auth_cache.clear()
            else:
                _user_auth_cache.pop(user_id, None)

    def get_current_user(attached: bool = False):
        """Resolves the active user from session, using a short TTL scalar cache for read paths."""
        user_id = session.get("user_id")
        if not user_id:
            return None

        if attached:
            cur = getattr(g, "current_user", None)
            if cur is None or cur.id != user_id or not isinstance(cur, User):
                g.current_user = db.session.get(User, user_id)
            return g.current_user

        cur = getattr(g, "current_user", None)
        if cur is not None and cur.id == user_id:
            return cur

        use_cache = (
            not app.config.get("TESTING")
            or bool(app.config.get("ENABLE_USER_AUTH_CACHE_IN_TESTS", False))
        )
        if use_cache:
            now_mono = time.monotonic()
            with _user_auth_cache_lock:
                entry = _user_auth_cache.get(user_id)
                if entry and (now_mono - entry[0]) < _USER_AUTH_CACHE_TTL:
                    g.current_user = entry[1]
                    return g.current_user

            orm_user = db.session.get(User, user_id)
            if orm_user is None:
                g.current_user = None
                return None
            cached_user = _CachedUser.from_orm(orm_user)
            with _user_auth_cache_lock:
                _user_auth_cache[user_id] = (time.monotonic(), cached_user)
            g.current_user = cached_user
            return g.current_user

        g.current_user = db.session.get(User, user_id)
        return g.current_user

    def login_required(f):
        """Ensures user is authenticated and active."""
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = get_current_user()
            if not user or not user.is_active:
                _invalidate_user_cache(session.get("user_id"))
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Authentication required. Session expired or unauthorized."}), 401
                return redirect(url_for("login_page", next=request.full_path.rstrip("?")))
            return f(*args, **kwargs)
        return decorated_function

    def admin_required(f):
        """Ensures user has administrative clearance."""
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = get_current_user()
            if not user or not user.is_active:
                _invalidate_user_cache(session.get("user_id"))
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Authentication required."}), 401
                return redirect(url_for("login_page", next=request.full_path.rstrip("?")))
            if not user.is_admin:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "Administrative clearance required."}), 403
                flash("ACCESS RESTRICTED // Administrative clearance required for this protocol.", "error")
                return redirect(url_for("index"))
            return f(*args, **kwargs)
        return decorated_function

    @app.context_processor
    def inject_auth_context():
        """Injects current_user into all Jinja templates."""
        return {
            "current_user": get_current_user(),
        }

    @app.template_filter("eastern")
    def eastern_filter(dt_val, fmt="%Y-%m-%d %H:%M:%S EST"):
        """Formats datetime or ISO string in Eastern Standard/Daylight Time (EST/EDT)."""
        if not dt_val:
            return "--"
        try:
            import zoneinfo
            eastern_tz = zoneinfo.ZoneInfo("America/New_York")
        except Exception:
            eastern_tz = timezone(timedelta(hours=-5), name="EST")

        if isinstance(dt_val, str):
            try:
                dt_val = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
            except Exception:
                return dt_val

        if isinstance(dt_val, datetime):
            if dt_val.tzinfo is None:
                dt_val = dt_val.replace(tzinfo=timezone.utc)
            converted = dt_val.astimezone(eastern_tz)
            return converted.strftime(fmt)
        return str(dt_val)

    @app.template_filter("est")
    def est_filter(dt_val, fmt="%Y-%m-%d %H:%M:%S EST"):
        return eastern_filter(dt_val, fmt=fmt)

    @app.template_filter("scryfall_thumb")
    def scryfall_thumb_filter(url: str | None) -> str:
        """Converts a Scryfall /normal/ or /large/ card image URL into a lightweight /small/ thumbnail (~14KB) for mobile/compact lists."""
        if not url or not isinstance(url, str):
            return url or ""
        if "cards.scryfall.io/normal/" in url:
            return url.replace("cards.scryfall.io/normal/", "cards.scryfall.io/small/")
        if "cards.scryfall.io/large/" in url:
            return url.replace("cards.scryfall.io/large/", "cards.scryfall.io/small/")
        return url

    _static_mtime_cache: dict[str, int] = {}

    @app.url_defaults
    def add_static_cache_buster(endpoint, values):
        """Appends file modification timestamp (?v=...) to static file URLs for long-lived mobile caching."""
        if endpoint == "static":
            filename = values.get("filename")
            if filename and "v" not in values:
                mtime = _static_mtime_cache.get(filename)
                if mtime is None:
                    file_path = os.path.join(app.static_folder, filename)
                    try:
                        mtime = int(os.path.getmtime(file_path))
                    except OSError:
                        mtime = 0
                    if mtime:
                        _static_mtime_cache[filename] = mtime
                if mtime:
                    values["v"] = mtime

    @app.route("/sw.js")
    def service_worker():
        """Serves the PWA Service Worker from root scope with no-cache headers."""
        response = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return response

    # ---------------------------------------------------------
    # Safe API Error Handlers (Prevents raw HTML error pages on API endpoints)
    # ---------------------------------------------------------
    @app.errorhandler(413)
    def handle_request_entity_too_large(e):
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "The uploaded collection file is too large. Maximum allowed size is 32MB."}), 413
        return "<h1>413 Request Entity Too Large</h1>", 413

    @app.errorhandler(500)
    def handle_internal_server_error(e):
        logger.error(f"Internal server error on {request.path}: {e}", exc_info=True)
        try:
            db.session.rollback()
        except Exception:
            pass
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "Internal server error occurred while processing request."}), 500
        return e

    @app.errorhandler(Exception)
    def handle_unhandled_exception(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            if request.path.startswith("/api/") or request.is_json:
                return jsonify({"error": e.description or str(e)}), e.code
            return e
        logger.error(f"Unhandled exception on {request.path}: {e}", exc_info=True)
        try:
            db.session.rollback()
        except Exception:
            pass
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": f"An unexpected error occurred: {str(e)}"}), 500
        raise e

    # ---------------------------------------------------------
    # In-Process Background Scheduler (Optional / Monolithic Mode)
    # ---------------------------------------------------------
    enable_inprocess_sched = (
        str(app.config.get("ENABLE_INPROCESS_SCHEDULER", os.getenv("ENABLE_INPROCESS_SCHEDULER", "false"))).lower()
        in ("true", "1", "yes")
    )

    if enable_inprocess_sched and not app.config.get("TESTING"):
        if not os.environ.get("WERKZEUG_RUN_MAIN") or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
            def scheduled_price_poll():
                with app.app_context():
                    logger.info("Running scheduled MTG price check via in-process scheduler...")
                    deal_engine.poll_all_cards(notify=True)
                    if SystemSetting.get_bool("microcenter_poll_enabled", default=True):
                        try:
                            logger.info("Running scheduled MicroCenter Charlotte inventory sync...")
                            deal_engine.sync_microcenter(notify=True)
                        except Exception as e:
                            logger.error(f"Error syncing MicroCenter in scheduled poll: {e}")

            scheduler = BackgroundScheduler(daemon=True)
            with app.app_context():
                poll_hours = SystemSetting.get_float(
                    "poll_interval_hours",
                    default=app.config.get("POLL_INTERVAL_HOURS", 6.0),
                )
            scheduler.add_job(
                func=scheduled_price_poll,
                trigger="interval",
                hours=poll_hours,
                id="chimera_price_poll",
                replace_existing=True,
            )
            try:
                scheduler.start()
                logger.info(f"In-process scheduler started (polling every {poll_hours} hours).")
            except Exception as e:
                logger.warning(f"Could not start in-process scheduler: {e}")

    # ---------------------------------------------------------
    # Authentication & OAuth Routes
    # ---------------------------------------------------------
    @app.route("/login")
    def login_page():
        """Renders sign-in portal."""
        user = get_current_user()
        if user and user.is_active:
            return redirect(url_for("index"))
        next_url = request.args.get("next", "/")
        google_configured = bool(app.config.get("GOOGLE_CLIENT_ID"))
        return render_template(
            "login.html",
            next_url=next_url,
            google_configured=google_configured,
            is_testing=bool(app.config.get("TESTING")),
        )

    def _get_session_drive_token() -> Optional[str]:
        """Returns a valid server-side Google Drive OAuth token from the user's session if not expired."""
        tok = session.get("gdrive_oauth_access_token")
        exp = session.get("gdrive_oauth_expires_at", 0)
        if tok and time.time() < float(exp or 0):
            return str(tok)
        session.pop("gdrive_oauth_access_token", None)
        session.pop("gdrive_oauth_expires_at", None)
        return None

    def _clear_session_drive_token() -> None:
        session.pop("gdrive_oauth_access_token", None)
        session.pop("gdrive_oauth_expires_at", None)

    @app.route("/auth/google")
    def google_auth():
        """Initiates Google OAuth 2.0 Authorization Code flow."""
        client_id = app.config.get("GOOGLE_CLIENT_ID")
        if not client_id:
            flash("Google OAuth client ID not configured on server.", "error")
            return redirect(url_for("login_page"))

        state = secrets.token_urlsafe(32)
        session["oauth_state"] = state
        session["oauth_next"] = request.args.get("next", "/")

        base_url = app.config.get("APP_BASE_URL")
        if base_url:
            redirect_uri = f"{base_url}/auth/google/callback"
        else:
            forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            is_https = forwarded_proto == "https" or request.is_secure
            scheme = "https" if is_https else "http"
            redirect_uri = url_for("google_auth_callback", _external=True, _scheme=scheme)

        session["oauth_redirect_uri"] = redirect_uri

        google_auth_endpoint = "https://accounts.google.com/o/oauth2/v2/auth"
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
        req = requests.Request("GET", google_auth_endpoint, params=params).prepare()
        return redirect(req.url)

    @app.route("/auth/google-drive")
    @login_required
    def google_drive_auth():
        """Initiates server-side Google OAuth flow with drive.readonly scope for Brave/mobile Drive browsing."""
        client_id = app.config.get("GOOGLE_CLIENT_ID")
        client_secret = app.config.get("GOOGLE_CLIENT_SECRET")
        if not client_id or not client_secret:
            flash("Google OAuth is not configured on the server for in-app Drive browsing.", "error")
            return redirect(url_for("inventory_view"))

        user = get_current_user()
        state = secrets.token_urlsafe(32)
        session["oauth_state"] = state
        session["oauth_purpose"] = "drive_browse"
        session["oauth_next"] = url_for("inventory_view", drive_browse="1")

        base_url = app.config.get("APP_BASE_URL")
        if base_url:
            redirect_uri = f"{base_url}/auth/google/callback"
        else:
            forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            is_https = forwarded_proto == "https" or request.is_secure
            scheme = "https" if is_https else "http"
            redirect_uri = url_for("google_auth_callback", _external=True, _scheme=scheme)

        session["oauth_redirect_uri"] = redirect_uri

        google_auth_endpoint = "https://accounts.google.com/o/oauth2/v2/auth"
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "https://www.googleapis.com/auth/drive.readonly",
            "state": state,
            "include_granted_scopes": "true",
            "prompt": "consent",
        }
        if user and user.email:
            params["login_hint"] = user.email
        req = requests.Request("GET", google_auth_endpoint, params=params).prepare()
        return redirect(req.url)

    @app.route("/auth/google/callback")
    def google_auth_callback():
        """Handles Google OAuth authorization code exchange and whitelist verification."""
        state_received = request.args.get("state")
        state_expected = session.pop("oauth_state", None)
        oauth_purpose = session.pop("oauth_purpose", "login")
        next_url = session.pop("oauth_next", "/")
        redirect_uri = session.pop("oauth_redirect_uri", None)

        if oauth_purpose == "drive_browse":
            if not state_received or not state_expected or state_received != state_expected:
                flash("SECURITY ALERT // Invalid OAuth state token. Please retry Google Drive connection.", "error")
                return redirect(url_for("inventory_view"))

            code = request.args.get("code")
            if not code:
                flash("Google Drive access cancelled.", "error")
                return redirect(url_for("inventory_view"))

            user = get_current_user()
            if not user:
                return redirect(url_for("login_page", next=url_for("inventory_view")))

            client_id = app.config.get("GOOGLE_CLIENT_ID")
            client_secret = app.config.get("GOOGLE_CLIENT_SECRET")
            if not redirect_uri:
                base_url = app.config.get("APP_BASE_URL")
                if base_url:
                    redirect_uri = f"{base_url}/auth/google/callback"
                else:
                    forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
                    is_https = forwarded_proto == "https" or request.is_secure
                    scheme = "https" if is_https else "http"
                    redirect_uri = url_for("google_auth_callback", _external=True, _scheme=scheme)

            try:
                token_resp = requests.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "code": code,
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code",
                    },
                    timeout=10,
                )
                if token_resp.status_code != 200:
                    logger.error(f"Google Drive OAuth token exchange failed: {token_resp.text}")
                    flash("Failed to connect Google Drive. Please try again or paste a Drive link.", "error")
                    return redirect(url_for("inventory_view"))

                tokens = token_resp.json()
                access_token = tokens.get("access_token")
                if not access_token:
                    flash("Failed to connect Google Drive. Please try again or paste a Drive link.", "error")
                    return redirect(url_for("inventory_view"))

                expires_in = int(tokens.get("expires_in") or 3500)
                session["gdrive_oauth_access_token"] = access_token
                session["gdrive_oauth_expires_at"] = int(time.time()) + max(60, expires_in - 60)
                log_activity("DRIVE_OAUTH_CONNECTED", details="Connected in-app Google Drive browser", user=user)
                return redirect(next_url or url_for("inventory_view", drive_browse="1"))
            except Exception as e:
                logger.error(f"Google Drive OAuth callback error: {e}")
                flash("Failed to connect Google Drive. Please try again or paste a Drive link.", "error")
                return redirect(url_for("inventory_view"))

        if not state_received or not state_expected or state_received != state_expected:
            log_activity("LOGIN_FAILED", details="Access Denied: Invalid OAuth state token")
            flash("SECURITY ALERT // Invalid OAuth state token. Please retry.", "error")
            return redirect(url_for("login_page"))

        code = request.args.get("code")
        if not code:
            log_activity("LOGIN_FAILED", details="Access Denied: Google OAuth cancelled or denied")
            flash("Google authorization denied or cancelled.", "error")
            return redirect(url_for("login_page"))

        client_id = app.config.get("GOOGLE_CLIENT_ID")
        client_secret = app.config.get("GOOGLE_CLIENT_SECRET")

        if not redirect_uri:
            base_url = app.config.get("APP_BASE_URL")
            if base_url:
                redirect_uri = f"{base_url}/auth/google/callback"
            else:
                forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
                is_https = forwarded_proto == "https" or request.is_secure
                scheme = "https" if is_https else "http"
                redirect_uri = url_for("google_auth_callback", _external=True, _scheme=scheme)

        # Exchange authorization code for tokens
        token_endpoint = "https://oauth2.googleapis.com/token"
        token_data = {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }

        try:
            token_resp = requests.post(token_endpoint, data=token_data, timeout=10)
            if token_resp.status_code != 200:
                logger.error(f"Google token exchange failed: {token_resp.text}")
                log_activity("LOGIN_FAILED", details="Access Denied: Google token exchange failure")
                flash("Failed to authenticate with Google.", "error")
                return redirect(url_for("login_page"))

            tokens = token_resp.json()
            access_token = tokens.get("access_token")

            # Retrieve Google User Profile
            userinfo_resp = requests.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=10,
            )
            if userinfo_resp.status_code != 200:
                log_activity("LOGIN_FAILED", details="Access Denied: Google profile retrieval failure")
                flash("Failed to retrieve Google profile telemetry.", "error")
                return redirect(url_for("login_page"))

            profile = userinfo_resp.json()
            email = (profile.get("email") or "").strip().lower()
            if not email:
                log_activity("LOGIN_FAILED", details="Access Denied: No email in Google account profile")
                flash("No email provided in Google account telemetry.", "error")
                return redirect(url_for("login_page"))

            # Whitelist Verification Check
            primary_admin = (app.config.get("ADMIN_EMAIL") or "jpmclaug@gmail.com").strip().lower()
            allowed_entry = AllowedEmail.get_by_email(email)
            is_primary = (email == primary_admin)

            if not allowed_entry and not is_primary:
                logger.warning(f"Unauthorized login attempt by unwhitelisted account: {email}")
                log_activity(
                    "LOGIN_FAILED",
                    details=f"Access Denied: '{email}' is not on authorized whitelist",
                    email=email,
                )
                return redirect(url_for("access_denied", email=email))

            # Auto-seed primary admin into allowed whitelist if not present
            if is_primary and not allowed_entry:
                allowed_entry = AllowedEmail(
                    email=email,
                    notes="Primary System Administrator",
                    is_admin=True,
                    added_by="System Bootstrap",
                )
                db.session.add(allowed_entry)
                db.session.commit()

            # Find or register User record
            user = User.query.filter(db.func.lower(User.email) == email).first()
            if not user:
                user = User(
                    email=email,
                    name=profile.get("name") or email.split("@")[0],
                    picture=profile.get("picture"),
                    is_admin=bool(is_primary or (allowed_entry and allowed_entry.is_admin)),
                    is_active=True,
                    last_login=datetime.now(timezone.utc),
                )
                db.session.add(user)
                db.session.commit()
            else:
                user.name = profile.get("name") or user.name
                user.picture = profile.get("picture") or user.picture
                user.is_admin = bool(is_primary or (allowed_entry and allowed_entry.is_admin))
                user.last_login = datetime.now(timezone.utc)
                db.session.commit()
            _invalidate_user_cache(user.id)

            if not user.is_active:
                logger.warning(f"Login attempt by suspended user account: {email}")
                log_activity(
                    "LOGIN_FAILED",
                    details="Access Denied: Account is suspended",
                    user=user,
                    user_id=user.id,
                    email=email,
                )
                return redirect(url_for("access_denied", email=email, suspended="1"))

            # Establish Session
            session.permanent = True
            session["user_id"] = user.id
            session["user_email"] = user.email
            session["is_admin"] = user.is_admin

            log_activity("LOGIN_SUCCESS", details=f"Authenticated via Google OAuth ({user.email})", user=user)
            flash(f"OPERATIONAL // Welcome aboard, {user.name}.", "success")
            return redirect(next_url or url_for("index"))

        except Exception as e:
            logger.error(f"OAuth Callback error: {e}")
            log_activity("LOGIN_FAILED", details=f"Access Denied: OAuth error ({e})")
            flash("Communication failure during authentication handshake.", "error")
            return redirect(url_for("login_page"))

    @app.route("/auth/dev-login", methods=["POST"])
    def dev_login():
        """Development & test mode login route."""
        if not app.config.get("TESTING") and app.config.get("GOOGLE_CLIENT_ID"):
            log_activity("LOGIN_FAILED", details="Access Denied: Direct dev login disabled in production")
            return jsonify({"error": "Direct dev login disabled in production."}), 403

        data = request.get_json(silent=True) or request.form or {}
        email = (data.get("email") or "").strip().lower()
        if not email:
            log_activity("LOGIN_FAILED", details="Access Denied: Email required in dev login")
            return jsonify({"error": "Email required."}), 400

        primary_admin = (app.config.get("ADMIN_EMAIL") or "jpmclaug@gmail.com").strip().lower()
        allowed_entry = AllowedEmail.get_by_email(email)
        is_primary = (email == primary_admin)

        if not allowed_entry and not is_primary:
            log_activity(
                "LOGIN_FAILED",
                details=f"Access Denied: '{email}' is not on authorized whitelist",
                email=email,
            )
            return redirect(url_for("access_denied", email=email)) if not request.is_json else (jsonify({"error": "Email not whitelisted."}), 403)

        user = User.query.filter(db.func.lower(User.email) == email).first()
        if not user:
            user = User(
                email=email,
                name=email.split("@")[0].capitalize(),
                is_admin=bool(is_primary or (allowed_entry and allowed_entry.is_admin)),
                is_active=True,
                last_login=datetime.now(timezone.utc),
            )
            db.session.add(user)
            db.session.commit()
        else:
            user.last_login = datetime.now(timezone.utc)
            user.is_admin = bool(is_primary or (allowed_entry and allowed_entry.is_admin))
            db.session.commit()
        _invalidate_user_cache(user.id)

        if not user.is_active:
            log_activity(
                "LOGIN_FAILED",
                details="Access Denied: Account is suspended",
                user=user,
                user_id=user.id,
                email=email,
            )
            return redirect(url_for("access_denied", email=email, suspended="1")) if not request.is_json else (jsonify({"error": "Account suspended."}), 403)

        session.permanent = True
        session["user_id"] = user.id
        session["user_email"] = user.email
        session["is_admin"] = user.is_admin

        log_activity("LOGIN_SUCCESS", details=f"Authenticated via Dev Login ({user.email})", user=user)

        if request.is_json:
            return jsonify({"message": f"Authenticated as {user.email}", "user": user.to_dict()})
        return redirect(request.args.get("next") or url_for("index"))

    @app.route("/logout")
    def logout():
        """Clears user session and terminates tactical access."""
        current = get_current_user()
        if current:
            log_activity("LOGOUT", details=f"Session terminated for {current.email}", user=current)
            _invalidate_user_cache(current.id)
        session.clear()
        flash("SYSTEM LOGOUT // Tactical session terminated.", "info")
        return redirect(url_for("login_page"))

    @app.route("/access-denied")
    def access_denied():
        """Renders tactical access restriction notice."""
        attempted_email = request.args.get("email", "")
        suspended = bool(request.args.get("suspended"))
        admin_contact = app.config.get("ADMIN_EMAIL", "jpmclaug@gmail.com")
        return render_template(
            "access_denied.html",
            attempted_email=attempted_email,
            suspended=suspended,
            admin_contact=admin_contact,
        )

    # ---------------------------------------------------------
    # Admin Management Console Routes
    # ---------------------------------------------------------
    @app.route("/admin")
    @admin_required
    def admin_dashboard():
        """Administrative console for authorized user and whitelist management, security telemetry, and card surveillance."""
        current_admin = get_current_user()
        allowed_emails = AllowedEmail.query.order_by(AllowedEmail.created_at.desc()).all()
        users = User.query.order_by(User.created_at.desc()).all()
        all_cards = (
            WatchlistItem.query.options(db.joinedload(WatchlistItem.user))
            .filter_by(is_active=True)
            .order_by(WatchlistItem.created_at.desc())
            .all()
        )
        failed_logins = (
            ActivityLog.query.filter_by(action="LOGIN_FAILED")
            .order_by(ActivityLog.created_at.desc())
            .limit(100)
            .all()
        )
        recent_activities = (
            ActivityLog.query.order_by(ActivityLog.created_at.desc())
            .limit(50)
            .all()
        )

        # Pre-aggregate per-user card counts and activity telemetry in 2 GROUP BY queries (zero N+1)
        card_counts_by_user = Counter(c.user_id for c in all_cards if c.user_id)
        since_week = utc_now() - timedelta(days=7)
        week_usage_rows = (
            db.session.query(ActivityLog.user_id, db.func.count(ActivityLog.id))
            .filter(ActivityLog.user_id.isnot(None), ActivityLog.created_at >= since_week)
            .group_by(ActivityLog.user_id)
            .all()
        )
        week_usage_map = {uid: int(cnt or 0) for uid, cnt in week_usage_rows}
        last_active_rows = (
            db.session.query(ActivityLog.user_id, db.func.max(ActivityLog.created_at))
            .filter(ActivityLog.user_id.isnot(None))
            .group_by(ActivityLog.user_id)
            .all()
        )
        last_active_map = {uid: ts for uid, ts in last_active_rows}
        user_stats = {
            u.id: {
                "card_count": card_counts_by_user.get(u.id, 0),
                "usage_past_week": week_usage_map.get(u.id, 0),
                "last_active": last_active_map.get(u.id) or u.last_login,
            }
            for u in users
        }

        log_activity("PAGE_VIEW", details="Accessed Command Clearance Admin Console", user=current_admin)
        return render_template(
            "admin.html",
            allowed_emails=allowed_emails,
            users=users,
            user_stats=user_stats,
            all_cards=all_cards,
            failed_logins=failed_logins,
            recent_activities=recent_activities,
            total_tracked_cards=len(all_cards),
            active_tab="admin",
        )

    @app.route("/api/admin/whitelist/add", methods=["POST"])
    @admin_required
    def admin_add_whitelist():
        """Authorizes a new Gmail address to access Chimaera."""
        current_admin = get_current_user()
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        notes = (data.get("notes") or "").strip()
        is_admin_grant = bool(data.get("is_admin", False))

        if not email or "@" not in email:
            return jsonify({"error": "A valid email address is required."}), 400

        existing = AllowedEmail.get_by_email(email)
        if existing:
            return jsonify({"error": f"'{email}' is already on the authorized access whitelist."}), 409

        new_allowed = AllowedEmail(
            email=email,
            notes=notes,
            is_admin=is_admin_grant,
            added_by=current_admin.email if current_admin else "Admin",
        )
        db.session.add(new_allowed)

        # If user account already exists, synchronize role
        existing_user = User.query.filter(db.func.lower(User.email) == email).first()
        if existing_user:
            existing_user.is_admin = is_admin_grant
            existing_user.is_active = True

        db.session.commit()
        if existing_user:
            _invalidate_user_cache(existing_user.id)
        log_activity("ADMIN_ACTION", details=f"Authorized whitelist email: '{email}' (Admin: {is_admin_grant})", user=current_admin)
        return jsonify({
            "message": f"Authorized '{email}' for Chimaera access.",
            "allowed": new_allowed.to_dict(),
        }), 201

    @app.route("/api/admin/whitelist/delete/<int:item_id>", methods=["POST", "DELETE"])
    @admin_required
    def admin_delete_whitelist(item_id):
        """Revokes access authorization for an email."""
        current_admin = get_current_user()
        entry = db.session.get(AllowedEmail, item_id)
        if not entry:
            return jsonify({"error": "Whitelist record not found."}), 404

        if current_admin and entry.email.lower() == current_admin.email.lower():
            return jsonify({"error": "Action rejected: You cannot revoke your own access clearance."}), 400

        primary_admin = (app.config.get("ADMIN_EMAIL") or "jpmclaug@gmail.com").strip().lower()
        if entry.email.lower() == primary_admin:
            return jsonify({"error": "Action rejected: Primary system administrator cannot be revoked."}), 400

        revoked_email = entry.email
        db.session.delete(entry)

        # Also revoke admin status on User record if exists
        u = User.query.filter(db.func.lower(User.email) == revoked_email.lower()).first()
        if u:
            u.is_admin = False

        db.session.commit()
        if u:
            _invalidate_user_cache(u.id)
        log_activity("ADMIN_ACTION", details=f"Revoked access clearance for '{revoked_email}'", user=current_admin)
        return jsonify({"message": f"Revoked authorization for '{revoked_email}'."})

    @app.route("/api/admin/whitelist/toggle-admin/<int:item_id>", methods=["POST"])
    @admin_required
    def admin_toggle_whitelist_admin(item_id):
        """Toggles administrator clearance for an authorized email."""
        current_admin = get_current_user()
        entry = db.session.get(AllowedEmail, item_id)
        if not entry:
            return jsonify({"error": "Whitelist record not found."}), 404

        if current_admin and entry.email.lower() == current_admin.email.lower():
            return jsonify({"error": "Action rejected: You cannot demote your own active admin clearance."}), 400

        entry.is_admin = not entry.is_admin

        u = User.query.filter(db.func.lower(User.email) == entry.email.lower()).first()
        if u:
            u.is_admin = entry.is_admin

        db.session.commit()
        if u:
            _invalidate_user_cache(u.id)
        status_label = "ADMINISTRATOR" if entry.is_admin else "OPERATOR"
        log_activity("ADMIN_ACTION", details=f"Updated clearance for '{entry.email}' to {status_label}", user=current_admin)
        return jsonify({
            "message": f"Updated clearance for '{entry.email}' to {status_label}.",
            "is_admin": entry.is_admin,
            "allowed": entry.to_dict(),
        })

    @app.route("/api/admin/users/toggle-status/<int:user_id>", methods=["POST"])
    @admin_required
    def admin_toggle_user_status(user_id):
        """Suspends or activates an existing registered user."""
        current_admin = get_current_user()
        target_user = db.session.get(User, user_id)
        if not target_user:
            return jsonify({"error": "User record not found."}), 404

        if current_admin and target_user.id == current_admin.id:
            return jsonify({"error": "Action rejected: You cannot suspend your own account."}), 400

        target_user.is_active = not target_user.is_active
        db.session.commit()
        _invalidate_user_cache(target_user.id)

        status_label = "ACTIVE" if target_user.is_active else "SUSPENDED"
        log_activity("ADMIN_ACTION", details=f"Updated user status for '{target_user.email}' to {status_label}", user=current_admin)
        return jsonify({
            "message": f"User '{target_user.email}' is now {status_label}.",
            "is_active": target_user.is_active,
            "user": target_user.to_dict(),
        })

    @app.route("/api/admin/cards", methods=["GET"])
    @admin_required
    def admin_get_all_cards():
        """Returns JSON list of all watchlist targets across all users."""
        user_id_filter = request.args.get("user_id")
        include_inactive = (request.args.get("include_inactive") or "").strip().lower() in ("1", "true", "yes")
        query = WatchlistItem.query.options(db.joinedload(WatchlistItem.user)).order_by(WatchlistItem.created_at.desc())
        if not include_inactive:
            query = query.filter_by(is_active=True)
        if user_id_filter:
            try:
                query = query.filter_by(user_id=int(user_id_filter))
            except ValueError:
                pass
        items = query.all()
        # Batch-enrich binder ownership per user to avoid N full-inventory SQL scans in item.to_dict()
        items_by_user: dict[int, list[WatchlistItem]] = defaultdict(list)
        for item in items:
            if item.user_id:
                items_by_user[item.user_id].append(item)
            else:
                item.in_binder = False
                item.binder_count = 0
                item.binder_names = []
        for uid, u_items in items_by_user.items():
            enrich_watchlist_items_with_binder_status(u_items, uid)
        return jsonify({
            "total": len(items),
            "cards": [
                {
                    **item.to_dict(),
                    "owner_name": item.user.name or item.user.email.split("@")[0] if item.user else "Unassigned",
                    "owner_email": item.user.email if item.user else "unassigned",
                    "owner_picture": item.user.picture if item.user else None,
                }
                for item in items
            ]
        })

    # ---------------------------------------------------------
    # Core User-Scoped View Routes
    # ---------------------------------------------------------
    @app.route("/system-overview")
    @app.route("/field-manual")
    def system_overview():
        """Tactical Field Manual & Comprehensive System Overview view."""
        user = get_current_user()
        if user:
            log_activity("PAGE_VIEW", details="Accessed Tactical Field Manual & System Overview", user=user)
        return render_template(
            "system_overview.html",
            active_tab="system_overview",
        )

    @app.route("/settings")
    @app.route("/system/settings")
    @login_required
    def settings_page():
        """Unified Settings Hub consolidating surveillance, discord, ebay and IMAP configurations."""
        user = get_current_user()
        if user:
            log_activity("PAGE_VIEW", details="Accessed Unified Settings Hub", user=user)
        return render_template(
            "settings.html",
            active_tab="settings",
        )

    @app.route("/healthz")
    def healthz():
        """DB-free liveness probe for Cloud Run and uptime monitors."""
        return jsonify({"status": "ok"}), 200

    # ---------------------------------------------------------
    # PWA & Mobile Web App Asset Routes
    # ---------------------------------------------------------
    @app.route("/manifest.json")
    def manifest():
        """Serves the Web App Manifest for mobile installation."""
        return send_from_directory(
            os.path.join(app.root_path, "static"),
            "manifest.json",
            mimetype="application/manifest+json",
            max_age=3600,
        )

    @app.route("/favicon.ico")
    def favicon():
        """Serves favicon.ico from static/img."""
        return send_from_directory(
            os.path.join(app.root_path, "static", "img"),
            "favicon.ico",
            mimetype="image/vnd.microsoft.icon",
            max_age=3600,
        )

    @app.route("/apple-touch-icon.png")
    @app.route("/apple-touch-icon-precomposed.png")
    def apple_touch_icon():
        """Serves Apple Touch Icon for iOS home screen installation."""
        return send_from_directory(
            os.path.join(app.root_path, "static", "img"),
            "apple-touch-icon.png",
            mimetype="image/png",
            max_age=3600,
        )

    def enrich_watchlist_items_with_binder_status(watchlist_items, user_id):
        """Batch enriches WatchlistItem models with physical collection binder ownership telemetry."""
        if not watchlist_items or not user_id:
            return watchlist_items

        try:
            owned_map, binder_names_map = inventory_manager.get_owned_maps(user_id)
            if not owned_map:
                for item in watchlist_items:
                    item.in_binder = False
                    item.binder_count = 0
                    item.binder_names = []
            else:
                for item in watchlist_items:
                    item_keys = get_card_match_keys(item.name)
                    count = max([owned_map.get(k, 0) for k in item_keys] or [0])
                    binders = set()
                    for k in item_keys:
                        if k in binder_names_map:
                            binders.update(binder_names_map[k])

                    item.in_binder = (count > 0)
                    item.binder_count = count
                    item.binder_names = sorted(list(binders))
        except Exception as e:
            logger.warning(f"Error enriching watchlist items with binder status: {e}")
            for item in watchlist_items:
                item.in_binder = False
                item.binder_count = 0
                item.binder_names = []

        # In-Person metadata enrichment (type_line, colors, color_identity, mana_cost, cmc)
        # Skip sealed products so they never trigger infinite Scryfall /cards/collection calls.
        try:
            missing_meta = [
                item for item in watchlist_items
                if getattr(item, "is_active", True) and not item.is_sealed and (not item.type_line or item.color_identity is None)
            ]
            if missing_meta:
                names_to_fetch = list({item.name for item in missing_meta if item.name})
                found_map = {}
                collection_ok = False
                if names_to_fetch:
                    try:
                        found_map, _ = scryfall_provider.get_cards_collection(names_to_fetch, fallback_named=False)
                        collection_ok = True
                    except Exception as ex:
                        logger.debug(f"Watchlist metadata collection enrichment skipped: {ex}")

                updated_any = False
                for item in missing_meta:
                    meta = found_map.get(item.name.lower()) if found_map else None
                    if not meta:
                        meta = ScryfallProvider._card_cache.get(item.name.lower())
                    if meta:
                        item.type_line = meta.get("type_line") or item.type_line
                        if meta.get("color_identity") is not None:
                            cid = meta["color_identity"]
                            item.color_identity = ",".join(cid) if isinstance(cid, list) else str(cid)
                        if meta.get("colors") is not None:
                            c = meta["colors"]
                            item.colors = ",".join(c) if isinstance(c, list) else str(c)
                        item.mana_cost = meta.get("mana_cost") or item.mana_cost
                        if meta.get("cmc") is not None:
                            item.cmc = meta.get("cmc")
                        updated_any = True
                    elif collection_ok:
                        # Mark unresolvable card names so they don't re-query Scryfall on every GET
                        if item.color_identity is None:
                            item.color_identity = ""
                        if not item.type_line:
                            item.type_line = "Unknown"
                        updated_any = True
                if updated_any:
                    try:
                        db.session.commit()
                    except Exception as commit_err:
                        db.session.rollback()
                        logger.debug(f"Commit of watchlist metadata failed: {commit_err}")
        except Exception as meta_err:
            logger.debug(f"Error enriching in-person card metadata: {meta_err}")

        return watchlist_items

    def _serialize_watchlist_view_item(item):
        data = item.to_dict(include_vendor_details=True)
        best = item.best_vendor
        data["best_vendor_obj"] = best.to_dict() if best else None
        mm_vp = item.mm_vendor_price
        ck_vp = item.ck_vendor_price
        scg_vp = item.scg_vendor_price
        csi_vp = item.csi_vendor_price
        gsg_vp = item.gsg_vendor_price
        tof_vp = item.tof_vendor_price
        mp_vp = item.mp_vendor_price
        data["mm_stock_price"] = mm_vp.price if mm_vp else None
        data["ck_stock_price"] = ck_vp.price if ck_vp else None
        data["scg_stock_price"] = scg_vp.price if scg_vp else None
        data["csi_stock_price"] = csi_vp.price if csi_vp else None
        data["gsg_stock_price"] = gsg_vp.price if gsg_vp else None
        data["tof_stock_price"] = tof_vp.price if tof_vp else None
        data["mp_stock_price"] = mp_vp.price if mp_vp else None
        return data

    @app.route("/")
    @login_required
    def index():
        """Wishlist Dashboard view scoped to the authenticated user."""
        user = get_current_user()
        items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).order_by(WatchlistItem.created_at.desc()).all()
        inactive_items = (
            WatchlistItem.query.filter_by(user_id=user.id, is_active=False)
            .order_by(WatchlistItem.inactivated_at.desc(), WatchlistItem.created_at.desc())
            .all()
        )
        enrich_watchlist_items_with_binder_status(items + inactive_items, user.id)

        # Calculate summary KPIs
        total_items = len(items)
        deals_count = sum(1 for item in items if item.is_deal)
        total_target_value = sum(item.target_price for item in items if item.target_price)

        # Total lowest market value
        lowest_market_sum = sum(
            item.lowest_in_stock_price for item in items if item.lowest_in_stock_price is not None
        )

        # Unique active tags
        user_tags = sorted(list({item.tag.strip() for item in items if item.tag and item.tag.strip()}))
        last_poll_time = SystemSetting.get_val("last_poll_time")
        recent_poll_times = SystemSetting.get_recent_successful_runs("registry", limit=3)
        watchlist_items_json = [_serialize_watchlist_view_item(item) for item in items]
        inactive_items_json = [_serialize_watchlist_view_item(item) for item in inactive_items]
        log_activity("PAGE_VIEW", details="Accessed Registry Dashboard", user=user)

        return render_template(
            "index.html",
            items=items,
            watchlist_items_json=watchlist_items_json,
            inactive_items=inactive_items,
            inactive_count=len(inactive_items),
            inactive_items_json=inactive_items_json,
            total_items=total_items,
            deals_count=deals_count,
            total_target_value=total_target_value,
            lowest_market_sum=lowest_market_sum,
            user_tags=user_tags,
            last_poll_time=last_poll_time,
            recent_poll_times=recent_poll_times,
            active_tab="wishlist",
        )

    @app.route("/deals")
    @login_required
    def deals():
        """Dedicated Active Deals view scoped to the authenticated user."""
        from providers.sealed_trust import get_blocked_shops, get_trusted_shops

        user = get_current_user()
        all_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).order_by(WatchlistItem.created_at.desc()).all()
        enrich_watchlist_items_with_binder_status(all_items, user.id)
        deal_items = [item for item in all_items if item.is_deal]

        # Build sealed multi-retailer summary rows (deals & near-target unverified Shop offers first)
        sealed_rows = []
        for item in all_items:
            if not item.is_sealed:
                continue
            tcg_vp = item.get_vendor_price("TCGplayer")
            ck_vp = item.get_vendor_price("Card Kingdom")
            scg_vp = item.get_vendor_price("Star City Games")
            csi_vp = item.get_vendor_price("CoolStuffInc")
            gsg_vp = item.get_vendor_price("Get Some Game")
            mp_vp = item.get_vendor_price("ManaPool")
            shop_trusted_vp = next((v for v in item.vendor_prices if v.vendor_name.startswith("Shop · ")), None)
            shop_unverified_vp = next(
                (v for v in item.vendor_prices if v.vendor_name.startswith("Shop (unverified) · ")),
                None,
            )
            tgt = item.target_price or 0.0
            unv_under_target = bool(
                shop_unverified_vp and shop_unverified_vp.price > 0 and tgt > 0 and shop_unverified_vp.price <= tgt
            )
            sealed_rows.append({
                "item": item,
                "tcg": tcg_vp,
                "ck": ck_vp,
                "scg": scg_vp,
                "csi": csi_vp,
                "gsg": gsg_vp,
                "mp": mp_vp,
                "shop_trusted": shop_trusted_vp,
                "shop_unverified": shop_unverified_vp,
                "is_deal": item.is_deal,
                "unverified_under_target": unv_under_target,
            })

        def _sealed_sort_key(r):
            if r["is_deal"]:
                return (0, -(r["item"].savings_percent or 0.0), (r["item"].name or "").lower())
            if r["unverified_under_target"]:
                return (1, r["shop_unverified"].price - (r["item"].target_price or 0.0), (r["item"].name or "").lower())
            return (2, 0.0, (r["item"].name or "").lower())

        sealed_rows.sort(key=_sealed_sort_key)
        sealed_opportunities_count = sum(1 for r in sealed_rows if r["is_deal"] or r["unverified_under_target"])

        total_savings = sum(item.savings_amount for item in deal_items)
        user_tags = sorted(list({item.tag.strip() for item in all_items if item.tag and item.tag.strip()}))
        tag_single_counts = {}
        untagged_single_count = 0
        for _it in all_items:
            if _it.is_sealed:
                continue
            _t = (_it.tag or "").strip()
            if _t:
                tag_single_counts[_t] = tag_single_counts.get(_t, 0) + 1
            else:
                untagged_single_count += 1
        watchlist_dropdown_items = sorted(all_items, key=lambda x: (x.name or "").lower())
        watchlist_flavor_names = {}
        for _witem in watchlist_dropdown_items:
            if _witem.scryfall_id:
                _cached_sf = ScryfallProvider._id_cache.get(_witem.scryfall_id)
                if isinstance(_cached_sf, dict) and _cached_sf.get("flavor_name"):
                    watchlist_flavor_names[_witem.id] = _cached_sf.get("flavor_name")
        deals_items_json = [_serialize_watchlist_view_item(item) for item in deal_items]
        saved_tcg_sellers = [
            s.to_dict()
            for s in SavedTcgSeller.query.filter_by(user_id=user.id)
            .order_by(SavedTcgSeller.created_at.desc())
            .all()
        ]
        log_activity("PAGE_VIEW", details="Accessed Priority Deals View", user=user)

        return render_template(
            "deals.html",
            deal_items=deal_items,
            deals_items_json=deals_items_json,
            deals_count=len(deal_items),
            total_savings=total_savings,
            user_tags=user_tags,
            tag_single_counts=tag_single_counts,
            untagged_single_count=untagged_single_count,
            buyout_default_shipping=DEFAULT_STORE_SHIPPING,
            all_watchlist_items=watchlist_dropdown_items,
            watchlist_flavor_names=watchlist_flavor_names,
            sealed_rows=sealed_rows,
            sealed_opportunities_count=sealed_opportunities_count,
            trusted_shops=get_trusted_shops(),
            blocked_shops=get_blocked_shops(),
            saved_tcg_sellers=saved_tcg_sellers,
            creature_types=POPULAR_CREATURE_TYPES,
            active_tab="deals",
        )

    @app.route("/api/deals/tcgplayer-lots", methods=["POST"])
    @login_required
    def api_tcgplayer_lots():
        """
        Scans TCGplayer marketplace for single sellers carrying 5+ cards from the user's
        watchlist at decent prices, with support for specific anchor cards and dollar budgets.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        mode = str(data.get("mode", "lots")).strip().lower()
        if mode not in ("lots", "anchor_card", "dollar_amount"):
            mode = "lots"

        try:
            min_cards = max(2, min(50, int(data.get("min_cards", 5))))
        except (ValueError, TypeError):
            min_cards = 5

        price_tolerance_mode = str(data.get("price_tolerance_mode", "decent_10")).strip().lower()
        if price_tolerance_mode not in ("decent_10", "market_0", "great_minus_10", "target_only", "flex_20"):
            price_tolerance_mode = "decent_10"

        anchor_card_id = None
        if data.get("anchor_card_id"):
            try:
                anchor_card_id = int(data.get("anchor_card_id"))
            except (ValueError, TypeError):
                anchor_card_id = None

        anchor_card_name = str(data.get("anchor_card_name", "")).strip() or None

        anchor_card_ids = []
        raw_ids = data.get("anchor_card_ids")
        if isinstance(raw_ids, list):
            for raw_id in raw_ids:
                try:
                    val = int(raw_id)
                    if val not in anchor_card_ids:
                        anchor_card_ids.append(val)
                except (ValueError, TypeError):
                    pass
        if anchor_card_id is not None and anchor_card_id not in anchor_card_ids:
            anchor_card_ids.append(anchor_card_id)

        anchor_card_names = []
        raw_names = data.get("anchor_card_names")
        if isinstance(raw_names, list):
            for raw_name in raw_names:
                clean_nm = str(raw_name or "").strip()
                if clean_nm and clean_nm not in anchor_card_names:
                    anchor_card_names.append(clean_nm)
        if anchor_card_name and anchor_card_name not in anchor_card_names:
            anchor_card_names.append(anchor_card_name)

        anchor_match_mode = str(data.get("anchor_match_mode", "all")).strip().lower()
        if anchor_match_mode not in ("all", "any"):
            anchor_match_mode = "all"

        max_card_price = None
        if data.get("max_card_price") is not None and str(data.get("max_card_price")).strip() != "":
            try:
                val = float(data.get("max_card_price"))
                if val > 0:
                    max_card_price = val
            except (ValueError, TypeError):
                pass

        min_card_price = None
        if data.get("min_card_price") is not None and str(data.get("min_card_price")).strip() != "":
            try:
                val = float(data.get("min_card_price"))
                if val >= 0:
                    min_card_price = val
            except (ValueError, TypeError):
                pass

        target_bundle_amount = None
        if data.get("target_bundle_amount") is not None and str(data.get("target_bundle_amount")).strip() != "":
            try:
                val = float(data.get("target_bundle_amount"))
                if val > 0:
                    target_bundle_amount = val
            except (ValueError, TypeError):
                pass

        bundle_amount_type = str(data.get("bundle_amount_type", "max_budget")).strip().lower()
        if bundle_amount_type not in ("max_budget", "min_threshold"):
            bundle_amount_type = "max_budget"

        tag_filter = str(data.get("tag_filter", "all")).strip() or "all"
        allow_mp = bool(data.get("allow_mp", False))
        english_only = bool(data.get("english_only", True))

        # Query user watchlist single cards (exclude sealed products) and enrich with collection ownership status
        user_items = [
            it for it in WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
            if not it.is_sealed
        ]
        enrich_watchlist_items_with_binder_status(user_items, user.id)

        try:
            results = tcgplayer_lot_provider.find_seller_lots(
                watchlist_items=user_items,
                mode=mode,
                anchor_card_id=anchor_card_id,
                anchor_card_name=anchor_card_name,
                anchor_card_ids=anchor_card_ids,
                anchor_card_names=anchor_card_names,
                anchor_match_mode=anchor_match_mode,
                min_cards=min_cards,
                price_tolerance_mode=price_tolerance_mode,
                max_card_price=max_card_price,
                min_card_price=min_card_price,
                target_bundle_amount=target_bundle_amount,
                bundle_amount_type=bundle_amount_type,
                tag_filter=tag_filter,
                allow_mp=allow_mp,
                english_only=english_only,
            )

            log_activity(
                "TCGPLAYER_LOT_SCAN",
                details=f"Scanned TCGplayer lots (mode={mode}, min={min_cards}, tolerance={price_tolerance_mode}, found={results.get('total_sellers_found', 0)})",
                user=user,
            )
            return jsonify(results)
        except Exception as e:
            logger.error(f"Error during TCGplayer lot scan: {e}", exc_info=True)
            return jsonify({
                "success": False,
                "error": f"Failed to complete TCGplayer lot scan: {str(e)}",
                "sellers": [],
                "total_sellers_found": 0,
            }), 500

    @app.route("/tag-buyout")
    @login_required
    def tag_buyout_redirect():
        """Convenience route redirecting to the Tag Buyout Optimizer tab on /deals."""
        return redirect("/deals#buyout")

    @app.route("/api/deals/tag-buyout", methods=["POST"])
    @login_required
    def api_deals_tag_buyout():
        """
        Finds the lowest-landed-cost way to buy out all active singles under a chosen
        Watchlist tag across dedicated sites, TCGplayer sellers, or a hybrid combo.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        tag = str(data.get("tag", "") or "").strip()
        if not tag:
            return jsonify({"success": False, "error": "Please select a Watchlist tag to optimize."}), 400

        include_dedicated_sites = bool(data.get("include_dedicated_sites", True))
        include_tcgplayer = bool(data.get("include_tcgplayer", True))
        include_tcg_direct = bool(data.get("include_tcg_direct", True))
        live_refresh_dedicated = bool(data.get("live_refresh_dedicated", False))
        exclude_owned = bool(data.get("exclude_owned", False))
        allow_mp = bool(data.get("allow_mp", False))
        english_only = bool(data.get("english_only", True))

        dedicated_stores = data.get("dedicated_stores")
        if not isinstance(dedicated_stores, dict):
            dedicated_stores = None

        def _parse_nonneg_float(val, default):
            if val is None or str(val).strip() == "":
                return default
            try:
                return round(max(0.0, float(val)), 2)
            except (TypeError, ValueError):
                return default

        tcg_direct_shipping = _parse_nonneg_float(data.get("tcg_direct_shipping"), 5.00)
        tcg_direct_free_threshold = _parse_nonneg_float(data.get("tcg_direct_free_threshold"), 50.00)
        tcg_free_ship_threshold = _parse_nonneg_float(data.get("tcg_free_ship_threshold"), 5.00)

        price_tolerance_mode = str(data.get("price_tolerance_mode", "smart_50")).strip().lower()
        if price_tolerance_mode not in ("smart_50", "no_cap", "flex_20", "decent_10", "market_0"):
            price_tolerance_mode = "smart_50"

        consolidation_mode = str(data.get("consolidation_mode", "balanced") or "balanced").strip().lower()
        if consolidation_mode not in ("balanced", "tight", "fewest", "cheapest"):
            consolidation_mode = "balanced"

        max_packages = None
        if data.get("max_packages") is not None and str(data.get("max_packages")).strip() != "":
            try:
                mp_val = int(data.get("max_packages"))
                if 1 <= mp_val <= 15:
                    max_packages = mp_val
            except (TypeError, ValueError):
                pass

        try:
            max_tcg_sellers = max(5, min(35, int(data.get("max_tcg_sellers", 25))))
        except (TypeError, ValueError):
            max_tcg_sellers = 25

        user_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
        enrich_watchlist_items_with_binder_status(user_items, user.id)
        saved_seller_keys = [
            s.seller_key
            for s in SavedTcgSeller.query.filter_by(user_id=user.id).all()
            if s.seller_key
        ]

        pending_vendor_updates: List[Tuple[int, str, Dict[str, Any]]] = []

        def _collect_vendor_update(item_obj: Any, store_name: str, res_dict: Dict[str, Any]) -> None:
            if getattr(item_obj, "id", None) is not None and isinstance(res_dict, dict):
                pending_vendor_updates.append((item_obj.id, store_name, res_dict))

        try:
            results = tag_buyout_optimizer.optimize(
                watchlist_items=user_items,
                tag=tag,
                dedicated_stores=dedicated_stores,
                include_dedicated_sites=include_dedicated_sites,
                include_tcgplayer=include_tcgplayer,
                include_tcg_direct=include_tcg_direct,
                tcg_direct_shipping=tcg_direct_shipping,
                tcg_direct_free_threshold=tcg_direct_free_threshold,
                tcg_free_ship_threshold=tcg_free_ship_threshold,
                live_refresh_dedicated=live_refresh_dedicated,
                exclude_owned=exclude_owned,
                allow_mp=allow_mp,
                english_only=english_only,
                price_tolerance_mode=price_tolerance_mode,
                consolidation_mode=consolidation_mode,
                max_packages=max_packages,
                max_tcg_sellers=max_tcg_sellers,
                saved_seller_keys=saved_seller_keys,
                persist_vendor_callback=_collect_vendor_update if live_refresh_dedicated else None,
            )

            if live_refresh_dedicated and pending_vendor_updates:
                now_utc = utc_now()
                for w_id, v_name, v_res in pending_vendor_updates:
                    deal_engine._upsert_vendor_price(
                        watchlist_id=w_id,
                        vendor_name=v_name,
                        price=float(v_res.get("price") or 0.0),
                        condition=str(v_res.get("condition") or "NM"),
                        in_stock=bool(v_res.get("in_stock", False)),
                        product_url=v_res.get("product_url"),
                        search_url=v_res.get("search_url") or v_res.get("product_url"),
                        now=now_utc,
                    )
                db.session.commit()

            rec = results.get("recommended_plan") or {}
            log_activity(
                "TAG_BUYOUT_OPTIMIZE",
                details=(
                    f"Optimized tag buyout (tag={tag}, cards={results.get('total_cards_in_tag', 0)}, "
                    f"landed=${rec.get('landed_total', 0.0):.2f}, packages={rec.get('package_count', 0)})"
                ),
                user=user,
            )
            return jsonify(results)
        except Exception as e:
            logger.error(f"Error during tag buyout optimization: {e}", exc_info=True)
            return jsonify({
                "success": False,
                "error": f"Failed to optimize tag buyout: {str(e)}",
            }), 500

    # ---------------------------------------------------------
    # API Routes: TCGplayer Sealed Product Deal Finder
    # ---------------------------------------------------------
    @app.route("/sealed-deals")
    @login_required
    def sealed_deals_redirect():
        """Convenience route redirecting to the Sealed Product Deal Finder tab on /deals."""
        return redirect("/deals#sealed")

    @app.route("/api/sealed/sets", methods=["GET"])
    @login_required
    def api_sealed_sets():
        """Returns MTG sets that have sealed products listed on TCGplayer."""
        q = (request.args.get("q") or "").strip() or None
        force_refresh = (request.args.get("refresh") or "").strip() in ("1", "true", "yes")
        try:
            sets_list = tcgplayer_sealed_provider.get_sealed_sets(query=q, force_refresh=force_refresh)
            return jsonify({
                "success": True,
                "sets": sets_list,
                "count": len(sets_list),
            })
        except Exception as e:
            logger.error(f"Error fetching TCGplayer sealed sets: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e), "sets": [], "count": 0}), 500

    @app.route("/api/sealed/products", methods=["GET"])
    @login_required
    def api_sealed_products():
        """Returns sealed products available on TCGplayer for one or more selected MTG sets."""
        user = get_current_user()
        raw_sets = (request.args.get("set") or request.args.get("sets") or "").strip()
        if not raw_sets:
            return jsonify({"success": False, "error": "Please select an MTG set.", "products": []}), 400

        set_url_names = [s.strip() for s in raw_sets.split(",") if s.strip()]
        raw_cats = (request.args.get("categories") or "").strip()
        categories = [c.strip().lower() for c in raw_cats.split(",") if c.strip()] if raw_cats else None
        booster_subtype = (request.args.get("subtype") or "").strip() or None
        include_cases = (request.args.get("include_cases") or "").strip().lower() in ("1", "true", "yes")
        in_stock_only = (request.args.get("in_stock_only") or "").strip().lower() in ("1", "true", "yes")

        try:
            products = tcgplayer_sealed_provider.get_set_sealed_products(
                set_url_names=set_url_names,
                categories=categories,
                booster_subtype=booster_subtype,
                include_cases=include_cases,
                in_stock_only=in_stock_only,
            )

            # Mark which sealed products are already on the user's watchlist
            watched_rows = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.tcgplayer_product_id.isnot(None),
            ).all()
            watched_by_pid = {int(w.tcgplayer_product_id): w for w in watched_rows if w.tcgplayer_product_id}

            for p in products:
                w_item = watched_by_pid.get(int(p["productId"]))
                p["inWatchlist"] = w_item is not None
                p["watchlistItemId"] = w_item.id if w_item else None
                p["watchlistTargetPrice"] = w_item.target_price if w_item else None

            return jsonify({
                "success": True,
                "sets": set_url_names,
                "products": products,
                "count": len(products),
            })
        except Exception as e:
            logger.error(f"Error fetching sealed products for {set_url_names}: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e), "products": [], "count": 0}), 500

    @app.route("/api/sealed/scan-deals", methods=["POST"])
    @login_required
    def api_sealed_scan_deals():
        """Scans live TCGplayer seller listings for selected sealed products and evaluates deals."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        products = data.get("products") or []
        if not isinstance(products, list) or not products:
            return jsonify({
                "success": False,
                "error": "Please select at least one sealed product to scan.",
                "products": [],
            }), 400

        tolerance_mode = str(data.get("tolerance_mode") or "market_0").strip().lower()
        if tolerance_mode not in ("market_0", "good_minus_5", "great_minus_10", "target_only", "flex_10", "all"):
            tolerance_mode = "market_0"

        english_only = bool(data.get("english_only", True))
        try:
            max_listings = max(3, min(25, int(data.get("max_listings", 10))))
        except (ValueError, TypeError):
            max_listings = 10

        try:
            result = tcgplayer_sealed_provider.scan_sealed_deals(
                selected_products=products[:25],
                tolerance_mode=tolerance_mode,
                english_only=english_only,
                max_listings_per_product=max_listings,
            )

            # Annotate watchlist status
            watched_rows = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.tcgplayer_product_id.isnot(None),
            ).all()
            watched_by_pid = {int(w.tcgplayer_product_id): w for w in watched_rows if w.tcgplayer_product_id}
            for p in result.get("products", []):
                w_item = watched_by_pid.get(int(p["productId"]))
                p["inWatchlist"] = w_item is not None
                p["watchlistItemId"] = w_item.id if w_item else None

            summary = result.get("summary") or {}
            log_activity(
                "SEALED_DEAL_SCAN",
                details=(
                    f"Scanned {summary.get('productsScanned', 0)} sealed products "
                    f"(tolerance={tolerance_mode}, deals={summary.get('dealsFound', 0)})"
                ),
                user=user,
            )
            return jsonify(result)
        except Exception as e:
            logger.error(f"Error scanning TCGplayer sealed deals: {e}", exc_info=True)
            return jsonify({
                "success": False,
                "error": f"Failed to scan sealed product deals: {str(e)}",
                "products": [],
            }), 500

    # ---------------------------------------------------------
    # API Routes: TCGplayer Seller Scout & Combined Carts
    # ---------------------------------------------------------
    def _list_saved_sellers_dicts(user_id: int) -> List[Dict[str, Any]]:
        rows = (
            SavedTcgSeller.query.filter_by(user_id=user_id)
            .order_by(SavedTcgSeller.last_scanned_at.desc(), SavedTcgSeller.created_at.desc())
            .all()
        )
        return [r.to_dict() for r in rows]

    def _upsert_saved_seller(
        user_id: int,
        seller_meta: Dict[str, Any],
        note: Optional[str] = None,
        scan_summary: Optional[Dict[str, Any]] = None,
        create_if_missing: bool = True,
    ) -> Optional[SavedTcgSeller]:
        s_key = (seller_meta.get("sellerKey") or "").strip().lower()
        if not s_key:
            return None
        row = SavedTcgSeller.query.filter_by(user_id=user_id, seller_key=s_key).first()
        if row is None:
            if not create_if_missing:
                return None
            row = SavedTcgSeller(user_id=user_id, seller_key=s_key)
            db.session.add(row)

        if seller_meta.get("sellerName"):
            row.seller_name = str(seller_meta["sellerName"])[:255]
        if seller_meta.get("storeUrl"):
            row.store_url = str(seller_meta["storeUrl"])[:512]
        if note is not None:
            clean_note = str(note).strip()
            if clean_note:
                row.note = clean_note[:255]
        if seller_meta.get("sellerRating") is not None:
            try:
                row.seller_rating = float(seller_meta["sellerRating"])
            except (ValueError, TypeError):
                pass
        if seller_meta.get("sellerSales"):
            row.seller_sales = str(seller_meta["sellerSales"])[:64]
        if "directSeller" in seller_meta:
            row.is_direct = bool(seller_meta["directSeller"])
        if "goldSeller" in seller_meta:
            row.is_gold = bool(seller_meta["goldSeller"])
        if "certifiedShop" in seller_meta:
            row.is_certified_shop = bool(seller_meta["certifiedShop"])
        if scan_summary is not None:
            row.last_scanned_at = utc_now()
            row.last_summary_json = json.dumps(scan_summary)
        db.session.commit()
        return row

    @app.route("/seller-scout")
    @login_required
    def seller_scout_redirect():
        """Convenience route redirecting to the Seller Scout tab on /deals."""
        return redirect("/deals#scout")

    @app.route("/api/tcgplayer/seller/resolve", methods=["POST"])
    @login_required
    def api_tcgplayer_seller_resolve():
        """Resolves a TCGplayer store URL, sellerKey, or seller name into store metadata."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_input = str(data.get("seller") or data.get("input") or "").strip()
        if not raw_input:
            return jsonify({
                "success": False,
                "error": "Please paste a TCGplayer store URL or 8-character seller key.",
            }), 400

        saved = SavedTcgSeller.query.filter_by(user_id=user.id).all()
        try:
            seller = tcgplayer_seller_scanner.resolve_seller(raw_input, saved_sellers=saved)
            is_saved = any(s.seller_key == seller["sellerKey"] for s in saved)
            return jsonify({"success": True, "seller": seller, "isSaved": is_saved})
        except SellerNotFoundError as exc:
            return jsonify({"success": False, "error": str(exc)}), 404
        except Exception as exc:
            logger.error(f"Error resolving TCGplayer seller: {exc}", exc_info=True)
            return jsonify({"success": False, "error": f"Seller lookup failed: {str(exc)}"}), 500

    @app.route("/api/tcgplayer/saved-sellers", methods=["GET", "POST"])
    @login_required
    def api_tcgplayer_saved_sellers():
        """Lists or saves favorite/recommended TCGplayer sellers for the current user."""
        user = get_current_user()
        if request.method == "GET":
            return jsonify({"success": True, "sellers": _list_saved_sellers_dicts(user.id)})

        data = request.get_json(silent=True) or {}
        raw_seller = str(data.get("seller") or data.get("seller_key") or data.get("sellerKey") or "").strip()
        seller_name = str(data.get("seller_name") or data.get("sellerName") or "").strip()
        note = data.get("note")
        if not raw_seller:
            return jsonify({"success": False, "error": "Seller URL or sellerKey is required."}), 400

        saved_rows = SavedTcgSeller.query.filter_by(user_id=user.id).all()
        extracted = tcgplayer_seller_scanner.extract_seller_key(raw_seller)
        try:
            seller_meta = tcgplayer_seller_scanner.resolve_seller(raw_seller, saved_sellers=saved_rows)
        except SellerNotFoundError as exc:
            if extracted and seller_name:
                seller_meta = {
                    "sellerKey": extracted,
                    "sellerName": seller_name,
                    "storeUrl": f"https://www.tcgplayer.com/search/magic/product?seller={extracted}&view=grid",
                }
            else:
                return jsonify({"success": False, "error": str(exc)}), 404

        if seller_name and (not seller_meta.get("sellerName") or seller_meta["sellerName"].startswith("Seller ")):
            seller_meta["sellerName"] = seller_name

        saved_row = _upsert_saved_seller(user.id, seller_meta, note=note, create_if_missing=True)
        log_activity(
            "TCGPLAYER_SAVED_SELLER",
            details=f"Saved TCGplayer seller {saved_row.seller_name} ({saved_row.seller_key})",
            user=user,
        )
        return jsonify({
            "success": True,
            "seller": saved_row.to_dict(),
            "sellers": _list_saved_sellers_dicts(user.id),
        })

    @app.route("/api/tcgplayer/saved-sellers/<int:saved_id>", methods=["DELETE"])
    @login_required
    def api_tcgplayer_saved_seller_delete(saved_id: int):
        """Deletes a saved TCGplayer seller belonging to the authenticated user."""
        user = get_current_user()
        row = SavedTcgSeller.query.filter_by(id=saved_id, user_id=user.id).first()
        if row is None:
            return jsonify({"success": False, "error": "Saved seller not found."}), 404
        db.session.delete(row)
        db.session.commit()
        return jsonify({"success": True, "sellers": _list_saved_sellers_dicts(user.id)})

    _seller_scan_progress_lock = threading.Lock()
    _seller_scan_progress: Dict[str, Dict[str, Any]] = {}

    def _prune_seller_scan_progress() -> None:
        cutoff = time.time() - 300.0
        stale = [sid for sid, st in _seller_scan_progress.items() if float(st.get("updatedAt", 0.0)) < cutoff]
        for sid in stale:
            _seller_scan_progress.pop(sid, None)

    @app.route("/api/tcgplayer/seller/scan-progress/<scan_id>", methods=["GET"])
    @login_required
    def api_tcgplayer_seller_scan_progress(scan_id: str):
        """Returns live progress metadata for an in-flight Seller Scout scan."""
        user = get_current_user()
        clean_id = str(scan_id or "").strip()[:64]
        with _seller_scan_progress_lock:
            entry = _seller_scan_progress.get(clean_id)
            if not entry or entry.get("user_id") != user.id:
                return jsonify({"success": True, "found": False})
            snap = {
                "success": True,
                "found": True,
                "stage": entry.get("stage") or "scanning_cards",
                "message": entry.get("message") or "",
                "sellerName": entry.get("sellerName") or "",
                "productsFetched": int(entry.get("productsFetched") or 0),
                "totalInStore": int(entry.get("totalInStore") or 0),
                "maxProducts": int(entry.get("maxProducts") or 10000),
                "done": bool(entry.get("done")),
                "cancelled": bool(entry.get("cancelled")),
                "elapsedSeconds": round(max(0.0, time.time() - float(entry.get("startedAt") or time.time())), 1),
            }
        return jsonify(snap)

    @app.route("/api/tcgplayer/seller/scan-cancel/<scan_id>", methods=["POST"])
    @login_required
    def api_tcgplayer_seller_scan_cancel(scan_id: str):
        """Signals an in-flight Seller Scout scan to stop making additional TCGplayer API calls."""
        user = get_current_user()
        clean_id = str(scan_id or "").strip()[:64]
        cancelled = False
        with _seller_scan_progress_lock:
            entry = _seller_scan_progress.get(clean_id)
            if entry and entry.get("user_id") == user.id:
                ev = entry.get("cancelEvent")
                if ev is not None:
                    ev.set()
                entry["cancelled"] = True
                entry["stage"] = "cancelled"
                entry["message"] = "Cancelling scan..."
                entry["updatedAt"] = time.time()
                cancelled = True
        return jsonify({"success": True, "cancelled": cancelled})

    @app.route("/api/tcgplayer/seller/value-scan", methods=["POST"])
    @login_required
    def api_tcgplayer_seller_value_scan():
        """
        Scans a specific TCGplayer seller store for watchlist hits, Commander deck
        upgrades, Commander staples, and optional pure below-market singles / sealed items.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_seller = str(data.get("seller") or data.get("seller_key") or data.get("sellerKey") or "").strip()
        if not raw_seller:
            return jsonify({
                "success": False,
                "error": "Please enter a TCGplayer store URL, 8-character seller key, or saved seller name.",
            }), 400

        def _clamp_float(val, default, lo, hi):
            try:
                num = float(val)
                return max(lo, min(hi, num))
            except (ValueError, TypeError):
                return default

        def _clamp_int(val, default, lo, hi):
            try:
                num = int(val)
                return max(lo, min(hi, num))
            except (ValueError, TypeError):
                return default

        min_discount_pct = _clamp_float(data.get("min_discount_pct", 10.0), 10.0, 0.0, 80.0)
        min_market = _clamp_float(data.get("min_market", 1.0), 1.0, 0.0, 500.0)
        sealed_min_discount_pct = _clamp_float(data.get("sealed_min_discount_pct", 0.0), 0.0, 0.0, 80.0)
        max_products = _clamp_int(data.get("max_products", 10000), 10000, 50, 25000)

        conditions = data.get("conditions")
        if not isinstance(conditions, list):
            conditions = ["NM", "LP"]

        options = {
            "min_discount_pct": min_discount_pct,
            "min_market": min_market,
            "sealed_min_discount_pct": sealed_min_discount_pct,
            "conditions": conditions,
            "allow_mp": bool(data.get("allow_mp", False)),
            "include_sealed": bool(data.get("include_sealed", False)),
            "include_value": bool(data.get("include_value", False)),
            "include_deck_upgrades": bool(data.get("include_deck_upgrades", True)),
            "include_watchlist": bool(data.get("include_watchlist", True)),
            "include_commander_staples": bool(data.get("include_commander_staples", True)),
            "creature_type": str(data.get("creature_type") or "").strip()[:40],
            "exclude_owned": bool(data.get("exclude_owned", True)),
            "exclude_owned_all": bool(data.get("exclude_owned_all", False)),
            "english_only": bool(data.get("english_only", True)),
            "force_refresh": bool(data.get("force_refresh", False)),
            "use_cache": not bool(app.config.get("TESTING", False)),
            "max_products": max_products,
            "watchlist_tolerance_mode": str(data.get("watchlist_tolerance_mode", "decent_10")).strip().lower(),
        }
        if data.get("time_budget_s") is not None:
            options["time_budget_s"] = _clamp_float(data.get("time_budget_s"), 110.0, 5.0, 210.0)

        scan_id = str(data.get("scan_id") or "").strip()[:64]
        cancel_event = threading.Event()
        progress_cb = None
        if scan_id:
            now_ts = time.time()
            with _seller_scan_progress_lock:
                _prune_seller_scan_progress()
                _seller_scan_progress[scan_id] = {
                    "user_id": user.id,
                    "stage": "resolving",
                    "message": "Resolving TCGplayer seller storefront...",
                    "sellerName": "",
                    "productsFetched": 0,
                    "totalInStore": 0,
                    "maxProducts": max_products,
                    "cancelEvent": cancel_event,
                    "done": False,
                    "cancelled": False,
                    "startedAt": now_ts,
                    "updatedAt": now_ts,
                }

            def _progress_cb(update: Dict[str, Any]) -> None:
                with _seller_scan_progress_lock:
                    st = _seller_scan_progress.get(scan_id)
                    if not st:
                        return
                    for key in ("stage", "message", "sellerName", "productsFetched", "totalInStore", "maxProducts"):
                        val = update.get(key)
                        if val is not None and val != "":
                            st[key] = val
                    st["updatedAt"] = time.time()

            progress_cb = _progress_cb

        ctx = build_user_scout_context(user.id)
        save_seller = bool(data.get("save_seller", False))
        note = data.get("note")

        try:
            result = tcgplayer_seller_scanner.scan_seller_value(
                raw_seller,
                watchlist_items=ctx["watchlist_items"],
                owned_map=ctx["owned_map"],
                deck_upgrades=ctx["deck_upgrades"],
                saved_sellers=ctx["saved_sellers"],
                decks_missing_upgrades=ctx["decks_missing_upgrades"],
                options=options,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )

            saved_row = _upsert_saved_seller(
                user.id,
                result["seller"],
                note=note if save_seller else None,
                scan_summary=result["summary"],
                create_if_missing=save_seller,
            )
            result["isSaved"] = saved_row is not None or any(
                s.seller_key == result["seller"]["sellerKey"] for s in ctx["saved_sellers"]
            )
            result["savedSeller"] = saved_row.to_dict() if saved_row else None
            result["savedSellers"] = _list_saved_sellers_dicts(user.id)

            s_info = result["summary"]
            log_activity(
                "TCGPLAYER_SELLER_SCAN",
                details=(
                    f"Scanned seller {result['seller']['sellerName']} ({result['seller']['sellerKey']}): "
                    f"wl={s_info['watchlistCount']}, decks={s_info['deckUpgradesCount']}, "
                    f"staples={s_info.get('commanderStaplesCount', 0)}, "
                    f"ctype={result['options'].get('creature_type') or ''}, "
                    f"val={s_info['valuePicksCount']}, sealed={s_info['sealedPicksCount']}"
                ),
                user=user,
            )
            return jsonify(result)
        except SellerNotFoundError as exc:
            return jsonify({"success": False, "error": str(exc)}), 404
        except Exception as exc:
            logger.error(f"Error scanning TCGplayer seller '{raw_seller}': {exc}", exc_info=True)
            return jsonify({
                "success": False,
                "error": f"Failed to scan TCGplayer seller: {str(exc)}",
            }), 500
        finally:
            if scan_id:
                with _seller_scan_progress_lock:
                    st = _seller_scan_progress.get(scan_id)
                    if st:
                        st["done"] = True
                        st["stage"] = "cancelled" if cancel_event.is_set() else "done"
                        st["updatedAt"] = time.time()

    @app.route("/api/tcgplayer/combined-carts", methods=["POST"])
    @login_required
    def api_tcgplayer_combined_carts():
        """
        Discovers TCGplayer sellers stocking both wanted sealed items and watchlist
        singles so buyers can consolidate shipping into one combined cart.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        def _clamp_int(val, default, lo, hi):
            try:
                return max(lo, min(hi, int(val)))
            except (ValueError, TypeError):
                return default

        def _clamp_float(val, default, lo, hi):
            try:
                return max(lo, min(hi, float(val)))
            except (ValueError, TypeError):
                return default

        tolerance_mode = str(data.get("price_tolerance_mode", "decent_10")).strip().lower()
        if tolerance_mode not in ("decent_10", "market_0", "great_minus_10", "target_only", "flex_20"):
            tolerance_mode = "decent_10"

        options = {
            "min_sealed": _clamp_int(data.get("min_sealed", 1), 1, 1, 10),
            "min_singles": _clamp_int(data.get("min_singles", 1), 1, 1, 20),
            "price_tolerance_mode": tolerance_mode,
            "sealed_min_discount_pct": _clamp_float(data.get("sealed_min_discount_pct", 0.0), 0.0, 0.0, 80.0),
            "tag_filter": str(data.get("tag_filter", "all") or "all").strip(),
            "allow_mp": bool(data.get("allow_mp", False)),
            "english_only": bool(data.get("english_only", True)),
            "exclude_owned": bool(data.get("exclude_owned", False)),
            "max_sellers": _clamp_int(data.get("max_sellers", 25), 25, 1, 40),
        }

        ctx = build_user_scout_context(user.id)
        try:
            result = tcgplayer_seller_scanner.find_combined_carts(
                watchlist_items=ctx["watchlist_items"],
                options=options,
            )
            log_activity(
                "TCGPLAYER_COMBINED_CART_SCAN",
                details=(
                    f"Combined carts scan (min_sealed={options['min_sealed']}, min_singles={options['min_singles']}, "
                    f"carts={result.get('totalCartsFound', 0)})"
                ),
                user=user,
            )
            return jsonify(result)
        except Exception as exc:
            logger.error(f"Error scanning TCGplayer combined carts: {exc}", exc_info=True)
            return jsonify({
                "success": False,
                "error": f"Failed to scan combined carts: {str(exc)}",
                "carts": [],
            }), 500

    @app.route("/.well-known/ucp/agent-profile.json", methods=["GET"])
    def ucp_agent_profile():
        """Serves Chimera's public UCP agent capability profile for Shopify Global Catalog discovery."""
        return jsonify({
            "$schema": "https://ucp.dev/schemas/profile.json",
            "ucp": {
                "version": "2026-08-25",
            },
            "capabilities": [
                {
                    "name": "dev.ucp.shopping.catalog",
                    "version": "2026-08-25",
                },
            ],
        })

    @app.route("/api/sealed/trusted-shops", methods=["GET"])
    @login_required
    def api_sealed_trusted_shops_list():
        """Returns the current allowlist of trusted Shopify/Shop app sealed retailers."""
        from providers.sealed_trust import get_trusted_shops

        return jsonify({
            "success": True,
            "trusted_shops": get_trusted_shops(),
        })

    @app.route("/api/sealed/trusted-shops/add", methods=["POST"])
    @login_required
    def api_sealed_trusted_shops_add():
        """Adds a Shopify store to the trusted allowlist and optionally promotes an unverified VendorPrice row."""
        from providers.sealed_trust import add_trusted_shop

        user = get_current_user()
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        domain = (data.get("domain") or "").strip()
        shop_gid = (data.get("shop_gid") or "").strip()
        vendor_price_id = data.get("vendor_price_id")

        if not (name or domain or shop_gid):
            return jsonify({"success": False, "error": "Provide at least one of name, domain, or shop_gid."}), 400

        updated = add_trusted_shop(name=name, domain=domain, shop_gid=shop_gid)

        promoted = False
        if vendor_price_id is not None:
            try:
                vp = db.session.get(VendorPrice, int(vendor_price_id))
                if vp and vp.watchlist_item and vp.watchlist_item.user_id == user.id:
                    if vp.vendor_name.startswith("Shop (unverified) · "):
                        store_label = vp.vendor_name[len("Shop (unverified) · "):].strip() or name
                        new_vname = f"Shop · {store_label}"[:50]
                        # Remove any existing trusted Shop row on the same item
                        existing_trusted = VendorPrice.query.filter(
                            VendorPrice.watchlist_id == vp.watchlist_id,
                            VendorPrice.id != vp.id,
                            VendorPrice.vendor_name.like("Shop · %"),
                        ).all()
                        for old_row in existing_trusted:
                            db.session.delete(old_row)
                        vp.vendor_name = new_vname
                        vp.condition = "Unopened" if (vp.watchlist_item and vp.watchlist_item.is_sealed) else "NM"
                        vp.in_stock = True
                        db.session.commit()
                        promoted = True
            except Exception as prom_err:
                logger.warning(f"Failed promoting VendorPrice {vendor_price_id}: {prom_err}")
                db.session.rollback()

        log_activity(
            "SEALED_TRUST_SHOP",
            details=f"Trusted Shopify store: name='{name}', domain='{domain}' (promoted={promoted})",
            user=user,
        )
        return jsonify({
            "success": True,
            "promoted": promoted,
            "trusted_shops": updated,
        })

    @app.route("/api/sealed/trusted-shops/remove", methods=["POST"])
    @login_required
    def api_sealed_trusted_shops_remove():
        """Removes a Shopify store from the trusted allowlist."""
        from providers.sealed_trust import remove_trusted_shop

        user = get_current_user()
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        domain = (data.get("domain") or "").strip()
        shop_gid = (data.get("shop_gid") or "").strip()

        if not (name or domain or shop_gid):
            return jsonify({"success": False, "error": "Provide at least one of name, domain, or shop_gid."}), 400

        updated = remove_trusted_shop(name=name, domain=domain, shop_gid=shop_gid)
        log_activity(
            "SEALED_UNTRUST_SHOP",
            details=f"Removed trusted Shopify store: name='{name}', domain='{domain}'",
            user=user,
        )
        return jsonify({
            "success": True,
            "trusted_shops": updated,
        })

    @app.route("/api/sealed/seller-lists", methods=["GET"])
    @login_required
    def api_sealed_seller_lists():
        """Returns both whitelisted (trusted) and blacklisted (blocked) Shopify/Shop app sellers."""
        from providers.sealed_trust import get_blocked_shops, get_trusted_shops

        return jsonify({
            "success": True,
            "trusted_shops": get_trusted_shops(),
            "blocked_shops": get_blocked_shops(),
        })

    @app.route("/api/sealed/blocked-shops/add", methods=["POST"])
    @login_required
    def api_sealed_blocked_shops_add():
        """Blacklists a Shopify/Shop app seller, removes it from whitelist, and purges its VendorPrice rows."""
        from providers.sealed_trust import add_blocked_shop, get_trusted_shops

        user = get_current_user()
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        domain = (data.get("domain") or "").strip()
        shop_gid = (data.get("shop_gid") or "").strip()
        vendor_price_id = data.get("vendor_price_id")

        if not (name or domain or shop_gid):
            return jsonify({"success": False, "error": "Provide at least one of name, domain, or shop_gid."}), 400

        blocked = add_blocked_shop(name=name, domain=domain, shop_gid=shop_gid)

        # Immediately remove matching Shop VendorPrice rows for this user
        removed_rows = 0
        try:
            user_item_ids = [
                r[0] for r in db.session.query(WatchlistItem.id).filter_by(user_id=user.id).all()
            ]
            if vendor_price_id is not None:
                vp = db.session.get(VendorPrice, int(vendor_price_id))
                if vp and vp.watchlist_id in user_item_ids:
                    db.session.delete(vp)
                    removed_rows += 1
            if user_item_ids and (name or domain):
                shop_rows = VendorPrice.query.filter(
                    VendorPrice.watchlist_id.in_(user_item_ids),
                    db.or_(
                        VendorPrice.vendor_name.like("Shop · %"),
                        VendorPrice.vendor_name.like("Shop (unverified) · %"),
                    ),
                ).all()
                name_l = name.lower()
                dom_l = domain.lower().replace("www.", "")
                for row in shop_rows:
                    v_l = (row.vendor_name or "").lower()
                    url_l = (row.product_url or "").lower()
                    if (name_l and name_l in v_l) or (dom_l and dom_l in url_l):
                        db.session.delete(row)
                        removed_rows += 1
            db.session.commit()
        except Exception as del_err:
            logger.warning(f"Failed purging blocked seller VendorPrice rows: {del_err}")
            db.session.rollback()

        log_activity(
            "SEALED_BLOCK_SHOP",
            details=f"Blacklisted Shopify store: name='{name}', domain='{domain}' (purged={removed_rows})",
            user=user,
        )
        return jsonify({
            "success": True,
            "removed_rows": removed_rows,
            "blocked_shops": blocked,
            "trusted_shops": get_trusted_shops(),
        })

    @app.route("/api/sealed/blocked-shops/remove", methods=["POST"])
    @login_required
    def api_sealed_blocked_shops_remove():
        """Removes a Shopify/Shop app seller from the blacklist."""
        from providers.sealed_trust import remove_blocked_shop

        user = get_current_user()
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        domain = (data.get("domain") or "").strip()
        shop_gid = (data.get("shop_gid") or "").strip()

        if not (name or domain or shop_gid):
            return jsonify({"success": False, "error": "Provide at least one of name, domain, or shop_gid."}), 400

        blocked = remove_blocked_shop(name=name, domain=domain, shop_gid=shop_gid)
        log_activity(
            "SEALED_UNBLOCK_SHOP",
            details=f"Unblocked Shopify store: name='{name}', domain='{domain}'",
            user=user,
        )
        return jsonify({
            "success": True,
            "blocked_shops": blocked,
        })

    @app.route("/api/watchlist/add-sealed", methods=["POST"])
    @login_required
    def api_watchlist_add_sealed():
        """Adds one or more selected TCGplayer sealed products to the user's Watchlist Registry."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_items = data.get("products")
        if not raw_items and data.get("productId"):
            raw_items = [data]

        if not isinstance(raw_items, list) or not raw_items:
            return jsonify({"success": False, "error": "No sealed products provided."}), 400

        default_tag = (data.get("tag") or "Sealed").strip() or "Sealed"
        target_strategy = (data.get("target_strategy") or "custom").strip().lower()

        existing_rows = WatchlistItem.query.filter(
            WatchlistItem.user_id == user.id,
            WatchlistItem.is_active.is_(True),
            WatchlistItem.tcgplayer_product_id.isnot(None),
        ).all()
        existing_by_pid = {int(r.tcgplayer_product_id): r for r in existing_rows if r.tcgplayer_product_id}

        added = []
        updated = []
        skipped = []
        now = utc_now()

        for entry in raw_items:
            raw_pid = entry.get("productId") or entry.get("product_id")
            if not raw_pid:
                continue
            try:
                pid = int(raw_pid)
            except (ValueError, TypeError):
                continue

            name = (entry.get("productName") or entry.get("name") or "").strip()
            if not name:
                continue

            set_code = (entry.get("setCode") or entry.get("set_code") or "").strip().upper()[:10] or None
            cat_label = (entry.get("categoryLabel") or entry.get("category_label") or "Sealed Product").strip()
            image_url = (entry.get("imageUrl") or entry.get("image_url") or f"https://tcgplayer-cdn.tcgplayer.com/product/{pid}_in_400x400.jpg").strip()
            tcg_url = (entry.get("bestBuyUrl") or entry.get("tcgplayerUrl") or f"https://www.tcgplayer.com/product/{pid}?Language=English").strip()

            market_price = None
            raw_mkt = entry.get("marketPrice") if "marketPrice" in entry else entry.get("market_price")
            if raw_mkt is not None and str(raw_mkt).strip() != "":
                try:
                    val = round(float(raw_mkt), 2)
                    if val > 0:
                        market_price = val
                except (ValueError, TypeError):
                    pass

            landed_price = None
            raw_landed = (
                entry.get("bestLandedPrice")
                if "bestLandedPrice" in entry
                else (entry.get("lowestLandedPrice") if "lowestLandedPrice" in entry else entry.get("lowest_landed_price"))
            )
            if raw_landed is not None and str(raw_landed).strip() != "":
                try:
                    val = round(float(raw_landed), 2)
                    if val > 0:
                        landed_price = val
                except (ValueError, TypeError):
                    pass

            # Determine target price
            target_price = None
            raw_target = entry.get("targetPrice") if "targetPrice" in entry else entry.get("target_price")
            if raw_target is not None and str(raw_target).strip() != "":
                try:
                    val = round(float(raw_target), 2)
                    if val > 0:
                        target_price = val
                except (ValueError, TypeError):
                    pass

            if target_price is None and market_price:
                if target_strategy in ("market", "market_0"):
                    target_price = market_price
                elif target_strategy in ("5_off", "good_minus_5"):
                    target_price = round(market_price * 0.95, 2)
                elif target_strategy in ("10_off", "great_minus_10", "good"):
                    target_price = round(market_price * 0.90, 2)
                elif target_strategy in ("15_off", "great"):
                    target_price = round(market_price * 0.85, 2)

            tag = (entry.get("tag") or default_tag).strip() or "Sealed"
            type_line = f"Sealed Product — {cat_label}"

            existing = existing_by_pid.get(pid)
            if existing:
                changed = False
                if target_price is not None and existing.target_price != target_price:
                    existing.target_price = target_price
                    changed = True
                if market_price is not None:
                    existing.tcgplayer_market_price = market_price
                    changed = True
                if changed:
                    updated.append(existing)
                else:
                    skipped.append({"productId": pid, "name": name, "reason": "Already on your watchlist."})
                continue

            new_item = WatchlistItem(
                user_id=user.id,
                name=name,
                scryfall_id=None,
                set_code=set_code,
                collector_number="SEALED",
                image_uri=image_url,
                finish="sealed",
                type_line=type_line,
                target_price=target_price,
                notify_mm_stock=False,
                notify_ck_stock=False,
                notify_scg_stock=False,
                notify_csi_stock=False,
                notify_gsg_stock=False,
                notify_tof_stock=False,
                notify_mp_stock=False,
                tag=tag,
                tcgplayer_product_id=pid,
                tcgplayer_market_price=market_price,
            )
            db.session.add(new_item)
            db.session.flush()

            # Seed initial TCGplayer VendorPrice from the scanned landed price
            if landed_price is not None and landed_price > 0:
                seller_name = (entry.get("bestSellerName") or "TCGplayer").strip()
                cond = f"Unopened ({seller_name})"[:20]
                db.session.add(VendorPrice(
                    watchlist_id=new_item.id,
                    vendor_name="TCGplayer",
                    price=landed_price,
                    condition=cond,
                    in_stock=True,
                    product_url=tcg_url,
                    search_url=f"https://www.tcgplayer.com/product/{pid}?Language=English",
                    last_checked=now,
                ))

            added.append(new_item)
            existing_by_pid[pid] = new_item

        db.session.commit()

        # If any newly added sealed items didn't have a seeded price yet, poll them quickly
        for item_obj in added:
            if not item_obj.vendor_prices:
                try:
                    deal_engine.poll_sealed_item(item_obj, notify=False, fast_mode=True)
                except Exception as poll_err:
                    logger.warning(f"Initial sealed poll failed for '{item_obj.name}': {poll_err}")

        log_activity(
            "SEALED_WATCHLIST_ADD",
            details=f"Added {len(added)} sealed product(s) to watchlist ({len(updated)} updated, {len(skipped)} skipped)",
            user=user,
        )

        enrich_watchlist_items_with_binder_status(added + updated, user.id)
        return jsonify({
            "success": True,
            "addedCount": len(added),
            "updatedCount": len(updated),
            "skippedCount": len(skipped),
            "added": [it.to_dict() for it in added],
            "updated": [it.to_dict() for it in updated],
            "skipped": skipped,
            "message": (
                f"Added {len(added)} sealed product(s) to your Watchlist"
                + (f", updated {len(updated)}" if updated else "")
                + (f", {len(skipped)} already watched" if skipped else "")
                + "."
            ),
        }), 201 if added else 200

    @app.route("/buylist")
    @login_required
    def buylist():
        """Mighty Meeple Live Buylist & Trade-in Scanner view."""
        user = get_current_user()
        tag_rows = (
            db.session.query(WatchlistItem.tag)
            .filter(WatchlistItem.user_id == user.id, WatchlistItem.is_active.is_(True), WatchlistItem.tag.isnot(None))
            .distinct()
            .all()
        )
        user_tags = sorted({t[0].strip() for t in tag_rows if t[0] and t[0].strip()})
        supported_games = mightymeeple_provider.get_supported_games()
        log_activity("PAGE_VIEW", details="Accessed Mighty Meeple Buylist Scanner", user=user)

        return render_template(
            "buylist.html",
            user_tags=user_tags,
            supported_games=supported_games,
            active_tab="buylist",
        )

    def _batch_compute_mc_day_over_day(items: list[MicrocenterItem]) -> dict[int, dict]:
        """Pre-computes day-over-day price/stock diffs for all items in a single SQL query."""
        default_dod = lambda it: {
            "has_baseline": False,
            "baseline_date": None,
            "baseline_price": it.current_price,
            "price_delta": 0.0,
            "price_delta_percent": 0.0,
            "baseline_stock": it.stock_count,
            "stock_delta": 0,
        }
        item_ids = [it.id for it in items if it.id is not None]
        if not item_ids:
            return {}

        now = datetime.now(timezone.utc)
        one_day_ago = now - timedelta(hours=24)

        rows = (
            db.session.query(
                MicrocenterHistory.item_id,
                MicrocenterHistory.recorded_at,
                MicrocenterHistory.price,
                MicrocenterHistory.stock_count,
            )
            .filter(MicrocenterHistory.item_id.in_(item_ids))
            .order_by(MicrocenterHistory.item_id.asc(), MicrocenterHistory.recorded_at.asc())
            .all()
        )

        # For each item_id: track oldest entry and newest entry <= one_day_ago
        oldest_by_item: dict[int, tuple] = {}
        past_24h_by_item: dict[int, tuple] = {}
        for iid, rec_at, price, stock_cnt in rows:
            if not rec_at:
                continue
            rec_utc = rec_at if rec_at.tzinfo is not None else rec_at.replace(tzinfo=timezone.utc)
            if iid not in oldest_by_item:
                oldest_by_item[iid] = (rec_at, rec_utc, price, stock_cnt)
            if rec_utc <= one_day_ago:
                past_24h_by_item[iid] = (rec_at, rec_utc, price, stock_cnt)

        dod_map: dict[int, dict] = {}
        for it in items:
            chosen = past_24h_by_item.get(it.id) or oldest_by_item.get(it.id)
            if chosen:
                rec_at, rec_utc, past_price, past_stock = chosen
                if (now - rec_utc).total_seconds() > 3600:
                    price_delta = round(it.current_price - past_price, 2)
                    stock_delta = 0
                    if it.stock_count is not None and past_stock is not None:
                        stock_delta = it.stock_count - past_stock
                    dod_map[it.id] = {
                        "has_baseline": True,
                        "baseline_date": rec_at.isoformat(),
                        "baseline_price": past_price,
                        "price_delta": price_delta,
                        "price_delta_percent": round((price_delta / past_price) * 100.0, 1) if past_price > 0 else 0.0,
                        "baseline_stock": past_stock,
                        "stock_delta": stock_delta,
                    }
                    continue
            dod_map[it.id] = default_dod(it)
        return dod_map

    @app.route("/microcenter")
    @login_required
    def microcenter():
        """MicroCenter Charlotte Store MTG inventory & price tracking view."""
        user = get_current_user()
        store_id = Config.MICROCENTER_STORE_ID
        store_name = Config.MICROCENTER_STORE_NAME

        # Single-query aggregate statistics
        all_items = MicrocenterItem.query.filter_by(store_id=store_id).all()
        total_items = len(all_items)
        in_stock_items = sum(1 for item in all_items if item.in_stock)
        deals_count = sum(1 for item in all_items if item.is_deal)
        mc_settings = SystemSetting.get_many(["microcenter_last_scan_time", "microcenter_last_scan_status"])
        last_scan_time = mc_settings.get("microcenter_last_scan_time")
        last_scan_status = mc_settings.get("microcenter_last_scan_status")
        recent_scan_times = SystemSetting.get_recent_successful_runs("microcenter", limit=3)

        log_activity("PAGE_VIEW", details=f"Accessed MicroCenter {store_name} Surveillance Dashboard", user=user)

        return render_template(
            "microcenter.html",
            store_id=store_id,
            store_name=store_name,
            total_items=total_items,
            in_stock_items=in_stock_items,
            deals_count=deals_count,
            last_scan_time=last_scan_time,
            recent_scan_times=recent_scan_times,
            last_scan_status=last_scan_status,
            active_tab="microcenter",
        )

    # ---------------------------------------------------------
    # API Routes: MicroCenter Charlotte Endpoints
    # ---------------------------------------------------------
    @app.route("/api/microcenter/items")
    @login_required
    def microcenter_items():
        """Returns list of tracked MicroCenter Charlotte MTG products with filters and sorting."""
        store_id = (request.args.get("store_id") or Config.MICROCENTER_STORE_ID).strip()
        search_query = (request.args.get("q") or request.args.get("search") or "").strip().lower()
        filter_mode = (request.args.get("filter") or "all").strip().lower()
        sort_by = (request.args.get("sort") or "default").strip().lower()

        query = MicrocenterItem.query.filter_by(store_id=store_id)

        if search_query:
            query = query.filter(
                db.or_(
                    db.func.lower(MicrocenterItem.name).like(f"%{search_query}%"),
                    db.func.lower(MicrocenterItem.sku).like(f"%{search_query}%"),
                )
            )

        if filter_mode == "in_stock":
            query = query.filter(MicrocenterItem.in_stock == True)
        elif filter_mode == "low_stock":
            query = query.filter(
                MicrocenterItem.in_stock == True,
                MicrocenterItem.stock_count.isnot(None),
                MicrocenterItem.stock_count <= 5,
                MicrocenterItem.stock_count > 0,
            )
        elif filter_mode == "out_of_stock":
            query = query.filter(MicrocenterItem.in_stock == False)
        elif filter_mode == "deals":
            pass

        items = query.all()

        # Reuse store items when unfiltered instead of firing 3 extra SQL queries
        if not search_query and filter_mode in ("all", "deals"):
            total_tracked = len(items)
            in_stock_tracked = sum(1 for item in items if item.in_stock)
            deals_tracked = sum(1 for item in items if item.is_deal)
        else:
            store_items = MicrocenterItem.query.filter_by(store_id=store_id).all()
            total_tracked = len(store_items)
            in_stock_tracked = sum(1 for item in store_items if item.in_stock)
            deals_tracked = sum(1 for item in store_items if item.is_deal)

        if filter_mode == "deals":
            items = [item for item in items if item.is_deal]

        # Sorting
        if sort_by == "price_asc":
            items.sort(key=lambda x: x.current_price)
        elif sort_by == "price_desc":
            items.sort(key=lambda x: x.current_price, reverse=True)
        elif sort_by == "stock_desc":
            items.sort(key=lambda x: (x.in_stock, x.stock_count if x.stock_count is not None else -1), reverse=True)
        elif sort_by == "price_drop":
            items.sort(key=lambda x: x.price_change_amount)
        elif sort_by == "name":
            items.sort(key=lambda x: x.name.lower())
        else:
            # Default: Deals and in-stock first, then by name
            items.sort(key=lambda x: (not x.is_deal, not x.in_stock, x.name.lower()))

        dod_map = _batch_compute_mc_day_over_day(items)
        mc_settings = SystemSetting.get_many(["microcenter_last_scan_time", "microcenter_last_scan_status"])

        return jsonify({
            "items": [item.to_dict(include_history=False, day_over_day=dod_map.get(item.id)) for item in items],
            "count": len(items),
            "total_tracked": total_tracked,
            "in_stock_tracked": in_stock_tracked,
            "deals_tracked": deals_tracked,
            "last_scan_time": mc_settings.get("microcenter_last_scan_time"),
            "recent_scan_times": SystemSetting.get_recent_successful_runs("microcenter", limit=3),
            "last_scan_status": mc_settings.get("microcenter_last_scan_status"),
        })

    @app.route("/api/microcenter/history/<int:item_id>")
    @login_required
    def microcenter_history(item_id: int):
        """Returns full historical price and inventory time series for a specific item."""
        item = MicrocenterItem.query.get_or_404(item_id)
        entries = (
            MicrocenterHistory.query.filter_by(item_id=item.id)
            .order_by(MicrocenterHistory.recorded_at.asc())
            .all()
        )

        return jsonify({
            "item": item.to_dict(include_history=False),
            "history": [h.to_dict() for h in entries],
            "day_over_day": item.get_day_over_day_change(),
        })

    @app.route("/api/microcenter/sync", methods=["POST"])
    @login_required
    def microcenter_sync():
        """Triggers on-demand synchronization of MicroCenter Charlotte store inventory."""
        user = get_current_user()
        try:
            result = deal_engine.sync_microcenter(notify=True)
            log_activity("MICROCENTER_SYNC", details=result.get("message"), user=user)
            if not result.get("success") and "error" not in result:
                result["error"] = result.get("message", "MicroCenter sweep failed")
            result["recent_scan_times"] = SystemSetting.get_recent_successful_runs("microcenter", limit=3)
            return jsonify(result)
        except Exception as e:
            logger.error(f"Manual MicroCenter sync failed: {e}", exc_info=True)
            return jsonify({"success": False, "error": str(e), "message": str(e)}), 500

    @app.route("/api/microcenter/item/<int:item_id>/update", methods=["POST"])
    @login_required
    def microcenter_item_update(item_id: int):
        """Updates alert configuration and target price for a MicroCenter product."""
        user = get_current_user()
        item = MicrocenterItem.query.get_or_404(item_id)
        data = request.get_json(silent=True) or {}

        if "target_price" in data:
            raw_tp = data.get("target_price")
            if raw_tp is None or str(raw_tp).strip() == "":
                item.target_price = None
            else:
                try:
                    tp = float(raw_tp)
                    item.target_price = max(0.0, tp) if tp > 0 else None
                except (ValueError, TypeError):
                    pass

        if "notify_on_price_change" in data:
            item.notify_on_price_change = bool(data.get("notify_on_price_change"))

        if "notify_on_restock" in data:
            item.notify_on_restock = bool(data.get("notify_on_restock"))

        if "notify_on_low_stock" in data:
            item.notify_on_low_stock = bool(data.get("notify_on_low_stock"))

        db.session.commit()
        log_activity(
            "CARD_UPDATE",
            details=f"Updated alert settings for MicroCenter item: {item.name} (Target: {item.target_price})",
            user=user,
        )
        return jsonify({"success": True, "item": item.to_dict()})

    @app.route("/api/microcenter/changes", methods=["GET"])
    @login_required
    def microcenter_changes():
        """Returns recent day-over-day price and stock change events across all items."""
        store_id = (request.args.get("store_id") or Config.MICROCENTER_STORE_ID).strip()
        limit = min(int(request.args.get("limit", 50)), 100)

        # Query recent history entries with non-zero changes
        history_rows = (
            db.session.query(MicrocenterHistory, MicrocenterItem)
            .join(MicrocenterItem, MicrocenterHistory.item_id == MicrocenterItem.id)
            .filter(MicrocenterItem.store_id == store_id)
            .filter(db.or_(MicrocenterHistory.price_change != 0, MicrocenterHistory.stock_change != 0))
            .order_by(MicrocenterHistory.recorded_at.desc())
            .limit(limit)
            .all()
        )

        events = []
        for hist, item in history_rows:
            events.append({
                "history_id": hist.id,
                "item_id": item.id,
                "sku": item.sku,
                "name": item.name,
                "image_url": item.image_url,
                "product_url": item.product_url,
                "price": hist.price,
                "price_change": hist.price_change,
                "price_change_percent": round((hist.price_change / (hist.price - hist.price_change)) * 100.0, 1) if (hist.price - hist.price_change) > 0 else 0.0,
                "stock_count": hist.stock_count,
                "stock_change": hist.stock_change,
                "stock_text": hist.stock_text,
                "in_stock": hist.in_stock,
                "recorded_at": hist.recorded_at.isoformat() if hist.recorded_at else None,
            })

        return jsonify({"events": events, "count": len(events)})

    # ---------------------------------------------------------
    # Routes & API: Best Buy Local Store Surveillance
    @app.route("/api/buylist/search")
    @login_required
    def buylist_search():
        """Searches Mighty Meeple buylist catalog for single card names."""
        query = (request.args.get("q") or request.args.get("keyword") or "").strip()
        if not query:
            return jsonify({"items": [], "total": 0})

        set_name = (request.args.get("set_name") or "").strip() or None
        game = (request.args.get("game") or "mtg").strip()
        try:
            limit = int(request.args.get("limit", 20))
        except (ValueError, TypeError):
            limit = 20
        try:
            offset = int(request.args.get("offset", 0))
        except (ValueError, TypeError):
            offset = 0

        res = mightymeeple_provider.search_buylist(
            query=query,
            set_name=set_name,
            game=game,
            limit=limit,
            offset=offset,
        )
        return jsonify(res)

    @app.route("/api/buylist/bulk", methods=["POST"])
    @login_required
    def buylist_bulk():
        """
        Processes a bulk manifest of card names against the Mighty Meeple buylist.
        Defaults to Lightly Played condition and Store Credit payout.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_input = data.get("cards") or data.get("raw_input") or ""
        card_names = data.get("card_names")

        if not card_names:
            if isinstance(raw_input, list):
                card_names = raw_input
            else:
                card_names = parse_bulk_card_names(str(raw_input))

        if not card_names:
            return jsonify({"error": "No valid card names found in payload."}), 400

        condition = (data.get("condition") or "Lightly Played").strip()
        payout = (data.get("payout") or "credit").strip().lower()
        finish = (data.get("finish") or "nonfoil").strip().lower()
        game = (data.get("game") or "mtg").strip()

        result = mightymeeple_provider.bulk_buylist_lookup(
            card_names=card_names,
            default_condition=condition,
            default_payout=payout,
            finish=finish,
            game=game,
        )

        log_activity(
            "BUYLIST_LOOKUP",
            details=f"Evaluated {len(card_names)} cards on buylist ({condition}, {payout.upper()})",
            user=user,
        )

        return jsonify(result)

    @app.route("/api/buylist/sets")
    @login_required
    def buylist_sets():
        """Returns valid buylist set names for the requested game."""
        game = (request.args.get("game") or "mtg").strip()
        sets = mightymeeple_provider.get_buylist_sets(game=game)
        return jsonify({"sets": sets})

    @app.route("/api/buylist/games")
    @login_required
    def buylist_games():
        """Returns supported TCG ecosystems."""
        games = mightymeeple_provider.get_supported_games()
        return jsonify({"games": games})

    # ---------------------------------------------------------
    # API Routes: Scryfall Lookups
    # ---------------------------------------------------------
    @app.route("/api/scryfall/autocomplete")
    @login_required
    def scryfall_autocomplete():
        """Card name autocomplete."""
        query = request.args.get("q", "").strip()
        if not query:
            return jsonify({"suggestions": []})
        suggestions = scryfall_provider.autocomplete(query)
        return jsonify({"suggestions": suggestions})

    @app.route("/api/scryfall/prints")
    @login_required
    def scryfall_prints():
        """Fetch all printings for a specific card name."""
        card_name = request.args.get("name", "").strip()
        if not card_name:
            return jsonify({"prints": []})
        prints = scryfall_provider.search_card_prints(card_name)
        return jsonify({"prints": prints})

    # ---------------------------------------------------------
    # API Routes: Watchlist CRUD & Price Refresh
    # ---------------------------------------------------------
    @app.route("/api/watchlist/add", methods=["POST"])
    @login_required
    def add_card():
        """Add a card to the authenticated user's watchlist and run initial price check."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip()
        is_any_version = data.get("is_any_version", False)
        set_code = (data.get("set_code") or "").strip().upper() or None
        collector_number = (data.get("collector_number") or "").strip() or None
        scryfall_id = (data.get("scryfall_id") or "").strip() or None
        image_uri = (data.get("image_uri") or "").strip() or None
        finish = (data.get("finish") or "nonfoil").strip().lower()
        target_price_raw = data.get("target_price")
        notify_mm_stock = bool(data.get("notify_mm_stock", True))
        notify_ck_stock = bool(data.get("notify_ck_stock", True))
        notify_scg_stock = bool(data.get("notify_scg_stock", True))
        notify_csi_stock = bool(data.get("notify_csi_stock", True))
        notify_gsg_stock = bool(data.get("notify_gsg_stock", True))
        notify_tof_stock = bool(data.get("notify_tof_stock", True))
        notify_mp_stock = bool(data.get("notify_mp_stock", True))
        tag = (data.get("tag") or "").strip() or None

        if not name:
            return jsonify({"error": "Card name is required."}), 400

        # If tracking Any Version, clear set_code and collector_number
        if is_any_version or not set_code or set_code == "ANY":
            set_code = None
            collector_number = None

        # Check for duplicates within user's own active watchlist
        if set_code is None:
            existing = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.name.ilike(name),
                (WatchlistItem.set_code == None) | (WatchlistItem.set_code == "") | (WatchlistItem.set_code == "ANY"),
                WatchlistItem.finish == finish,
            ).first()
            if existing:
                return jsonify({
                    "error": f"'{name}' (Any Version, {finish.capitalize()}) is already on your watchlist.",
                    "existing_id": existing.id,
                }), 409
        else:
            existing = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.name.ilike(name),
                WatchlistItem.set_code == set_code,
                WatchlistItem.collector_number == collector_number,
                WatchlistItem.finish == finish,
            ).first()
            if existing:
                return jsonify({
                    "error": f"'{name}' ({set_code} #{collector_number or '?'}, {finish.capitalize()}) is already on your watchlist.",
                    "existing_id": existing.id,
                }), 409

        # Resolve canonical info and metadata from Scryfall
        card_info = None
        try:
            card_info = scryfall_provider.get_card_named(name)
        except Exception as sf_err:
            logger.warning(f"Scryfall metadata lookup failed for '{name}': {sf_err}")

        if card_info:
            if not scryfall_id:
                scryfall_id = card_info.get("id")
            if not image_uri:
                image_uri = card_info.get("image_uri")
            type_line = card_info.get("type_line")
            colors_str = ",".join(card_info.get("colors") or []) if card_info.get("colors") is not None else None
            cid_str = ",".join(card_info.get("color_identity") or []) if card_info.get("color_identity") is not None else None
            mana_cost = card_info.get("mana_cost")
            cmc = card_info.get("cmc")
        else:
            type_line, colors_str, cid_str, mana_cost, cmc = None, None, None, None, None

        target_price = None
        if target_price_raw is not None and str(target_price_raw).strip() != "":
            try:
                target_price = round(float(target_price_raw), 2)
            except ValueError:
                return jsonify({"error": "Invalid target price value."}), 400

        new_item = WatchlistItem(
            user_id=user.id,
            name=name,
            scryfall_id=scryfall_id,
            set_code=set_code,
            collector_number=collector_number,
            image_uri=image_uri,
            finish=finish,
            type_line=type_line,
            color_identity=cid_str,
            colors=colors_str,
            mana_cost=mana_cost,
            cmc=cmc,
            target_price=target_price,
            notify_mm_stock=notify_mm_stock,
            notify_ck_stock=notify_ck_stock,
            notify_scg_stock=notify_scg_stock,
            notify_csi_stock=notify_csi_stock,
            notify_gsg_stock=notify_gsg_stock,
            notify_tof_stock=notify_tof_stock,
            notify_mp_stock=notify_mp_stock,
            tag=tag,
        )
        db.session.add(new_item)
        db.session.commit()
        new_item_id = new_item.id

        # Run initial fast-mode price poll across providers without blocking persistence
        try:
            deal_engine.poll_card(new_item, notify=True, fast_mode=True)
        except Exception as poll_err:
            logger.warning(
                f"Initial price poll failed for '{name}' (item_id={new_item_id}): {poll_err}",
                exc_info=True,
            )
            try:
                db.session.rollback()
            except Exception:
                pass
            new_item = db.session.get(WatchlistItem, new_item_id)

        if new_item is None:
            new_item = db.session.get(WatchlistItem, new_item_id)

        enrich_watchlist_items_with_binder_status([new_item], user.id)
        version_desc = "Any Version" if set_code is None else f"{set_code} #{collector_number or '?'}"
        log_activity("CARD_ADD", details=f"Registered target '{name}' ({version_desc})", user=user)
        return jsonify({
            "success": True,
            "message": f"Successfully added {name} ({version_desc}) to watchlist.",
            "card": new_item.to_dict(),
        }), 201

    @app.route("/api/watchlist/bulk-add", methods=["POST"])
    @login_required
    def bulk_add_cards():
        """
        Bulk adds multiple cards to the authenticated user's watchlist from a semicolon-separated list.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_input = data.get("cards") or data.get("raw_input") or ""
        card_names = data.get("card_names")
        if not card_names:
            if isinstance(raw_input, list):
                card_names = raw_input
            else:
                card_names = parse_bulk_card_names(str(raw_input))

        if not card_names:
            return jsonify({"error": "No valid card names provided in payload."}), 400

        finish = (data.get("finish") or "nonfoil").strip().lower()
        notify_mm_stock = bool(data.get("notify_mm_stock", True))
        notify_ck_stock = bool(data.get("notify_ck_stock", True))
        notify_scg_stock = bool(data.get("notify_scg_stock", True))
        notify_csi_stock = bool(data.get("notify_csi_stock", True))
        notify_gsg_stock = bool(data.get("notify_gsg_stock", True))
        notify_tof_stock = bool(data.get("notify_tof_stock", True))
        notify_mp_stock = bool(data.get("notify_mp_stock", True))
        target_strategy = (data.get("target_strategy") or "none").strip().lower()
        custom_target_price = data.get("target_price")
        tag = (data.get("tag") or "").strip() or None

        # Step 1: Batch resolve metadata via Scryfall collection endpoint
        found_map, not_found = scryfall_provider.get_cards_collection(card_names)

        # Fetch user's existing active watchlist items for duplicate detection
        existing_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
        existing_any_set = {
            item.name.lower()
            for item in existing_items
            if item.is_any_version and (item.finish or "nonfoil").lower() == finish
        }

        added_items = []
        added_info_pairs = []
        skipped_items = []
        failed_items = []

        for name in card_names:
            card_info = found_map.get(name.lower())
            canonical_name = card_info.get("name") if card_info else name
            c_lower = canonical_name.lower()

            # Check duplicate in user watchlist
            if c_lower in existing_any_set:
                skipped_items.append({
                    "name": canonical_name,
                    "reason": f"'{canonical_name}' ({finish.capitalize()}) is already on your watchlist."
                })
                continue

            if not card_info:
                failed_items.append({
                    "name": name,
                    "reason": "Card not identified in Scryfall database."
                })
                continue

            # Calculate target price based on selected strategy
            target_price = None
            if target_strategy == "custom" and custom_target_price is not None and str(custom_target_price).strip() != "":
                try:
                    target_price = round(float(custom_target_price), 2)
                except (ValueError, TypeError):
                    target_price = None
            elif target_strategy in ("good", "good_deal", "good_deal_10", "great", "great_deal", "great_deal_20"):
                prices = card_info.get("prices", {})
                p_val = None
                if finish == "foil":
                    p_val = prices.get("usd_foil") or prices.get("usd_etched") or prices.get("usd")
                elif finish == "etched":
                    p_val = prices.get("usd_etched") or prices.get("usd_foil") or prices.get("usd")
                else:
                    p_val = prices.get("usd") or prices.get("usd_foil")
                
                if p_val:
                    try:
                        num = float(p_val)
                        if num > 0:
                            discount = 0.80 if "great" in target_strategy else 0.90
                            target_price = round(num * discount, 2)
                    except (ValueError, TypeError):
                        target_price = None

            colors_str = ",".join(card_info.get("colors") or []) if card_info and card_info.get("colors") is not None else None
            cid_str = ",".join(card_info.get("color_identity") or []) if card_info and card_info.get("color_identity") is not None else None

            new_item = WatchlistItem(
                user_id=user.id,
                name=canonical_name,
                scryfall_id=card_info.get("id"),
                set_code=None,  # Any Version by default for bulk import
                collector_number=None,
                image_uri=card_info.get("image_uri"),
                finish=finish,
                type_line=card_info.get("type_line") if card_info else None,
                color_identity=cid_str,
                colors=colors_str,
                mana_cost=card_info.get("mana_cost") if card_info else None,
                cmc=card_info.get("cmc") if card_info else None,
                target_price=target_price,
                notify_mm_stock=notify_mm_stock,
                notify_ck_stock=notify_ck_stock,
                notify_scg_stock=notify_scg_stock,
                notify_csi_stock=notify_csi_stock,
                notify_gsg_stock=notify_gsg_stock,
                notify_tof_stock=notify_tof_stock,
                notify_mp_stock=notify_mp_stock,
                tag=tag,
            )
            db.session.add(new_item)
            added_items.append(new_item)
            added_info_pairs.append((new_item, card_info))
            existing_any_set.add(c_lower)

        if added_items:
            db.session.commit()
            added_ids = [item.id for item in added_items]

            # Immediately seed baseline TCGplayer VendorPrice from Scryfall collection data
            now_seed = utc_now()
            seeded_any = False
            for item_obj, c_info in added_info_pairs:
                prices = (c_info or {}).get("prices") or {}
                p_val = None
                if finish == "foil":
                    p_val = prices.get("usd_foil") or prices.get("usd_etched") or prices.get("usd")
                elif finish == "etched":
                    p_val = prices.get("usd_etched") or prices.get("usd_foil") or prices.get("usd")
                elif finish == "any":
                    cand_nums = []
                    for raw_p in (prices.get("usd"), prices.get("usd_foil"), prices.get("usd_etched")):
                        try:
                            if raw_p is not None and float(raw_p) > 0:
                                cand_nums.append(float(raw_p))
                        except (ValueError, TypeError):
                            pass
                    if cand_nums:
                        p_val = min(cand_nums)
                else:
                    p_val = prices.get("usd") or prices.get("usd_foil")

                if p_val is not None:
                    try:
                        num_p = round(float(p_val), 2)
                        if num_p > 0:
                            set_tag = ((c_info or {}).get("set_code") or "").upper()
                            cond = f"Market NM ({set_tag})" if set_tag else "Market NM"
                            p_url = (c_info or {}).get("tcgplayer_url") or (
                                f"https://www.tcgplayer.com/search/magic/product?q={urllib.parse.quote(item_obj.name)}"
                            )
                            db.session.add(VendorPrice(
                                watchlist_id=item_obj.id,
                                vendor_name="TCGplayer",
                                price=num_p,
                                condition=cond,
                                in_stock=True,
                                product_url=p_url,
                                search_url=p_url,
                                last_checked=now_seed,
                            ))
                            seeded_any = True
                    except (ValueError, TypeError):
                        pass

            if seeded_any:
                try:
                    db.session.commit()
                except Exception as seed_err:
                    logger.warning(f"Failed seeding baseline bulk TCGplayer prices: {seed_err}")
                    try:
                        db.session.rollback()
                    except Exception:
                        pass

            # Run initial fast-mode price poll: synchronous for tests / single card, async background for multi-card bulk imports
            if app.config.get("TESTING") or len(added_ids) <= 1:
                poll_deadline = time.monotonic() + 20.0
                had_poll_rollback = False
                for item_id in added_ids:
                    if time.monotonic() >= poll_deadline:
                        logger.info(
                            f"Bulk add fast-poll budget reached; remaining {len(added_ids)} targets will complete in background sweep."
                        )
                        break
                    item_obj = db.session.get(WatchlistItem, item_id)
                    if item_obj is None:
                        continue
                    try:
                        deal_engine.poll_card(item_obj, notify=True, fast_mode=True)
                    except Exception as e:
                        logger.error(f"Error polling new bulk item {item_obj.name}: {e}")
                        had_poll_rollback = True
                        try:
                            db.session.rollback()
                        except Exception:
                            pass

                if had_poll_rollback:
                    refetched = WatchlistItem.query.filter(WatchlistItem.id.in_(added_ids)).all()
                    by_id = {obj.id: obj for obj in refetched}
                    added_items = [by_id[i] for i in added_ids if i in by_id]
            else:
                def _bg_bulk_poll(target_ids: list[int]):
                    with app.app_context():
                        items_to_poll = WatchlistItem.query.filter(
                            WatchlistItem.id.in_(target_ids),
                            WatchlistItem.is_active.is_(True),
                        ).all()
                        deal_engine.poll_user_cards(items_to_poll, notify=True, fast_mode=True)

                threading.Thread(target=_bg_bulk_poll, args=(list(added_ids),), daemon=True).start()

        enrich_watchlist_items_with_binder_status(added_items, user.id)
        summary_msg = f"Successfully registered {len(added_items)} targets ({len(skipped_items)} skipped, {len(failed_items)} unresolved)."
        log_activity("BULK_CARD_ADD", details=f"Batch import: {len(added_items)} registered, {len(skipped_items)} skipped, {len(failed_items)} failed", user=user)

        return jsonify({
            "success": True,
            "message": summary_msg,
            "total_requested": len(card_names),
            "added_count": len(added_items),
            "skipped_count": len(skipped_items),
            "failed_count": len(failed_items),
            "added": [item.to_dict() for item in added_items],
            "skipped": skipped_items,
            "failed": failed_items,
        }), 201 if added_items else 200

    @app.route("/api/watchlist/toggle-mm-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_mm_alert(item_id):
        """Toggle Mighty Meeple stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_mm_stock" in data:
            item.notify_mm_stock = bool(data["notify_mm_stock"])
        else:
            item.notify_mm_stock = not bool(item.notify_mm_stock if item.notify_mm_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_mm_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled MM alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"Mighty Meeple in-stock alert {status_str} for {item.name}.",
            "notify_mm_stock": item.notify_mm_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/toggle-ck-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_ck_alert(item_id):
        """Toggle Card Kingdom stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_ck_stock" in data:
            item.notify_ck_stock = bool(data["notify_ck_stock"])
        else:
            item.notify_ck_stock = not bool(item.notify_ck_stock if item.notify_ck_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_ck_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled CK alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"Card Kingdom in-stock alert {status_str} for {item.name}.",
            "notify_ck_stock": item.notify_ck_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/toggle-scg-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_scg_alert(item_id):
        """Toggle Star City Games stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_scg_stock" in data:
            item.notify_scg_stock = bool(data["notify_scg_stock"])
        else:
            item.notify_scg_stock = not bool(item.notify_scg_stock if item.notify_scg_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_scg_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled SCG alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"Star City Games in-stock alert {status_str} for {item.name}.",
            "notify_scg_stock": item.notify_scg_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/toggle-csi-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_csi_alert(item_id):
        """Toggle CoolStuffInc stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_csi_stock" in data:
            item.notify_csi_stock = bool(data["notify_csi_stock"])
        else:
            item.notify_csi_stock = not bool(item.notify_csi_stock if item.notify_csi_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_csi_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled CSI alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"CoolStuffInc in-stock alert {status_str} for {item.name}.",
            "notify_csi_stock": item.notify_csi_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/toggle-gsg-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_gsg_alert(item_id):
        """Toggle Get Some Game stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_gsg_stock" in data:
            item.notify_gsg_stock = bool(data["notify_gsg_stock"])
        else:
            item.notify_gsg_stock = not bool(item.notify_gsg_stock if item.notify_gsg_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_gsg_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled GSG alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"Get Some Game in-stock alert {status_str} for {item.name}.",
            "notify_gsg_stock": item.notify_gsg_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/toggle-tof-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_tof_alert(item_id):
        """Toggle Twist of Fate Games stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_tof_stock" in data:
            item.notify_tof_stock = bool(data["notify_tof_stock"])
        else:
            item.notify_tof_stock = not bool(item.notify_tof_stock if item.notify_tof_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_tof_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled TOF alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"Twist of Fate Games in-stock alert {status_str} for {item.name}.",
            "notify_tof_stock": item.notify_tof_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/toggle-mp-alert/<int:item_id>", methods=["POST"])
    @login_required
    def toggle_mp_alert(item_id):
        """Toggle ManaPool stock alert for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        if "notify_mp_stock" in data:
            item.notify_mp_stock = bool(data["notify_mp_stock"])
        else:
            item.notify_mp_stock = not bool(item.notify_mp_stock if item.notify_mp_stock is not None else True)

        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        status_str = "ENABLED" if item.notify_mp_stock else "DISABLED"
        log_activity("CARD_UPDATE", details=f"Toggled MP alert to {status_str} for '{item.name}'", user=user)
        return jsonify({
            "message": f"ManaPool in-stock alert {status_str} for {item.name}.",
            "notify_mp_stock": item.notify_mp_stock,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/update-scope/<int:item_id>", methods=["POST"])
    @login_required
    def update_card_scope(item_id):
        """Update a card's scope between Any Version (general) and a specific print."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        is_any = data.get("is_any_version", False)
        set_code = (data.get("set_code") or "").strip().upper() or None
        collector_number = (data.get("collector_number") or "").strip() or None
        scryfall_id = (data.get("scryfall_id") or "").strip() or None
        image_uri = (data.get("image_uri") or "").strip() or None
        finish = (data.get("finish") or item.finish or "nonfoil").strip().lower()

        if is_any or not set_code or set_code == "ANY":
            item.set_code = None
            item.collector_number = None
        else:
            item.set_code = set_code
            item.collector_number = collector_number

        if scryfall_id:
            item.scryfall_id = scryfall_id
        if image_uri:
            item.image_uri = image_uri
        item.finish = finish

        db.session.commit()
        deal_engine.poll_card(item, notify=True)
        enrich_watchlist_items_with_binder_status([item], user.id)

        scope_label = "Any Version (Card in General)" if item.is_any_version else f"{item.set_code} #{item.collector_number or '?'}"
        log_activity("CARD_UPDATE", details=f"Updated scope for '{item.name}' to {scope_label}", user=user)
        return jsonify({
            "message": f"Updated tracking scope for {item.name} to {scope_label}.",
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/update-target/<int:item_id>", methods=["POST"])
    @login_required
    def update_target_price(item_id):
        """Update target price for a card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        target_price_raw = data.get("target_price")

        if target_price_raw is None or str(target_price_raw).strip() == "":
            item.target_price = None
        else:
            try:
                item.target_price = round(float(target_price_raw), 2)
            except ValueError:
                return jsonify({"error": "Invalid target price number."}), 400

        finish_changed = False
        if "finish" in data:
            raw_finish = (data.get("finish") or "").strip().lower()
            if raw_finish in ("any", "nonfoil", "foil", "etched") and raw_finish != item.finish:
                item.finish = raw_finish
                finish_changed = True

        if "notify_mm_stock" in data:
            item.notify_mm_stock = bool(data["notify_mm_stock"])

        if "notify_ck_stock" in data:
            item.notify_ck_stock = bool(data["notify_ck_stock"])

        if "notify_scg_stock" in data:
            item.notify_scg_stock = bool(data["notify_scg_stock"])

        if "notify_csi_stock" in data:
            item.notify_csi_stock = bool(data["notify_csi_stock"])

        if "notify_gsg_stock" in data:
            item.notify_gsg_stock = bool(data["notify_gsg_stock"])

        if "notify_tof_stock" in data:
            item.notify_tof_stock = bool(data["notify_tof_stock"])

        if "notify_mp_stock" in data:
            item.notify_mp_stock = bool(data["notify_mp_stock"])

        if "tag" in data:
            raw_tag = (data.get("tag") or "").strip()
            item.tag = raw_tag or None

        db.session.commit()

        # If finish variant changed, re-poll card immediately to refresh stock and prices
        if finish_changed:
            try:
                deal_engine.poll_card(item, notify=True)
            except Exception as poll_err:
                logger.warning(f"Error re-polling card after finish update for {item.name}: {poll_err}")

        enrich_watchlist_items_with_binder_status([item], user.id)
        log_activity("CARD_UPDATE", details=f"Updated target price to ${item.target_price or 'None'} and finish to '{item.finish}' for '{item.name}'", user=user)
        return jsonify({
            "message": "Target configuration committed.",
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/update-tag/<int:item_id>", methods=["POST"])
    @login_required
    def update_card_tag(item_id):
        """Update tag/category for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        raw_tag = (data.get("tag") or "").strip()
        item.tag = raw_tag or None
        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)

        tag_label = f"'{item.tag}'" if item.tag else "removed"
        log_activity("CARD_UPDATE", details=f"Updated tag to {tag_label} for '{item.name}'", user=user)
        return jsonify({
            "message": f"Target tag updated to {tag_label} for {item.name}.",
            "tag": item.tag,
            "card": item.to_dict(),
        })

    @app.route("/api/watchlist/tags", methods=["GET"])
    @login_required
    def get_watchlist_tags():
        """Returns distinct list of tags used across the authenticated user's watchlist."""
        user = get_current_user()
        tag_rows = (
            db.session.query(WatchlistItem.tag)
            .filter(WatchlistItem.user_id == user.id, WatchlistItem.is_active.is_(True), WatchlistItem.tag.isnot(None))
            .distinct()
            .all()
        )
        tags = sorted({t[0].strip() for t in tag_rows if t[0] and t[0].strip()})
        return jsonify({"tags": tags})

    @app.route("/api/watchlist/refresh/<int:item_id>", methods=["POST"])
    @login_required
    def refresh_card_price(item_id):
        """Manually trigger price refresh for a specific card."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404
        if not getattr(item, "is_active", True):
            return jsonify({"error": "Cannot poll an inactive target. Reactivate it first."}), 400

        result = deal_engine.poll_card(item, notify=True)
        enrich_watchlist_items_with_binder_status([item], user.id)
        log_activity("PRICE_REFRESH", details=f"Price refreshed for '{item.name}'", user=user)
        return jsonify({
            "message": f"Refreshed prices for {item.name}.",
            "card": item.to_dict(),
        })

    _refresh_jobs: dict[int, dict] = {}
    _refresh_jobs_lock = threading.Lock()

    @app.route("/api/watchlist/refresh-all", methods=["POST"])
    @login_required
    def refresh_all_cards():
        """Manually refresh all cards on the user's watchlist (supports ?async=1 background mode)."""
        user = get_current_user()
        user_id = user.id
        data = request.get_json(silent=True) or {}
        use_async = (
            (request.args.get("async") or "").strip().lower() in ("1", "true", "yes")
            or bool(data.get("async"))
        )

        if use_async and not app.config.get("TESTING"):
            with _refresh_jobs_lock:
                existing_job = _refresh_jobs.get(user_id)
                if existing_job and existing_job.get("status") == "running":
                    return jsonify(dict(existing_job)), 202

                total_items = WatchlistItem.query.filter_by(user_id=user_id, is_active=True).count()
                job_state = {
                    "status": "running",
                    "completed": 0,
                    "total": total_items,
                    "message": f"Scanning 0 / {total_items} targets...",
                    "error": None,
                }
                _refresh_jobs[user_id] = job_state

            def _run_refresh_job(uid: int):
                with app.app_context():
                    try:
                        u_items = WatchlistItem.query.filter_by(user_id=uid, is_active=True).all()
                        with _refresh_jobs_lock:
                            _refresh_jobs[uid]["total"] = len(u_items)

                        def _on_progress(done_cnt: int, tot_cnt: int):
                            with _refresh_jobs_lock:
                                if uid in _refresh_jobs:
                                    _refresh_jobs[uid]["completed"] = done_cnt
                                    _refresh_jobs[uid]["total"] = tot_cnt
                                    _refresh_jobs[uid]["message"] = f"Scanning {done_cnt} / {tot_cnt} targets..."

                        results = deal_engine.poll_user_cards(
                            u_items,
                            notify=True,
                            fast_mode=True,
                            progress_cb=_on_progress,
                        )
                        now = utc_now()
                        deals_found = sum(1 for s in results if s.get("is_deal"))
                        recent_times = SystemSetting.record_successful_run(
                            "registry",
                            dt=now,
                            extra_updates={
                                "last_poll_count": len(results),
                                "last_poll_deals": deals_found,
                                "last_poll_status": (
                                    f"Surveillance cycle complete: {len(results)} targets monitored, "
                                    f"{deals_found} active deals triggered."
                                ),
                            },
                        )
                        u_obj = db.session.get(User, uid)
                        log_activity("PRICE_REFRESH", details=f"Refreshed all {len(results)} targets", user=u_obj)
                        with _refresh_jobs_lock:
                            _refresh_jobs[uid] = {
                                "status": "completed",
                                "completed": len(results),
                                "total": len(u_items),
                                "message": f"Successfully refreshed {len(results)} cards.",
                                "recent_poll_times": recent_times[:3],
                                "error": None,
                            }
                    except Exception as job_err:
                        logger.error(f"Background refresh-all failed for user {uid}: {job_err}", exc_info=True)
                        with _refresh_jobs_lock:
                            _refresh_jobs[uid] = {
                                "status": "error",
                                "completed": _refresh_jobs.get(uid, {}).get("completed", 0),
                                "total": _refresh_jobs.get(uid, {}).get("total", 0),
                                "message": None,
                                "error": str(job_err),
                            }
                    finally:
                        db.session.remove()

            t = threading.Thread(target=_run_refresh_job, args=(user_id,), daemon=True)
            t.start()
            return jsonify(dict(_refresh_jobs[user_id])), 202

        items = WatchlistItem.query.filter_by(user_id=user_id, is_active=True).all()
        results = deal_engine.poll_user_cards(items, notify=True)
        now = utc_now()
        deals_found = sum(1 for s in results if s.get("is_deal"))
        recent_times = SystemSetting.record_successful_run(
            "registry",
            dt=now,
            extra_updates={
                "last_poll_count": len(results),
                "last_poll_deals": deals_found,
                "last_poll_status": (
                    f"Surveillance cycle complete: {len(results)} targets monitored, "
                    f"{deals_found} active deals triggered."
                ),
            },
        )
        log_activity("PRICE_REFRESH", details=f"Refreshed all {len(results)} targets", user=user)
        return jsonify({
            "message": f"Successfully refreshed {len(results)} cards.",
            "count": len(results),
            "recent_poll_times": recent_times[:3],
        })

    @app.route("/api/watchlist/ids", methods=["GET"])
    @login_required
    def get_watchlist_ids():
        """Returns the list of WatchlistItem IDs for the current user."""
        user = get_current_user()
        rows = WatchlistItem.query.with_entities(WatchlistItem.id).filter_by(user_id=user.id, is_active=True).order_by(WatchlistItem.id.asc()).all()
        return jsonify({"item_ids": [r[0] for r in rows], "total": len(rows)})

    @app.route("/api/watchlist/refresh-batch", methods=["POST"])
    @login_required
    def refresh_watchlist_batch():
        """Polls a small batch of WatchlistItems synchronously (Cloud Run friendly)."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_ids = data.get("item_ids") or []
        try:
            item_ids = [int(i) for i in raw_ids][:20]
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid item_ids payload."}), 400

        finalize = bool(data.get("finalize", False))
        items = []
        if item_ids:
            items = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.id.in_(item_ids),
            ).all()

        results = deal_engine.poll_user_cards(items, notify=True, fast_mode=True) if items else []

        if finalize:
            now = utc_now()
            all_user_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
            deals_found = sum(1 for it in all_user_items if it.is_deal)
            SystemSetting.record_successful_run(
                "registry",
                dt=now,
                extra_updates={
                    "last_poll_count": len(all_user_items),
                    "last_poll_deals": deals_found,
                    "last_poll_status": (
                        f"Surveillance cycle complete: {len(all_user_items)} targets monitored, "
                        f"{deals_found} active deals triggered."
                    ),
                },
            )
            log_activity("PRICE_REFRESH", details=f"Refreshed all {len(all_user_items)} targets (batched)", user=user)

        return jsonify({
            "success": True,
            "polled": len(results),
            "deals_in_batch": sum(1 for r in results if r.get("is_deal")),
        })

    @app.route("/api/watchlist/refresh-status", methods=["GET"])
    @login_required
    def refresh_all_status():
        """Returns background refresh-all job status for the current user."""
        user = get_current_user()
        with _refresh_jobs_lock:
            job = dict(_refresh_jobs.get(user.id) or {"status": "idle", "completed": 0, "total": 0})
        return jsonify(job)

    def _find_active_duplicate_watchlist_item(user_id: int, item: WatchlistItem):
        """Returns an active WatchlistItem owned by user_id that conflicts with reactivating `item`, or None."""
        if item.is_sealed and item.tcgplayer_product_id is not None:
            return WatchlistItem.query.filter(
                WatchlistItem.user_id == user_id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.id != item.id,
                WatchlistItem.tcgplayer_product_id == item.tcgplayer_product_id,
            ).first()
        if item.is_any_version:
            return WatchlistItem.query.filter(
                WatchlistItem.user_id == user_id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.id != item.id,
                WatchlistItem.name.ilike(item.name),
                (WatchlistItem.set_code == None) | (WatchlistItem.set_code == "") | (WatchlistItem.set_code == "ANY"),
                WatchlistItem.finish == (item.finish or "nonfoil"),
            ).first()
        return WatchlistItem.query.filter(
            WatchlistItem.user_id == user_id,
            WatchlistItem.is_active.is_(True),
            WatchlistItem.id != item.id,
            WatchlistItem.name.ilike(item.name),
            WatchlistItem.set_code == item.set_code,
            WatchlistItem.collector_number == item.collector_number,
            WatchlistItem.finish == (item.finish or "nonfoil"),
        ).first()

    @app.route("/api/watchlist/delete/<int:item_id>", methods=["DELETE", "POST"])
    @login_required
    def delete_card(item_id):
        """Inactivate a watchlist target (preserving history/prices) or permanently delete it when permanent=1."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        data = request.get_json(silent=True) or {}
        permanent = (
            (request.args.get("permanent") or "").strip().lower() in ("1", "true", "yes")
            or bool(data.get("permanent", False))
        )
        card_name = item.name

        if permanent:
            db.session.delete(item)
            db.session.commit()
            log_activity("CARD_DELETE", details=f"Permanently deleted target '{card_name}'", user=user)
            return jsonify({
                "message": f"Permanently deleted {card_name} from watchlist history.",
                "deleted_id": item_id,
                "permanent": True,
            })

        if getattr(item, "is_active", True):
            item.inactivate(reason="removed")
            db.session.commit()
            log_activity("CARD_DELETE", details=f"Inactivated target '{card_name}'", user=user)

        enrich_watchlist_items_with_binder_status([item], user.id)
        return jsonify({
            "message": f"Inactivated {card_name} (moved to Inactive history).",
            "deleted_id": item_id,
            "inactivated_id": item_id,
            "inactivated": True,
            "card": _serialize_watchlist_view_item(item),
        })

    @app.route("/api/watchlist/inactive", methods=["GET"])
    @login_required
    def get_inactive_watchlist():
        """Returns JSON list of inactive watchlist targets for the current user."""
        user = get_current_user()
        items = (
            WatchlistItem.query.filter_by(user_id=user.id, is_active=False)
            .order_by(WatchlistItem.inactivated_at.desc(), WatchlistItem.created_at.desc())
            .all()
        )
        enrich_watchlist_items_with_binder_status(items, user.id)
        return jsonify({
            "items": [_serialize_watchlist_view_item(item) for item in items],
            "count": len(items),
        })

    @app.route("/api/watchlist/reactivate/<int:item_id>", methods=["POST"])
    @login_required
    def reactivate_card(item_id: int):
        """Restores an inactive watchlist target back to active monitoring."""
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id:
            return jsonify({"error": "Card not found in your target registry."}), 404

        if getattr(item, "is_active", True):
            enrich_watchlist_items_with_binder_status([item], user.id)
            return jsonify({
                "success": True,
                "message": f"{item.name} is already active on your watchlist.",
                "card": _serialize_watchlist_view_item(item),
            })

        dup = _find_active_duplicate_watchlist_item(user.id, item)
        if dup:
            return jsonify({
                "error": f"'{item.name}' already has an active matching entry on your watchlist.",
                "duplicate_id": dup.id,
            }), 409

        item.reactivate()
        db.session.commit()
        enrich_watchlist_items_with_binder_status([item], user.id)
        log_activity("CARD_REACTIVATE", details=f"Reactivated target '{item.name}'", user=user)
        return jsonify({
            "success": True,
            "message": f"Reactivated {item.name} on your watchlist.",
            "card": _serialize_watchlist_view_item(item),
        })

    @app.route("/api/watchlist/bulk-reactivate", methods=["POST"])
    @login_required
    def bulk_reactivate_cards():
        """Reactivates multiple inactive watchlist targets for the current user."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        card_ids = data.get("card_ids", [])
        if not card_ids or not isinstance(card_ids, list):
            return jsonify({"error": "No target card IDs provided."}), 400

        try:
            valid_ids = [int(cid) for cid in card_ids]
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid card ID format."}), 400

        items = WatchlistItem.query.filter(
            WatchlistItem.id.in_(valid_ids),
            WatchlistItem.user_id == user.id,
            WatchlistItem.is_active.is_(False),
        ).all()
        if not items:
            return jsonify({"error": "No matching inactive cards found in your target registry."}), 404

        reactivated = []
        skipped = []
        for item in items:
            dup = _find_active_duplicate_watchlist_item(user.id, item)
            if dup:
                skipped.append({"id": item.id, "name": item.name, "reason": "Already active on watchlist."})
                continue
            item.reactivate()
            reactivated.append(item)

        if reactivated:
            db.session.commit()
            enrich_watchlist_items_with_binder_status(reactivated, user.id)
            names_summary = ", ".join(it.name for it in reactivated[:5])
            if len(reactivated) > 5:
                names_summary += f" and {len(reactivated) - 5} more"
            log_activity(
                "CARD_BULK_REACTIVATE",
                details=f"Bulk reactivated {len(reactivated)} targets: {names_summary}",
                user=user,
            )

        return jsonify({
            "success": True,
            "message": f"Reactivated {len(reactivated)} target(s)" + (f" ({len(skipped)} skipped as duplicates)." if skipped else "."),
            "reactivated_ids": [it.id for it in reactivated],
            "skipped": skipped,
            "count": len(reactivated),
            "cards": [_serialize_watchlist_view_item(it) for it in reactivated],
        })

    @app.route("/api/watchlist/acquire/<int:item_id>", methods=["POST"])
    @login_required
    def acquire_card_in_person(item_id: int):
        """
        Marks a watchlist target as acquired in person, deletes it from the watchlist,
        and optionally ingests the card into the user's physical collection inventory.
        """
        user = get_current_user()
        item = db.session.get(WatchlistItem, item_id)
        if not item or item.user_id != user.id or not getattr(item, "is_active", True):
            return jsonify({"error": "Target not found on your watchlist."}), 404

        data = request.get_json(silent=True) or {}
        add_to_inventory = bool(data.get("add_to_inventory", True))
        binder_name = (data.get("binder_name") or "In-Person Pickup").strip()
        condition = (data.get("condition") or "Near Mint").strip()
        purchase_price_raw = data.get("purchase_price")
        purchase_price = None
        if purchase_price_raw is not None and str(purchase_price_raw).strip() != "":
            try:
                purchase_price = round(float(purchase_price_raw), 2)
            except (ValueError, TypeError):
                purchase_price = None

        card_name = item.name
        card_set = item.set_code
        card_col = item.collector_number
        card_finish = item.finish or "nonfoil"
        card_scryfall_id = item.scryfall_id
        card_image = item.image_uri
        card_type = item.type_line
        card_cid = item.color_identity
        card_mana = item.mana_cost
        card_cmc = item.cmc

        inventory_card_id = None
        if add_to_inventory:
            # Check if matching card already in inventory under same binder, set, and finish
            existing_inv = UserInventoryCard.query.filter_by(
                user_id=user.id,
                name=card_name,
                set_code=card_set,
                collector_number=card_col,
                binder_name=binder_name,
                foil=card_finish,
            ).first()

            if existing_inv:
                existing_inv.quantity = (existing_inv.quantity or 1) + 1
                if purchase_price is not None:
                    existing_inv.purchase_price = purchase_price
                inventory_card_id = existing_inv.id
            else:
                new_inv = UserInventoryCard(
                    user_id=user.id,
                    name=card_name,
                    raw_name=card_name,
                    set_code=card_set,
                    collector_number=card_col,
                    scryfall_id=card_scryfall_id,
                    quantity=1,
                    foil=card_finish,
                    condition=condition,
                    purchase_price=purchase_price,
                    binder_name=binder_name,
                    type_line=card_type,
                    color_identity=card_cid,
                    mana_cost=card_mana,
                    cmc=card_cmc,
                    image_uri=card_image,
                )
                db.session.add(new_inv)
                db.session.flush()
                inventory_card_id = new_inv.id

        # Soft-inactivate from watchlist so prior settings & vendor prices remain visible in history
        item.inactivate(reason="acquired")
        db.session.commit()
        if add_to_inventory:
            inventory_manager.bump_inventory_version(user.id)

        enrich_watchlist_items_with_binder_status([item], user.id)
        msg = f"Acquired '{card_name}' in person!"
        if add_to_inventory:
            msg += f" Added to inventory binder '{binder_name}'."
        log_activity(
            "CARD_ACQUIRED_IN_PERSON",
            details=f"Acquired target '{card_name}' (Inventory: {add_to_inventory}, Binder: '{binder_name}')",
            user=user,
        )

        return jsonify({
            "success": True,
            "message": msg,
            "deleted_id": item_id,
            "inactivated": True,
            "card": _serialize_watchlist_view_item(item),
            "card_name": card_name,
            "inventory_added": add_to_inventory,
            "inventory_card_id": inventory_card_id,
            "inventory_item_id": inventory_card_id,
        })

    @app.route("/api/watchlist/bulk-delete", methods=["POST"])
    @login_required
    def bulk_delete_cards():
        """Inactivate multiple cards (preserving history/prices) or permanently delete when permanent=True."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        card_ids = data.get("card_ids", [])
        if not card_ids or not isinstance(card_ids, list):
            return jsonify({"error": "No target card IDs provided."}), 400

        try:
            valid_ids = [int(cid) for cid in card_ids]
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid card ID format."}), 400

        permanent = bool(data.get("permanent", False))
        query = WatchlistItem.query.filter(
            WatchlistItem.id.in_(valid_ids),
            WatchlistItem.user_id == user.id,
        )
        if not permanent:
            query = query.filter(WatchlistItem.is_active.is_(True))
        items = query.all()

        if not items:
            return jsonify({"error": "No matching cards found in your target registry."}), 404

        deleted_ids = [item.id for item in items]
        deleted_names = [item.name for item in items]
        names_summary = ", ".join(deleted_names[:5])
        if len(deleted_names) > 5:
            names_summary += f" and {len(deleted_names) - 5} more"

        if permanent:
            for item in items:
                db.session.delete(item)
            db.session.commit()
            log_activity(
                "CARD_BULK_DELETE",
                details=f"Bulk permanently deleted {len(deleted_ids)} targets: {names_summary}",
                user=user,
            )
            return jsonify({
                "message": f"Successfully permanently deleted {len(deleted_ids)} target(s) from watchlist history.",
                "deleted_ids": deleted_ids,
                "permanent": True,
                "count": len(deleted_ids),
            })

        for item in items:
            item.inactivate(reason="removed")

        db.session.commit()
        enrich_watchlist_items_with_binder_status(items, user.id)

        log_activity(
            "CARD_BULK_DELETE",
            details=f"Bulk removed {len(deleted_ids)} targets (inactivated): {names_summary}",
            user=user,
        )

        return jsonify({
            "message": f"Successfully inactivated {len(deleted_ids)} target(s) (moved to Inactive history).",
            "deleted_ids": deleted_ids,
            "inactivated_ids": deleted_ids,
            "inactivated": True,
            "count": len(deleted_ids),
            "cards": [_serialize_watchlist_view_item(it) for it in items],
        })

    @app.route("/api/watchlist/bulk-tag", methods=["POST"])
    @login_required
    def bulk_tag_cards():
        """Update or clear tags for multiple cards in user's watchlist."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        card_ids = data.get("card_ids", [])
        if not card_ids or not isinstance(card_ids, list):
            return jsonify({"error": "No target card IDs provided."}), 400

        try:
            valid_ids = [int(cid) for cid in card_ids]
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid card ID format."}), 400

        items = WatchlistItem.query.filter(
            WatchlistItem.id.in_(valid_ids),
            WatchlistItem.user_id == user.id,
        ).all()

        if not items:
            return jsonify({"error": "No matching cards found in your target registry."}), 404

        raw_tag = (data.get("tag") or "").strip()
        new_tag = raw_tag or None

        for item in items:
            item.tag = new_tag

        db.session.commit()
        enrich_watchlist_items_with_binder_status(items, user.id)

        tag_label = f"'{new_tag}'" if new_tag else "cleared"
        log_activity(
            "CARD_BULK_TAG",
            details=f"Updated tag to {tag_label} for {len(items)} targets",
            user=user,
        )

        return jsonify({
            "message": f"Updated tag to {tag_label} for {len(items)} target(s).",
            "updated_ids": [item.id for item in items],
            "cards": [item.to_dict() for item in items],
            "tag": new_tag,
            "count": len(items),
        })

    def _get_user_gmail_imap_credentials(user: User) -> Tuple[str, str, str]:
        """Returns (email_address, app_password, source) for Gmail IMAP order fetching."""
        user_email_key = f"gmail_imap_email_{user.id}" if user else "gmail_imap_email"
        user_pw_key = f"gmail_imap_app_password_{user.id}" if user else "gmail_imap_app_password"

        db_email = (SystemSetting.get_val(user_email_key) or SystemSetting.get_val("gmail_imap_email") or "").strip()
        db_pw = (SystemSetting.get_val(user_pw_key) or SystemSetting.get_val("gmail_imap_app_password") or "").strip()
        if db_pw:
            return (db_email or (user.email if user else ""), db_pw, "db")

        env_email = (app.config.get("GMAIL_IMAP_EMAIL") or os.getenv("GMAIL_IMAP_EMAIL") or "").strip()
        env_pw = (app.config.get("GMAIL_IMAP_APP_PASSWORD") or os.getenv("GMAIL_IMAP_APP_PASSWORD") or "").strip()
        if env_pw:
            return (env_email or (user.email if user else ""), env_pw, "env")

        return ((user.email if user else ""), "", "none")

    def _match_watchlist_items_for_purchased(
        user_id: int,
        purchased_items: List[Dict[str, Any]],
    ) -> Tuple[List[WatchlistItem], Dict[int, Dict[str, Any]], List[Dict[str, Any]]]:
        """
        Deterministically matches parsed TCGplayer purchased items against the user's
        WatchlistItem registry by card name (including parenthetical aliases like
        'Hadoken (Lightning Bolt)'), ignoring set/collector number/finish.
        Returns: (matched_model_objects, matched_targets_dict_by_id, unmatched_items)
        """
        if not user_id or not purchased_items:
            return [], {}, list(purchased_items or [])

        user_targets = WatchlistItem.query.filter_by(user_id=user_id, is_active=True).all()
        matched_models: Dict[int, WatchlistItem] = {}
        matched_targets: Dict[int, Dict[str, Any]] = {}
        unmatched_purchases: List[Dict[str, Any]] = []

        for p in purchased_items:
            c_name = (p.get("card_name") or p.get("name") or "").strip()
            raw_name = (p.get("raw_name") or c_name).strip()
            alias_name = extract_parenthetical_alias(raw_name)
            candidate_names = [n for n in (c_name, alias_name) if n]

            p_matched = False
            for target in user_targets:
                if any(card_names_match(cand, target.name) for cand in candidate_names):
                    p_matched = True
                    matched_models[target.id] = target
                    if target.id not in matched_targets:
                        matched_targets[target.id] = {
                            "id": target.id,
                            "name": target.name,
                            "set_code": target.set_code or "",
                            "collector_number": target.collector_number or "",
                            "tag": target.tag,
                            "finish": target.finish or "nonfoil",
                            "target_price": target.target_price,
                            "lowest_in_stock_price": target.lowest_in_stock_price,
                            "is_deal": target.is_deal,
                            "purchased_qty": int(p.get("quantity") or 1),
                            "purchased_raw_name": raw_name,
                            "purchased_set": p.get("set_name") or "",
                            "purchased_condition": p.get("condition") or "",
                            "purchased_finish": p.get("finish") or "nonfoil",
                            "order_number": p.get("order_number") or "",
                            "seller": p.get("seller") or "",
                            "order_date": p.get("order_date") or "",
                            "package_index": int(p.get("package_index") or 0),
                        }
                    else:
                        matched_targets[target.id]["purchased_qty"] += int(p.get("quantity") or 1)

            if not p_matched:
                unmatched_purchases.append(dict(p))

        return list(matched_models.values()), matched_targets, unmatched_purchases

    def _compute_order_fingerprint_from_model(order: TCGPlayerOrder) -> str:
        if order.package_fingerprint:
            return order.package_fingerprint
        return compute_package_fingerprint(order.get_items())

    def _build_card_counter_from_items(items: List[Dict[str, Any]]) -> Counter:
        c: Counter = Counter()
        for it in items or []:
            if not isinstance(it, dict):
                continue
            name = (it.get("card_name") or it.get("name") or it.get("raw_name") or "").strip()
            if not name:
                continue
            norm = normalize_card_name(name).lower().strip()
            if norm:
                c[norm] += max(1, int(it.get("quantity") or 1))
        return c

    def _parse_order_date_safe(date_str: Optional[str], fallback_dt: Optional[datetime] = None) -> Optional[datetime]:
        s = (date_str or "").strip()
        if s:
            for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
                try:
                    return datetime.strptime(s.replace("  ", " "), fmt).replace(tzinfo=timezone.utc)
                except Exception:
                    continue
        if fallback_dt is not None:
            if fallback_dt.tzinfo is None:
                return fallback_dt.replace(tzinfo=timezone.utc)
            return fallback_dt
        return None

    def _orders_within_window(d1: Optional[datetime], d2: Optional[datetime], max_days: int = 14) -> bool:
        if d1 is None or d2 is None:
            return True
        return abs((d1 - d2).total_seconds()) <= max_days * 86400

    def _match_existing_tcg_order(
        candidate: Dict[str, Any],
        existing_orders: List[TCGPlayerOrder],
        fetched_counts_by_num: Optional[Dict[str, int]] = None,
    ) -> Tuple[Optional[TCGPlayerOrder], str]:
        """
        Matches a fetched/pasted package candidate against existing TCGPlayerOrder records.
        Returns: (matched_order, match_kind) where match_kind is:
        'exact' | 'shipping_update' | 'shipping_split' | 'none'
        """
        if not existing_orders:
            return None, "none"

        cand_ord = (candidate.get("order_number") or "").strip().upper()
        cand_parent = (candidate.get("parent_order_number") or extract_parent_order_number(cand_ord)).strip().upper()
        cand_sel = (candidate.get("seller_summary") or candidate.get("seller") or "").strip()
        cand_sel_low = cand_sel.lower()
        cand_fp = candidate.get("package_fingerprint") or compute_package_fingerprint(candidate.get("items") or [])
        cand_dt = _parse_order_date_safe(candidate.get("order_date_str") or candidate.get("order_date"))
        if not cand_dt and candidate.get("order_timestamp"):
            try:
                cand_dt = datetime.fromisoformat(str(candidate["order_timestamp"]))
                if cand_dt.tzinfo is None:
                    cand_dt = cand_dt.replace(tzinfo=timezone.utc)
            except Exception:
                cand_dt = None

        cand_msg_ids = set()
        if candidate.get("email_message_id"):
            cand_msg_ids.add(str(candidate["email_message_id"]).strip())
        for m in candidate.get("source_message_ids") or []:
            if m:
                cand_msg_ids.add(str(m).strip())

        db_ord_counts: Counter = Counter(
            (o.order_number or "").strip().upper() for o in existing_orders if o.order_number
        )

        matched_ord: Optional[TCGPlayerOrder] = None

        # 1. Exact email_message_id match
        if cand_msg_ids:
            for o in existing_orders:
                if o.email_message_id and o.email_message_id.strip() in cand_msg_ids:
                    matched_ord = o
                    break

        # 2. Exact (order_number, non-generic seller) match
        if matched_ord is None and cand_ord and not _is_generic_seller(cand_sel):
            for o in existing_orders:
                if (o.order_number or "").strip().upper() == cand_ord and (o.seller_summary or "").strip().lower() == cand_sel_low:
                    matched_ord = o
                    break

        # 3. Package fingerprint match with compatible order / parent order / ±14 day lifecycle window
        if matched_ord is None and cand_fp:
            for o in existing_orders:
                o_fp = _compute_order_fingerprint_from_model(o)
                if o_fp != cand_fp:
                    continue
                o_num = (o.order_number or "").strip().upper()
                o_par = (o.parent_order_number or extract_parent_order_number(o_num)).strip().upper()
                o_dt = _parse_order_date_safe(o.order_date_str, o.created_at)
                same_ord = bool(cand_ord and o_num and cand_ord == o_num)
                same_par = bool(cand_parent and o_par and cand_parent == o_par and not _is_generic_order_number(cand_parent))
                gen_ord = _is_generic_order_number(cand_ord) or _is_generic_order_number(o_num)
                if same_ord or same_par or gen_ord or _orders_within_window(cand_dt, o_dt, max_days=14):
                    matched_ord = o
                    break

        # 4. Single-package exact order_number match
        if matched_ord is None and cand_ord and not _is_generic_order_number(cand_ord):
            f_cnt = (fetched_counts_by_num or {}).get(cand_ord, 1)
            if db_ord_counts.get(cand_ord, 0) == 1 and f_cnt == 1:
                matched_ord = next(
                    (o for o in existing_orders if (o.order_number or "").strip().upper() == cand_ord),
                    None,
                )

        if matched_ord is not None:
            cand_shipped = candidate.get("detected_status") == "shipped" or bool(candidate.get("tracking_number"))
            has_new_tracking = bool(candidate.get("tracking_number")) and candidate.get("tracking_number") != (matched_ord.tracking_number or "")
            has_better_seller = _is_generic_seller(matched_ord.seller_summary or "") and not _is_generic_seller(cand_sel)
            if matched_ord.status == "ordered" and (cand_shipped or has_new_tracking or has_better_seller):
                return matched_ord, "shipping_update"
            if matched_ord.status == "shipped" and (has_new_tracking or has_better_seller):
                return matched_ord, "shipping_update"
            return matched_ord, "exact"

        # 5. Subset Shipping Split: shipping email matches a subset of an existing unshipped 'ordered' DB row
        cand_is_ship = candidate.get("detected_status") == "shipped" or bool(candidate.get("tracking_number"))
        cand_counter = _build_card_counter_from_items(candidate.get("items") or [])
        if cand_is_ship and cand_counter:
            for o in existing_orders:
                if o.status != "ordered":
                    continue
                o_num = (o.order_number or "").strip().upper()
                o_par = (o.parent_order_number or extract_parent_order_number(o_num)).strip().upper()
                o_dt = _parse_order_date_safe(o.order_date_str, o.created_at)
                same_ord = bool(cand_ord and o_num and cand_ord == o_num)
                same_par = bool(cand_parent and o_par and cand_parent == o_par and not _is_generic_order_number(cand_parent))
                if not (same_ord or same_par or _orders_within_window(cand_dt, o_dt, max_days=14)):
                    continue
                o_counter = _build_card_counter_from_items(o.get_items())
                if sum(cand_counter.values()) < sum(o_counter.values()) and all(
                    o_counter[k] >= qty for k, qty in cand_counter.items()
                ):
                    return o, "shipping_split"

        return None, "none"

    def _apply_shipping_update_to_order(order: TCGPlayerOrder, pkg: Dict[str, Any]) -> bool:
        """Applies shipping status, tracking info, and real seller name to an existing order without downgrading completed orders."""
        changed = False
        new_sel = (pkg.get("seller_summary") or pkg.get("seller") or "").strip()
        if new_sel and _is_generic_seller(order.seller_summary or "") and not _is_generic_seller(new_sel):
            order.seller_summary = new_sel
            changed = True

        new_ord = (pkg.get("order_number") or "").strip()
        if new_ord and _is_generic_order_number(order.order_number or "") and not _is_generic_order_number(new_ord):
            order.order_number = new_ord
            changed = True

        if not order.parent_order_number:
            par = pkg.get("parent_order_number") or extract_parent_order_number(order.order_number or "")
            if par:
                order.parent_order_number = par
                changed = True

        if not order.package_fingerprint:
            fp = pkg.get("package_fingerprint") or compute_package_fingerprint(order.get_items())
            if fp:
                order.package_fingerprint = fp
                changed = True

        if not order.email_message_id and pkg.get("email_message_id"):
            order.email_message_id = pkg["email_message_id"]
            changed = True

        for attr in ("carrier", "tracking_number", "tracking_url"):
            val = (pkg.get(attr) or "").strip()
            if val and not getattr(order, attr):
                setattr(order, attr, val)
                changed = True

        if order.tracking_number and not order.tracking_url:
            order.tracking_url = _build_tracking_url(order.carrier or "", order.tracking_number)
            changed = True

        if order.total_price is None and pkg.get("total_price") is not None:
            order.total_price = pkg["total_price"]
            changed = True

        if order.status == "ordered" and (pkg.get("detected_status") == "shipped" or bool(pkg.get("tracking_number"))):
            order.status = "shipped"
            if not order.shipped_at:
                ship_ts = pkg.get("shipped_at")
                if ship_ts:
                    try:
                        order.shipped_at = datetime.fromisoformat(str(ship_ts))
                    except Exception:
                        order.shipped_at = utc_now()
                else:
                    order.shipped_at = utc_now()
            changed = True

        return changed

    def _split_shipped_subset_from_order(
        parent_order: TCGPlayerOrder,
        pkg: Dict[str, Any],
        user_id: int,
    ) -> TCGPlayerOrder:
        """
        Splits a newly shipped subset package out of an existing unshipped 'ordered' parent order,
        creating the shipped package without adding duplicate cards to the 'Ordered' binder.
        """
        shipped_items = list(pkg.get("items") or [])
        subtract_counter = _build_card_counter_from_items(shipped_items)
        parent_items = parent_order.get_items()

        remaining_items: List[Dict[str, Any]] = []
        for it in parent_items:
            if not isinstance(it, dict):
                continue
            name = (it.get("card_name") or it.get("name") or it.get("raw_name") or "").strip()
            norm = normalize_card_name(name).lower().strip()
            qty = max(1, int(it.get("quantity") or 1))
            avail = subtract_counter.get(norm, 0)
            if avail > 0:
                take = min(qty, avail)
                subtract_counter[norm] -= take
                left = qty - take
                if left > 0:
                    it_copy = dict(it)
                    it_copy["quantity"] = left
                    remaining_items.append(it_copy)
            else:
                remaining_items.append(it)

        if not remaining_items:
            db.session.delete(parent_order)
        else:
            parent_order.items_json = json.dumps(remaining_items)
            parent_order.total_quantity = sum(max(1, int(x.get("quantity") or 1)) for x in remaining_items)
            parent_order.unique_cards_count = len(remaining_items)
            parent_order.package_fingerprint = compute_package_fingerprint(remaining_items)

        o_num = (pkg.get("order_number") or "").strip() or parent_order.order_number
        p_num = pkg.get("parent_order_number") or extract_parent_order_number(o_num)
        s_name = (pkg.get("seller_summary") or pkg.get("seller") or "").strip() or "TCGplayer Marketplace"
        ship_ts_dt = utc_now()
        if pkg.get("shipped_at"):
            try:
                ship_ts_dt = datetime.fromisoformat(str(pkg["shipped_at"]))
            except Exception:
                pass

        new_shipped = TCGPlayerOrder(
            user_id=user_id,
            order_number=o_num,
            parent_order_number=p_num,
            package_fingerprint=pkg.get("package_fingerprint") or compute_package_fingerprint(shipped_items),
            email_message_id=pkg.get("email_message_id") or None,
            order_date_str=pkg.get("order_date_str") or parent_order.order_date_str,
            seller_summary=s_name,
            source="gmail_imap",
            status="shipped",
            target_binder_name=parent_order.target_binder_name or "Acquired",
            carrier=pkg.get("carrier") or None,
            tracking_number=pkg.get("tracking_number") or None,
            tracking_url=pkg.get("tracking_url") or None,
            total_price=pkg.get("total_price"),
            total_quantity=sum(max(1, int(x.get("quantity") or 1)) for x in shipped_items),
            unique_cards_count=len(shipped_items),
            items_json=json.dumps(shipped_items),
            shipped_at=ship_ts_dt,
        )
        db.session.add(new_shipped)
        db.session.flush()
        return new_shipped

    def _import_and_reconcile_tcgplayer_orders(
        user: User,
        raw_text: str = "",
        purchased_items: Optional[List[Dict[str, Any]]] = None,
        add_to_inventory: bool = True,
        track_order: bool = True,
        inventory_mode: str = "ordered",
        target_binder_name: str = "Acquired",
        order_metadata: Optional[Dict[str, Any]] = None,
        explicit_target_ids: Optional[List[int]] = None,
        auto_remove_watchlist: bool = True,
        packages: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[Dict[str, Any], int]:
        """
        Deterministic 1-step TCGplayer order import & watchlist reconciliation:
        1. Parses raw_text (or accepts pre-parsed packages/purchased_items) with zero AI/Gemini calls.
        2. Automatically deletes matching WatchlistItem rows (and cascaded VendorPrice rows).
        3. Idempotently logs new order packages to TCGPlayerOrder (never downgrading completed orders
           and matching via Message-ID, Order+Seller, Fingerprint, or Shipping Split) and adds cards
           to UserInventoryCard.
        Returns: (response_payload, http_status)
        """
        items_list: List[Dict[str, Any]] = list(purchased_items or [])
        order_groups: List[Dict[str, Any]] = []
        pkg_buckets: List[Dict[str, Any]] = []

        if packages:
            for pkg_idx, pkg in enumerate(packages):
                pkg_items = list(pkg.get("items") or [])
                if not pkg_items:
                    continue
                items_list.extend(pkg_items)
                pkg_buckets.append({
                    "order_number": (pkg.get("order_number") or "").strip(),
                    "parent_order_number": (pkg.get("parent_order_number") or "").strip(),
                    "package_fingerprint": (pkg.get("package_fingerprint") or compute_package_fingerprint(pkg_items)),
                    "seller": (pkg.get("seller_summary") or pkg.get("seller") or "").strip(),
                    "order_date": (pkg.get("order_date_str") or pkg.get("order_date") or "").strip(),
                    "order_timestamp": pkg.get("order_timestamp"),
                    "email_message_id": pkg.get("email_message_id"),
                    "source_message_ids": pkg.get("source_message_ids") or [],
                    "detected_status": pkg.get("detected_status") or "ordered",
                    "carrier": pkg.get("carrier") or "",
                    "tracking_number": pkg.get("tracking_number") or "",
                    "tracking_url": pkg.get("tracking_url") or "",
                    "shipped_at": pkg.get("shipped_at"),
                    "total_price": pkg.get("total_price"),
                    "package_index": pkg_idx,
                    "items": pkg_items,
                })

        if not items_list and raw_text and str(raw_text).strip():
            package_groups = TCGPlayerPurchaseParser.parse_into_packages(str(raw_text))
            for pkg_idx, grp in enumerate(package_groups):
                grp_items = [it.to_dict() for it in grp.get("items", [])]
                items_list.extend(grp_items)
                if grp_items:
                    priced = [float(x["price"]) * max(1, int(x.get("quantity") or 1)) for x in grp_items if x.get("price") is not None]
                    order_groups.append({
                        "package_index": pkg_idx,
                        "order_number": grp.get("order_number") or "",
                        "seller": grp.get("seller") or "TCGplayer Marketplace",
                        "order_date": grp.get("order_date") or "",
                        "unique_cards_count": len(grp_items),
                        "total_quantity": sum(max(1, int(x.get("quantity") or 1)) for x in grp_items),
                        "cards": grp_items,
                    })
                    pkg_buckets.append({
                        "order_number": (grp.get("order_number") or "").strip(),
                        "parent_order_number": (grp.get("parent_order_number") or "").strip(),
                        "package_fingerprint": grp.get("package_fingerprint") or compute_package_fingerprint(grp_items),
                        "seller": (grp.get("seller") or "").strip(),
                        "order_date": (grp.get("order_date") or "").strip(),
                        "detected_status": grp.get("detected_status") or "ordered",
                        "total_price": round(sum(priced), 2) if priced else None,
                        "package_index": pkg_idx,
                        "items": grp_items,
                    })

        if not items_list and not explicit_target_ids:
            return ({
                "error": "No valid TCGplayer card purchases could be parsed from the provided input.",
                "suggestion": "Paste rows in format: 'Qty Description' (e.g. '1 Magic - Set Name - Card Name - Near Mint')",
            }, 400)

        # 1. Resolve WatchlistItems to remove (explicit IDs + automatic name matches)
        targets_to_delete: Dict[int, WatchlistItem] = {}
        if explicit_target_ids:
            explicit_items = WatchlistItem.query.filter(
                WatchlistItem.id.in_(explicit_target_ids),
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
            ).all()
            if not explicit_items and not ((add_to_inventory or track_order) and items_list):
                return ({"error": "No matching targets found in your registry."}, 404)
            for item in explicit_items:
                targets_to_delete[item.id] = item

        if auto_remove_watchlist and items_list:
            matched_models, _, _ = _match_watchlist_items_for_purchased(user.id, items_list)
            for item in matched_models:
                targets_to_delete[item.id] = item

        deleted_ids: List[int] = []
        deleted_names: List[str] = []
        for item in targets_to_delete.values():
            deleted_ids.append(item.id)
            deleted_names.append(item.name)
            item.inactivate(reason="purchased")

        # 2. Group purchased items by package and log orders/inventory
        inv_mode = (inventory_mode or "ordered").strip().lower()
        if inv_mode not in ("ordered", "completed"):
            inv_mode = "ordered"
        target_binder = (target_binder_name or "Acquired").strip() or "Acquired"
        effective_binder = "Ordered" if inv_mode == "ordered" else target_binder
        order_status = "ordered" if inv_mode == "ordered" else "completed"
        meta = order_metadata or {}

        inventory_added = 0
        created_orders: List[Dict[str, Any]] = []
        skipped_existing_packages = 0
        updated_existing_packages = 0
        split_packages_count = 0

        if (add_to_inventory or track_order) and items_list:
            base_ord_num = (
                (meta.get("order_number") or "").strip()
                or f"ORD-{utc_now().strftime('%Y%m%d-%H%M%S')}"
            )
            default_seller = (meta.get("seller_summary") or "").strip() or "TCGplayer Marketplace"
            default_date_str = (meta.get("order_date_str") or "").strip() or utc_now().strftime("%b %d, %Y")

            if not pkg_buckets:
                bucket_index_by_key: Dict[Tuple[str, str, int], int] = {}
                for p in items_list:
                    p_ord = (p.get("order_number") or "").strip()
                    p_sel = (p.get("seller") or p.get("seller_summary") or "").strip()
                    p_date = (p.get("order_date") or "").strip()
                    p_pkg_idx = int(p.get("package_index") or 0)
                    key = (p_ord, p_sel, p_pkg_idx)
                    if key not in bucket_index_by_key:
                        bucket_index_by_key[key] = len(pkg_buckets)
                        pkg_buckets.append({
                            "order_number": p_ord,
                            "seller": p_sel,
                            "order_date": p_date,
                            "package_index": p_pkg_idx,
                            "items": [p],
                        })
                    else:
                        pkg_buckets[bucket_index_by_key[key]]["items"].append(p)

            existing_orders = TCGPlayerOrder.query.filter_by(user_id=user.id).all()
            fetched_counts_by_num: Counter = Counter(
                (b.get("order_number") or "").strip().upper()
                for b in pkg_buckets
                if b.get("order_number")
            )

            items_for_inventory: List[Dict[str, Any]] = []
            total_buckets = len(pkg_buckets)
            for b_idx, bucket in enumerate(pkg_buckets, start=1):
                o_items = bucket["items"]
                o_num = bucket["order_number"]
                if not o_num:
                    o_num = f"{base_ord_num}-P{b_idx}" if total_buckets > 1 else base_ord_num
                p_num = bucket.get("parent_order_number") or extract_parent_order_number(o_num)
                fp = bucket.get("package_fingerprint") or compute_package_fingerprint(o_items)

                s_name = bucket["seller"]
                if not s_name:
                    s_name = f"Marketplace Seller ({fp[:6].upper() or b_idx})" if (total_buckets > 1 and default_seller == "TCGplayer Marketplace") else default_seller

                o_date = bucket["order_date"] or default_date_str
                total_qty = sum(max(1, int(x.get("quantity") or 1)) for x in o_items)
                priced = [float(x["price"]) * max(1, int(x.get("quantity") or 1)) for x in o_items if x.get("price") is not None]
                b_total_price = bucket.get("total_price") if bucket.get("total_price") is not None else (round(sum(priced), 2) if priced else None)

                msg_id = bucket.get("email_message_id") or meta.get("email_message_id")
                if msg_id and not bucket.get("email_message_id") and total_buckets > 1:
                    msg_id = f"{msg_id}#pkg{b_idx}"

                cand_dict = {
                    "order_number": o_num,
                    "parent_order_number": p_num,
                    "package_fingerprint": fp,
                    "seller_summary": s_name,
                    "order_date_str": o_date,
                    "order_timestamp": bucket.get("order_timestamp"),
                    "email_message_id": msg_id,
                    "source_message_ids": bucket.get("source_message_ids") or ([msg_id] if msg_id else []),
                    "detected_status": bucket.get("detected_status") or ("shipped" if bucket.get("tracking_number") else "ordered"),
                    "carrier": bucket.get("carrier") or "",
                    "tracking_number": bucket.get("tracking_number") or "",
                    "tracking_url": bucket.get("tracking_url") or "",
                    "shipped_at": bucket.get("shipped_at"),
                    "total_price": b_total_price,
                    "items": o_items,
                }

                matched_ord, match_kind = _match_existing_tcg_order(cand_dict, existing_orders, fetched_counts_by_num)

                if match_kind == "shipping_split" and matched_ord is not None:
                    split_ord = _split_shipped_subset_from_order(matched_ord, cand_dict, user.id)
                    existing_orders.append(split_ord)
                    split_packages_count += 1
                    created_orders.append(split_ord.to_dict())
                elif matched_ord is not None:
                    skipped_existing_packages += 1
                    if _apply_shipping_update_to_order(matched_ord, cand_dict):
                        updated_existing_packages += 1
                    # Never downgrade completed or partial orders
                    if order_status == "completed" and matched_ord.status != "completed":
                        move_items = [
                            {**it, "quantity": max(0, int(it.get("quantity") or 1) - int(it.get("received_qty") or 0))}
                            for it in matched_ord.get_items()
                            if max(0, int(it.get("quantity") or 1) - int(it.get("received_qty") or 0)) > 0
                        ]
                        if move_items:
                            inventory_manager.complete_order_cards_in_binder(
                                user_id=user.id,
                                order_items=move_items,
                                destination_binder=target_binder,
                            )
                        matched_ord.status = "completed"
                        matched_ord.target_binder_name = target_binder
                        if not matched_ord.completed_at:
                            matched_ord.completed_at = utc_now()
                    created_orders.append(matched_ord.to_dict())
                else:
                    items_for_inventory.extend(o_items)
                    eff_status = order_status
                    ship_dt = None
                    if inv_mode == "ordered" and (cand_dict["detected_status"] == "shipped" or cand_dict["tracking_number"]):
                        eff_status = "shipped"
                        if cand_dict.get("shipped_at"):
                            try:
                                ship_dt = datetime.fromisoformat(str(cand_dict["shipped_at"]))
                            except Exception:
                                ship_dt = utc_now()
                        else:
                            ship_dt = utc_now()

                    new_ord = TCGPlayerOrder(
                        user_id=user.id,
                        order_number=o_num,
                        parent_order_number=p_num,
                        package_fingerprint=fp,
                        email_message_id=msg_id,
                        order_date_str=o_date,
                        seller_summary=s_name,
                        source=meta.get("source") or "manual_paste",
                        status=eff_status,
                        target_binder_name=target_binder,
                        carrier=cand_dict["carrier"] or None,
                        tracking_number=cand_dict["tracking_number"] or None,
                        tracking_url=cand_dict["tracking_url"] or None,
                        total_price=b_total_price,
                        total_quantity=total_qty,
                        unique_cards_count=len(o_items),
                        items_json=json.dumps(o_items),
                        shipped_at=ship_dt,
                        completed_at=utc_now() if eff_status == "completed" else None,
                    )
                    db.session.add(new_ord)
                    db.session.flush()
                    existing_orders.append(new_ord)
                    created_orders.append(new_ord.to_dict())

            if items_for_inventory:
                inventory_added = inventory_manager.add_ordered_cards_to_binder(
                    user_id=user.id,
                    purchased_items=items_for_inventory,
                    binder_name=effective_binder,
                )

            if not order_groups:
                order_groups = [
                    {
                        "package_index": idx,
                        "order_number": o["order_number"],
                        "seller": o["seller_summary"],
                        "order_date": o["order_date_str"],
                        "status": o["status"],
                        "tracking_number": o.get("tracking_number", ""),
                        "tracking_url": o.get("tracking_url", ""),
                        "unique_cards_count": o["unique_cards_count"],
                        "total_quantity": o["total_quantity"],
                        "cards": o["items"],
                    }
                    for idx, o in enumerate(created_orders)
                ]

        db.session.commit()

        names_summary = ", ".join(deleted_names[:5])
        if len(deleted_names) > 5:
            names_summary += f" and {len(deleted_names) - 5} more"

        details_msg = f"Imported TCGplayer order: removed {len(deleted_ids)} watchlist target(s)"
        if names_summary:
            details_msg += f" [{names_summary}]"
        if inventory_added > 0:
            details_msg += f" and added {inventory_added} item(s) to '{effective_binder}' binder"
        if updated_existing_packages > 0:
            details_msg += f" and updated {updated_existing_packages} existing shipment(s)"

        log_activity(
            "PURCHASE_RECONCILIATION",
            details=details_msg,
            user=user,
        )

        msg_parts = []
        if deleted_ids:
            msg_parts.append(f"removed {len(deleted_ids)} card(s) from watchlist")
        if inventory_added:
            msg_parts.append(f"logged {inventory_added} item(s) to '{effective_binder}' binder")
        if updated_existing_packages:
            msg_parts.append(f"updated {updated_existing_packages} shipment(s)")
        if split_packages_count:
            msg_parts.append(f"split {split_packages_count} shipped package(s)")
        elif created_orders and skipped_existing_packages == len(created_orders) and not updated_existing_packages:
            msg_parts.append(f"synced {len(created_orders)} existing order(s)")
        final_msg = "Successfully " + " and ".join(msg_parts) + "." if msg_parts else "Order import complete."

        total_qty_all = sum(max(1, int(x.get("quantity") or 1)) for x in items_list)
        return ({
            "success": True,
            "message": final_msg,
            "deleted_ids": deleted_ids,
            "deleted_names": deleted_names,
            "deleted_count": len(deleted_ids),
            "inventory_added_count": inventory_added,
            "updated_existing_count": updated_existing_packages,
            "split_packages_count": split_packages_count,
            "binder_name": effective_binder,
            "order_status": order_status,
            "orders": created_orders,
            "order_groups": order_groups,
            "packages_count": len(created_orders) or len(order_groups),
            "total_purchased_lines": len(items_list),
            "total_purchased_qty": total_qty_all,
        }, 200)

    def _analyze_tcgplayer_order_duplicates(user_id: int) -> Dict[str, Any]:
        """
        Scans a user's TCGPlayerOrder rows for:
        1. Duplicate orders sharing the same package fingerprint (or exact order# + seller).
        2. Superset summary orders whose items are 100% covered by smaller constituent packages.
        Also computes exact 'Ordered' binder delta against remaining unreceived active items.
        """
        all_orders = (
            TCGPlayerOrder.query.filter_by(user_id=user_id)
            .order_by(TCGPlayerOrder.id.asc())
            .all()
        )
        if not all_orders:
            return {
                "duplicate_groups": [],
                "duplicate_groups_count": 0,
                "orders_to_remove_count": 0,
                "ordered_binder_actual_qty": 0,
                "ordered_binder_expected_qty": 0,
                "ordered_binder_excess_qty": 0,
                "ordered_binder_missing_qty": 0,
            }

        status_rank = {"completed": 4, "partial": 3, "shipped": 2, "ordered": 1}

        def _keep_sort_key(o: TCGPlayerOrder) -> Tuple[int, int, int, int, int]:
            return (
                status_rank.get(o.status or "ordered", 0),
                1 if o.tracking_number else 0,
                0 if _is_generic_seller(o.seller_summary or "") else 1,
                1 if o.email_message_id else 0,
                -o.id,
            )

        # Map each order's fingerprint & date
        fp_by_id: Dict[int, str] = {}
        dt_by_id: Dict[int, Optional[datetime]] = {}
        cnt_by_id: Dict[int, Counter] = {}
        for o in all_orders:
            items = o.get_items()
            fp_by_id[o.id] = o.package_fingerprint or compute_package_fingerprint(items)
            dt_by_id[o.id] = _parse_order_date_safe(o.order_date_str, o.created_at)
            cnt_by_id[o.id] = _build_card_counter_from_items(items)

        # Union-Find for exact / fingerprint duplicates
        parent_uf = {o.id: o.id for o in all_orders}

        def find_uf(x: int) -> int:
            while parent_uf[x] != x:
                parent_uf[x] = parent_uf[parent_uf[x]]
                x = parent_uf[x]
            return x

        def union_uf(a: int, b: int) -> None:
            ra, rb = find_uf(a), find_uf(b)
            if ra != rb:
                parent_uf[rb] = ra

        for i in range(len(all_orders)):
            o1 = all_orders[i]
            fp1 = fp_by_id[o1.id]
            ord1 = (o1.order_number or "").strip().upper()
            par1 = (o1.parent_order_number or extract_parent_order_number(ord1)).strip().upper()
            sel1 = (o1.seller_summary or "").strip().lower()

            for j in range(i + 1, len(all_orders)):
                o2 = all_orders[j]
                fp2 = fp_by_id[o2.id]
                ord2 = (o2.order_number or "").strip().upper()
                par2 = (o2.parent_order_number or extract_parent_order_number(ord2)).strip().upper()
                sel2 = (o2.seller_summary or "").strip().lower()

                exact_ord_sel = bool(ord1 and ord1 == ord2 and sel1 and sel1 == sel2 and not _is_generic_seller(o1.seller_summary or ""))
                same_fp = bool(fp1 and fp1 == fp2)
                if not (exact_ord_sel or same_fp):
                    continue

                same_ord = bool(ord1 and ord2 and ord1 == ord2)
                same_par = bool(par1 and par2 and par1 == par2 and not _is_generic_order_number(par1))
                gen_ord = _is_generic_order_number(ord1) or _is_generic_order_number(ord2)
                within_win = _orders_within_window(dt_by_id[o1.id], dt_by_id[o2.id], max_days=14)
                if exact_ord_sel or same_ord or same_par or gen_ord or within_win:
                    union_uf(o1.id, o2.id)

        clusters: Dict[int, List[TCGPlayerOrder]] = defaultdict(list)
        for o in all_orders:
            clusters[find_uf(o.id)].append(o)

        duplicate_groups: List[Dict[str, Any]] = []
        removed_ids_set = set()
        kept_orders: List[TCGPlayerOrder] = []

        for _, grp in clusters.items():
            if len(grp) == 1:
                kept_orders.append(grp[0])
                continue
            sorted_grp = sorted(grp, key=_keep_sort_key, reverse=True)
            keeper = sorted_grp[0]
            dups = sorted_grp[1:]
            kept_orders.append(keeper)
            for d in dups:
                removed_ids_set.add(d.id)
            duplicate_groups.append({
                "reason": "duplicate_package",
                "reason_label": "Duplicate Package Match",
                "keep_order": keeper.to_dict(),
                "remove_orders": [d.to_dict() for d in dups],
            })

        # Step 2: Detect redundant superset summary orders covered by smaller constituent packages
        kept_sorted = sorted(kept_orders, key=lambda o: sum(cnt_by_id[o.id].values()), reverse=True)
        for big in kept_sorted:
            if big.id in removed_ids_set:
                continue
            big_cnt = cnt_by_id[big.id]
            big_total = sum(big_cnt.values())
            if big_total < 2:
                continue

            o_big = (big.order_number or "").strip().upper()
            p_big = (big.parent_order_number or extract_parent_order_number(o_big)).strip().upper()
            big_is_generic_seller = _is_generic_seller(big.seller_summary or "")

            rem = big_cnt.copy()
            covering_subs: List[TCGPlayerOrder] = []
            for small in kept_orders:
                if small.id == big.id or small.id in removed_ids_set:
                    continue
                small_cnt = cnt_by_id[small.id]
                small_total = sum(small_cnt.values())
                if small_total <= 0 or small_total >= big_total:
                    continue

                o_small = (small.order_number or "").strip().upper()
                p_small = (small.parent_order_number or extract_parent_order_number(o_small)).strip().upper()
                same_ord = bool(o_big and o_small and o_big == o_small)
                same_par = bool(p_big and p_small and p_big == p_small and not _is_generic_order_number(p_big))
                within_win = _orders_within_window(dt_by_id[big.id], dt_by_id[small.id], max_days=14)

                if not (same_ord or same_par or (big_is_generic_seller and within_win)):
                    continue

                if all(rem[k] >= qty for k, qty in small_cnt.items()):
                    for k, qty in small_cnt.items():
                        rem[k] -= qty
                        if rem[k] <= 0:
                            del rem[k]
                    covering_subs.append(small)

            if covering_subs and sum(rem.values()) == 0 and big.status == "ordered":
                removed_ids_set.add(big.id)
                duplicate_groups.append({
                    "reason": "superset_summary",
                    "reason_label": "Redundant Summary Superset (covered by individual seller packages)",
                    "keep_order": covering_subs[0].to_dict(),
                    "covering_orders": [s.to_dict() for s in covering_subs],
                    "remove_orders": [big.to_dict()],
                })

        # Compute exact 'Ordered' binder expectation across surviving in-transit orders
        expected_items: List[Dict[str, Any]] = []
        expected_qty_by_name: Counter = Counter()
        for o in all_orders:
            if o.id in removed_ids_set:
                continue
            if o.status not in ("ordered", "shipped", "partial"):
                continue
            for it in o.get_items():
                if not isinstance(it, dict):
                    continue
                qty = max(1, int(it.get("quantity") or 1))
                rec_qty = min(qty, max(0, int(it.get("received_qty") or (qty if it.get("received") else 0))))
                rem_qty = max(0, qty - rec_qty)
                if rem_qty <= 0:
                    continue
                c_name = (it.get("card_name") or it.get("name") or "").strip()
                if not c_name:
                    continue
                norm = normalize_card_name(c_name).lower().strip()
                expected_qty_by_name[norm] += rem_qty
                it_copy = dict(it)
                it_copy["quantity"] = rem_qty
                expected_items.append(it_copy)

        actual_ordered_rows = UserInventoryCard.query.filter(
            UserInventoryCard.user_id == user_id,
            db.func.lower(db.func.coalesce(UserInventoryCard.binder_name, "")) == "ordered",
        ).all()
        actual_qty_by_name: Counter = Counter()
        for r in actual_ordered_rows:
            norm = normalize_card_name(r.name).lower().strip()
            actual_qty_by_name[norm] += max(0, int(r.quantity or 0))

        excess_qty = sum(max(0, actual_qty_by_name[k] - expected_qty_by_name[k]) for k in actual_qty_by_name)
        missing_qty = sum(max(0, expected_qty_by_name[k] - actual_qty_by_name[k]) for k in expected_qty_by_name)

        return {
            "duplicate_groups": duplicate_groups,
            "duplicate_groups_count": len(duplicate_groups),
            "orders_to_remove_count": len(removed_ids_set),
            "expected_unreceived_items": expected_items,
            "ordered_binder_actual_qty": sum(actual_qty_by_name.values()),
            "ordered_binder_expected_qty": sum(expected_qty_by_name.values()),
            "ordered_binder_excess_qty": excess_qty,
            "ordered_binder_missing_qty": missing_qty,
        }

    @app.route("/api/watchlist/tcgplayer-email/settings", methods=["GET", "POST"])
    @login_required
    def tcgplayer_email_settings():
        """Retrieves or updates Gmail IMAP credentials for TCGplayer order confirmation auto-fetching."""
        user = get_current_user()
        if request.method == "GET":
            email_addr, app_pw, source = _get_user_gmail_imap_credentials(user)
            return jsonify({
                "configured": bool(email_addr and app_pw),
                "email": email_addr,
                "source": source,
                "has_app_password": bool(app_pw),
            })

        data = request.get_json(silent=True) or {}
        email_addr = (data.get("email") or user.email or "").strip()
        app_pw = re.sub(r"\s+", "", (data.get("app_password") or data.get("password") or "").strip())

        if not email_addr or not app_pw:
            return jsonify({"error": "Both Gmail address and 16-character Google App Password are required."}), 400

        SystemSetting.set_val(f"gmail_imap_email_{user.id}", email_addr)
        SystemSetting.set_val(f"gmail_imap_app_password_{user.id}", app_pw)
        log_activity("SETTINGS_UPDATE", details=f"Configured Gmail IMAP for TCGplayer order sync ({email_addr})", user=user)
        return jsonify({
            "success": True,
            "configured": True,
            "email": email_addr,
            "source": "db",
            "message": "Gmail IMAP credentials saved.",
        })

    def _commit_gmail_packages_for_user(
        user: User,
        packages: List[Dict[str, Any]],
        add_to_inventory: bool = True,
        inventory_mode: str = "ordered",
        target_binder_name: str = "Acquired",
        auto_remove_watchlist: bool = True,
    ) -> Dict[str, Any]:
        """
        Commits selected Gmail-scanned packages:
        - 'new' -> creates TCGPlayerOrder (preserving email_message_id, fingerprint, tracking, status) + adds to binder
        - 'shipping_update' -> upgrades matched existing order in-place (0 duplicate binder cards)
        - 'shipping_split' -> splits shipped subset out of unshipped parent order (0 duplicate binder cards)
        """
        inv_mode = (inventory_mode or "ordered").strip().lower()
        if inv_mode not in ("ordered", "completed"):
            inv_mode = "ordered"
        target_binder = (target_binder_name or "Acquired").strip() or "Acquired"

        new_pkgs: List[Dict[str, Any]] = []
        update_pkgs: List[Dict[str, Any]] = []
        split_pkgs: List[Dict[str, Any]] = []
        all_items: List[Dict[str, Any]] = []

        for pkg in packages or []:
            if not isinstance(pkg, dict) or not (pkg.get("items") or []):
                continue
            all_items.extend(pkg.get("items") or [])
            action = (pkg.get("sync_action") or "").strip().lower()
            if action == "shipping_update":
                update_pkgs.append(pkg)
            elif action == "shipping_split":
                split_pkgs.append(pkg)
            elif action == "already_tracked":
                continue
            else:
                new_pkgs.append(pkg)

        result_orders: List[Dict[str, Any]] = []
        deleted_ids: List[int] = []
        deleted_names: List[str] = []
        inventory_added = 0
        created_count = 0
        updated_count = 0
        split_count = 0

        if new_pkgs:
            imp_payload, _ = _import_and_reconcile_tcgplayer_orders(
                user=user,
                packages=new_pkgs,
                add_to_inventory=add_to_inventory,
                track_order=True,
                inventory_mode=inv_mode,
                target_binder_name=target_binder,
                order_metadata={"source": "gmail_imap"},
                auto_remove_watchlist=auto_remove_watchlist,
            )
            deleted_ids.extend(imp_payload.get("deleted_ids") or [])
            deleted_names.extend(imp_payload.get("deleted_names") or [])
            inventory_added += int(imp_payload.get("inventory_added_count") or 0)
            updated_count += int(imp_payload.get("updated_existing_count") or 0)
            split_count += int(imp_payload.get("split_packages_count") or 0)
            for o in imp_payload.get("orders") or []:
                result_orders.append(o)
                if not imp_payload.get("updated_existing_count") and not imp_payload.get("split_packages_count"):
                    created_count += 1
            # Adjust created_count when mix of created & updated came from _import_and_reconcile
            created_count = max(0, len(imp_payload.get("orders") or []) - int(imp_payload.get("updated_existing_count") or 0) - int(imp_payload.get("split_packages_count") or 0))

        existing_orders = TCGPlayerOrder.query.filter_by(user_id=user.id).all()
        fetched_counts_by_num: Counter = Counter(
            (p.get("order_number") or "").strip().upper()
            for p in (packages or [])
            if p.get("order_number")
        )

        for pkg in update_pkgs:
            target_ord = None
            tid = pkg.get("tracked_order_id")
            if tid:
                target_ord = db.session.get(TCGPlayerOrder, int(tid))
                if target_ord and target_ord.user_id != user.id:
                    target_ord = None
            if target_ord is None:
                target_ord, _ = _match_existing_tcg_order(pkg, existing_orders, fetched_counts_by_num)
            if target_ord is not None:
                if _apply_shipping_update_to_order(target_ord, pkg):
                    updated_count += 1
                result_orders.append(target_ord.to_dict())

        for pkg in split_pkgs:
            parent_ord = None
            tid = pkg.get("tracked_order_id")
            if tid:
                parent_ord = db.session.get(TCGPlayerOrder, int(tid))
                if parent_ord and parent_ord.user_id != user.id:
                    parent_ord = None
            if parent_ord is None:
                parent_ord, kind = _match_existing_tcg_order(pkg, existing_orders, fetched_counts_by_num)
                if kind != "shipping_split":
                    parent_ord = None
            if parent_ord is not None and parent_ord.status == "ordered":
                split_ord = _split_shipped_subset_from_order(parent_ord, pkg, user.id)
                existing_orders.append(split_ord)
                split_count += 1
                result_orders.append(split_ord.to_dict())
            else:
                # Parent already modified/split; fallback cleanly to standard idempotent import
                imp_payload, _ = _import_and_reconcile_tcgplayer_orders(
                    user=user,
                    packages=[pkg],
                    add_to_inventory=add_to_inventory,
                    track_order=True,
                    inventory_mode=inv_mode,
                    target_binder_name=target_binder,
                    order_metadata={"source": "gmail_imap"},
                    auto_remove_watchlist=auto_remove_watchlist,
                )
                inventory_added += int(imp_payload.get("inventory_added_count") or 0)
                result_orders.extend(imp_payload.get("orders") or [])

        if auto_remove_watchlist and all_items:
            extra_matched_models, _, _ = _match_watchlist_items_for_purchased(user.id, all_items)
            existing_del = set(deleted_ids)
            extra_deleted = []
            for item in extra_matched_models:
                if item.id not in existing_del:
                    existing_del.add(item.id)
                    deleted_ids.append(item.id)
                    deleted_names.append(item.name)
                    extra_deleted.append(item.name)
                    item.inactivate(reason="purchased")
            if extra_deleted:
                log_activity(
                    "PURCHASE_RECONCILIATION",
                    details=f"Removed {len(extra_deleted)} watchlist target(s) from synced Gmail orders: {', '.join(extra_deleted[:5])}",
                    user=user,
                )

        db.session.commit()

        parts = []
        if created_count:
            parts.append(f"imported {created_count} new package(s)")
        if updated_count:
            parts.append(f"updated {updated_count} shipment(s)")
        if split_count:
            parts.append(f"split {split_count} shipped package(s)")
        if deleted_ids:
            parts.append(f"removed {len(deleted_ids)} watchlist target(s)")
        if not parts:
            summary_msg = "All selected Gmail packages were already up to date."
        else:
            summary_msg = "Successfully " + " and ".join(parts) + "."

        return {
            "success": True,
            "message": summary_msg,
            "created_count": created_count,
            "updated_count": updated_count,
            "split_count": split_count,
            "deleted_ids": deleted_ids,
            "deleted_names": deleted_names,
            "deleted_count": len(deleted_ids),
            "inventory_added_count": inventory_added,
            "binder_name": "Ordered" if inv_mode == "ordered" else target_binder,
            "order_status": "ordered" if inv_mode == "ordered" else "completed",
            "orders": result_orders,
            "order_groups": [
                {
                    "package_index": idx,
                    "order_number": o["order_number"],
                    "seller": o["seller_summary"],
                    "order_date": o["order_date_str"],
                    "status": o["status"],
                    "tracking_number": o.get("tracking_number", ""),
                    "tracking_url": o.get("tracking_url", ""),
                    "unique_cards_count": o["unique_cards_count"],
                    "total_quantity": o["total_quantity"],
                    "cards": o["items"],
                }
                for idx, o in enumerate(result_orders)
            ],
        }

    @app.route("/api/watchlist/tcgplayer-email/fetch", methods=["POST"])
    @login_required
    def tcgplayer_email_fetch():
        """Connects to Gmail IMAP, scans & deduplicates TCGplayer emails, and returns preview/sync status."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        days_back = int(data.get("days_back") or 7)
        max_emails = int(data.get("max_emails") or 20)
        include_tracked = bool(data.get("include_tracked", False))

        email_addr, app_pw, _ = _get_user_gmail_imap_credentials(user)
        if data.get("email"):
            email_addr = str(data["email"]).strip()
        if data.get("app_password"):
            app_pw = re.sub(r"\s+", "", str(data["app_password"]).strip())

        if not email_addr or not app_pw:
            return jsonify({
                "error": "Gmail IMAP is not configured yet. Click '⚙️ Setup' to enter your 16-character Google App Password.",
                "needs_setup": True,
            }), 400

        try:
            fetcher = TCGPlayerEmailFetcher(email_address=email_addr, app_password=app_pw)
            fetch_res = fetcher.fetch_recent_orders(days_back=days_back, max_emails=max_emails)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        except Exception as e:
            logger.error(f"Error fetching TCGplayer emails via IMAP: {e}", exc_info=True)
            return jsonify({"error": f"Failed to fetch TCGplayer emails: {str(e)}"}), 500

        existing_orders = TCGPlayerOrder.query.filter_by(user_id=user.id).all()
        orders = fetch_res.get("orders", [])
        fetched_counts_by_num: Counter = Counter(
            (o.get("order_number") or "").strip().upper()
            for o in orders
            if o.get("order_number")
        )

        # Precompute watchlist names for preview badges
        user_watchlist = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()

        untracked_manifest_lines = ["Qty\tDescription"]
        new_orders_count = 0
        shipping_updates_count = 0
        already_tracked_count = 0

        for ord_obj in orders:
            matched_existing, match_kind = _match_existing_tcg_order(ord_obj, existing_orders, fetched_counts_by_num)

            # Determine per-package watchlist matches for preview
            pkg_wl_matches: List[str] = []
            for p in ord_obj.get("items") or []:
                c_name = (p.get("card_name") or p.get("name") or "").strip()
                alias_name = extract_parenthetical_alias(p.get("raw_name") or c_name)
                for target in user_watchlist:
                    if (c_name and card_names_match(c_name, target.name)) or (alias_name and card_names_match(alias_name, target.name)):
                        if target.name not in pkg_wl_matches:
                            pkg_wl_matches.append(target.name)
            ord_obj["watchlist_matches"] = pkg_wl_matches

            if match_kind == "exact" and matched_existing is not None:
                ord_obj["sync_action"] = "already_tracked"
                ord_obj["already_tracked"] = True
                ord_obj["tracked_order_id"] = matched_existing.id
                ord_obj["tracked_status"] = matched_existing.status
                ord_obj["update_summary"] = ""
                already_tracked_count += 1
                if include_tracked and ord_obj.get("manifest_text"):
                    untracked_manifest_lines.append(ord_obj["manifest_text"])
            elif match_kind == "shipping_update" and matched_existing is not None:
                ord_obj["sync_action"] = "shipping_update"
                ord_obj["already_tracked"] = True
                ord_obj["tracked_order_id"] = matched_existing.id
                ord_obj["tracked_status"] = matched_existing.status
                summary_bits = []
                if matched_existing.status == "ordered" and (ord_obj.get("detected_status") == "shipped" or ord_obj.get("tracking_number")):
                    summary_bits.append("Status: Ordered → Shipped")
                if ord_obj.get("tracking_number") and ord_obj.get("tracking_number") != (matched_existing.tracking_number or ""):
                    carrier_lbl = ord_obj.get("carrier") or "Tracking"
                    summary_bits.append(f"{carrier_lbl} {ord_obj['tracking_number']}")
                if _is_generic_seller(matched_existing.seller_summary or "") and not _is_generic_seller(ord_obj.get("seller_summary", "")):
                    summary_bits.append(f"Seller: {ord_obj['seller_summary']}")
                ord_obj["update_summary"] = " • ".join(summary_bits) or "Update tracking/seller info"
                shipping_updates_count += 1
                if include_tracked and ord_obj.get("manifest_text"):
                    untracked_manifest_lines.append(ord_obj["manifest_text"])
            elif match_kind == "shipping_split" and matched_existing is not None:
                ord_obj["sync_action"] = "shipping_split"
                ord_obj["already_tracked"] = False
                ord_obj["tracked_order_id"] = matched_existing.id
                ord_obj["tracked_status"] = matched_existing.status
                ord_obj["update_summary"] = f"Split shipped subset from Order #{matched_existing.order_number}"
                shipping_updates_count += 1
                if ord_obj.get("manifest_text"):
                    untracked_manifest_lines.append(ord_obj["manifest_text"])
            else:
                ord_obj["sync_action"] = "new"
                ord_obj["already_tracked"] = False
                ord_obj["tracked_order_id"] = None
                ord_obj["tracked_status"] = None
                ord_obj["update_summary"] = ""
                new_orders_count += 1
                if ord_obj.get("manifest_text"):
                    untracked_manifest_lines.append(ord_obj["manifest_text"])

        effective_manifest = (
            "\n".join(untracked_manifest_lines)
            if len(untracked_manifest_lines) > 1
            else fetch_res.get("manifest_text", "")
        )

        auto_import = bool(data.get("auto_import", False))
        import_result = None
        if auto_import and orders:
            add_inv = bool(data.get("add_to_inventory", True))
            inv_mode = (data.get("inventory_mode") or "ordered").strip().lower()
            target_binder = (data.get("target_binder_name") or "Acquired").strip() or "Acquired"

            import_result = _commit_gmail_packages_for_user(
                user=user,
                packages=orders,
                add_to_inventory=add_inv,
                inventory_mode=inv_mode,
                target_binder_name=target_binder,
                auto_remove_watchlist=True,
            )

            for ord_obj in orders:
                if ord_obj.get("sync_action") in ("new", "shipping_update", "shipping_split"):
                    ord_obj["already_tracked"] = True
                    ord_obj["tracked_status"] = (
                        "shipped"
                        if (inv_mode == "ordered" and (ord_obj.get("detected_status") == "shipped" or ord_obj.get("tracking_number")))
                        else import_result.get("order_status", "ordered")
                    )

        return jsonify({
            "success": True,
            "orders_found": len(orders),
            "new_orders_count": new_orders_count,
            "shipping_updates_count": shipping_updates_count,
            "already_tracked_count": already_tracked_count,
            "total_cards_quantity": fetch_res.get("total_cards_quantity", 0),
            "orders": orders,
            "manifest_text": effective_manifest,
            "scan_telemetry": fetch_res.get("scan_telemetry", {}),
            "import_result": import_result,
        })

    @app.route("/api/orders/tcgplayer/commit-gmail", methods=["POST"])
    @login_required
    def commit_gmail_orders():
        """Commits user-selected packages from the Gmail Preview & Confirm workflow."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        packages = data.get("packages") or []
        if not isinstance(packages, list) or not packages:
            return jsonify({"error": "Select at least one package to import or update."}), 400

        add_inv = bool(data.get("add_to_inventory", True))
        inv_mode = (data.get("inventory_mode") or "ordered").strip().lower()
        target_binder = (data.get("target_binder_name") or "Acquired").strip() or "Acquired"
        auto_remove_watchlist = bool(data.get("auto_remove_watchlist", True))

        payload = _commit_gmail_packages_for_user(
            user=user,
            packages=packages,
            add_to_inventory=add_inv,
            inventory_mode=inv_mode,
            target_binder_name=target_binder,
            auto_remove_watchlist=auto_remove_watchlist,
        )
        return jsonify(payload), 200

    @app.route("/api/watchlist/reconcile-purchase/preview", methods=["POST"])
    @login_required
    def reconcile_purchase_preview():
        """
        Deterministically parses TCGplayer purchase text (splitting into distinct Order & Seller packages
        and deduplicating consolidated summary tables) and identifies matching targets on user's watchlist.
        Runs purely locally with zero Gemini or AI calls.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_text = data.get("raw_text") or data.get("text") or ""
        if not raw_text or not str(raw_text).strip():
            return jsonify({"error": "No purchase text provided to reconcile."}), 400

        package_groups = TCGPlayerPurchaseParser.parse_into_packages(str(raw_text))
        parsed_items = [it for grp in package_groups for it in grp.get("items", [])]
        if not parsed_items:
            return jsonify({
                "error": "No valid TCGplayer card purchases could be parsed from the provided input.",
                "suggestion": "Ensure the pasted text contains rows in format: 'Qty Description' (e.g. '1 Magic - Set Name - Card Name - Near Mint')"
            }), 400

        parsed_items_dicts = [p.to_dict() for p in parsed_items]
        _, matched_targets, unmatched_purchases = _match_watchlist_items_for_purchased(user.id, parsed_items_dicts)
        matched_card_keys = {
            normalize_card_name(m["name"]).lower()
            for m in matched_targets.values()
            if m.get("name")
        }
        watchlist_tag_by_card = {
            m["name"]: m["tag"]
            for m in matched_targets.values()
            if m.get("tag")
        }

        for p_dict in parsed_items_dicts:
            c_name = p_dict.get("card_name") or p_dict.get("raw_name") or ""
            alias_name = extract_parenthetical_alias(p_dict.get("raw_name") or "")
            is_match = (
                normalize_card_name(c_name).lower() in matched_card_keys
                or (bool(alias_name) and normalize_card_name(alias_name).lower() in matched_card_keys)
            )
            p_dict["watchlist_tag"] = watchlist_tag_by_card.get(p_dict.get("card_name") or "")
            p_dict["is_watchlist_match"] = is_match

        # Build structured order_groups by (Order #, Seller) package
        order_groups: List[Dict[str, Any]] = []
        items_by_pkg_idx: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for p_dict in parsed_items_dicts:
            items_by_pkg_idx[int(p_dict.get("package_index") or 0)].append(p_dict)

        for pkg_idx, grp in enumerate(package_groups):
            grp_cards = items_by_pkg_idx.get(pkg_idx, [])
            if not grp_cards:
                continue
            order_groups.append({
                "package_index": pkg_idx,
                "order_number": grp.get("order_number") or "",
                "seller": grp.get("seller") or "TCGplayer Marketplace",
                "order_date": grp.get("order_date") or "",
                "unique_cards_count": len(grp_cards),
                "total_quantity": sum(max(1, int(x.get("quantity") or 1)) for x in grp_cards),
                "matched_watchlist_count": sum(1 for x in grp_cards if x.get("is_watchlist_match")),
                "cards": grp_cards,
            })

        return jsonify({
            "total_purchased_lines": len(parsed_items),
            "total_purchased_qty": sum(p.quantity for p in parsed_items),
            "packages_count": len(order_groups),
            "order_groups": order_groups,
            "matched_targets_count": len(matched_targets),
            "matched_targets": list(matched_targets.values()),
            "unmatched_purchases_count": len(unmatched_purchases),
            "unmatched_purchases": unmatched_purchases,
            "parsed_items": parsed_items_dicts,
            "deck_sorting_groups": [],
            "evaluated_decks_count": 0,
        })

    @app.route("/api/orders/tcgplayer/import", methods=["POST"])
    @login_required
    def import_tcgplayer_orders():
        """
        1-step TCGplayer order import: parses pasted/fetched order text deterministically
        (zero Gemini/AI calls), removes all matching cards from the user's watchlist,
        and logs packages into TCGPlayerOrder + UserInventoryCard.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_text = data.get("raw_text") or data.get("text") or ""
        purchased_items = data.get("purchased_items") or []
        add_to_inventory = bool(data.get("add_to_inventory", True))
        track_order = bool(data.get("track_order", add_to_inventory))
        inventory_mode = (data.get("inventory_mode") or "ordered").strip().lower()
        target_binder = (data.get("target_binder_name") or "Acquired").strip() or "Acquired"
        order_metadata = data.get("order_metadata") or {}

        payload, status_code = _import_and_reconcile_tcgplayer_orders(
            user=user,
            raw_text=str(raw_text),
            purchased_items=purchased_items,
            add_to_inventory=add_to_inventory,
            track_order=track_order,
            inventory_mode=inventory_mode,
            target_binder_name=target_binder,
            order_metadata=order_metadata,
            auto_remove_watchlist=True,
        )
        return jsonify(payload), status_code

    @app.route("/api/watchlist/reconcile-purchase/execute", methods=["POST"])
    @login_required
    def reconcile_purchase_execute():
        """
        De-registers matching targets from user's watchlist that were purchased,
        adds purchased items to the Collection Binder (as 'Ordered' in-transit by default, or 'Acquired'),
        and records tracked TCGPlayerOrder rows split up by Order Number and Seller.
        """
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        target_ids = data.get("target_ids", [])
        add_to_inventory = bool(data.get("add_to_inventory", False))
        track_order = bool(data.get("track_order", False))
        inventory_mode = (data.get("inventory_mode") or "ordered").strip().lower()
        target_binder = (data.get("target_binder_name") or "Acquired").strip() or "Acquired"
        purchased_items = data.get("purchased_items", [])
        raw_text = data.get("raw_text") or data.get("text") or ""
        order_metadata = data.get("order_metadata") or {}
        auto_remove_watchlist = bool(data.get("auto_remove_watchlist", True))

        if (not target_ids or not isinstance(target_ids, list)) and not ((add_to_inventory or track_order) and (purchased_items or raw_text)):
            return jsonify({"error": "No target card IDs or purchased items provided for reconciliation."}), 400

        valid_ids: List[int] = []
        if target_ids:
            if not isinstance(target_ids, list):
                return jsonify({"error": "Invalid target ID format."}), 400
            try:
                valid_ids = [int(tid) for tid in target_ids]
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid target ID format."}), 400

        payload, status_code = _import_and_reconcile_tcgplayer_orders(
            user=user,
            raw_text=str(raw_text),
            purchased_items=purchased_items,
            add_to_inventory=add_to_inventory,
            track_order=track_order,
            inventory_mode=inventory_mode,
            target_binder_name=target_binder,
            order_metadata=order_metadata,
            explicit_target_ids=valid_ids,
            auto_remove_watchlist=auto_remove_watchlist,
        )
        return jsonify(payload), status_code

    @app.route("/orders")
    @login_required
    def orders_view():
        """Dedicated TCGplayer Order & Shipment Tracker page."""
        user = get_current_user()
        binder_rows = (
            db.session.query(UserInventoryCard.binder_name)
            .filter(
                UserInventoryCard.user_id == user.id,
                UserInventoryCard.binder_name.isnot(None),
                UserInventoryCard.binder_name != "",
            )
            .distinct()
            .all()
        )
        binders = sorted({
            r[0].strip()
            for r in binder_rows
            if r[0] and r[0].strip().lower() != "ordered"
        })
        if "Acquired" not in binders:
            binders.insert(0, "Acquired")
        log_activity("PAGE_VIEW", details="Accessed TCGplayer Order Tracker", user=user)
        return render_template(
            "orders.html",
            user_binders=binders,
            active_tab="orders",
        )

    @app.route("/api/orders/tcgplayer", methods=["GET"])
    @login_required
    def list_tcgplayer_orders():
        """Lists the user's tracked TCGplayer orders with filtering and expanded telemetry."""
        user = get_current_user()
        status_filter = (request.args.get("status") or "all").strip().lower()
        q = (request.args.get("q") or "").strip().lower()
        limit = max(1, min(200, int(request.args.get("limit") or 100)))

        orders = (
            TCGPlayerOrder.query.filter_by(user_id=user.id)
            .order_by(
                db.case(
                    (TCGPlayerOrder.status == "shipped", 0),
                    (TCGPlayerOrder.status == "partial", 1),
                    (TCGPlayerOrder.status == "ordered", 2),
                    else_=3,
                ),
                TCGPlayerOrder.created_at.desc(),
            )
            .limit(limit)
            .all()
        )
        all_serialized = [o.to_dict() for o in orders]

        ordered_list = [o for o in all_serialized if o["status"] == "ordered"]
        shipped_list = [o for o in all_serialized if o["status"] == "shipped"]
        partial_list = [o for o in all_serialized if o["status"] == "partial"]
        completed_list = [o for o in all_serialized if o["status"] == "completed"]
        active_orders = [o for o in all_serialized if o.get("is_in_transit")]

        in_transit_qty = sum(o.get("remaining_quantity", o["total_quantity"]) for o in active_orders)
        in_transit_val = 0.0
        for o in active_orders:
            for it in o.get("items") or []:
                rem = max(0, int(it.get("quantity") or 1) - int(it.get("received_qty") or 0))
                if rem > 0 and it.get("price") is not None:
                    try:
                        in_transit_val += float(it["price"]) * rem
                    except (ValueError, TypeError):
                        pass

        filtered = all_serialized
        if status_filter == "active":
            filtered = [o for o in filtered if o.get("is_in_transit")]
        elif status_filter in ("ordered", "shipped", "partial", "completed"):
            filtered = [o for o in filtered if o["status"] == status_filter]

        if q:
            def _matches_q(ord_d: Dict[str, Any]) -> bool:
                hay = " ".join([
                    str(ord_d.get("order_number") or ""),
                    str(ord_d.get("parent_order_number") or ""),
                    str(ord_d.get("seller_summary") or ""),
                    str(ord_d.get("tracking_number") or ""),
                    str(ord_d.get("carrier") or ""),
                ]).lower()
                if q in hay:
                    return True
                for it in ord_d.get("items") or []:
                    if q in str(it.get("card_name") or it.get("raw_name") or "").lower() or q in str(it.get("set_name") or "").lower():
                        return True
                return False

            filtered = [o for o in filtered if _matches_q(o)]

        dup_summary = _analyze_tcgplayer_order_duplicates(user.id)

        return jsonify({
            "success": True,
            "orders": filtered,
            "active_orders_count": len(active_orders),
            "ordered_count": len(ordered_list),
            "shipped_count": len(shipped_list),
            "partial_count": len(partial_list),
            "completed_count": len(completed_list),
            "in_transit_cards_count": in_transit_qty,
            "in_transit_value": round(in_transit_val, 2),
            "duplicate_groups_count": dup_summary["duplicate_groups_count"],
            "ordered_binder_excess_qty": dup_summary["ordered_binder_excess_qty"],
        })

    @app.route("/api/orders/tcgplayer/<int:order_id>/complete", methods=["POST"])
    @login_required
    def complete_tcgplayer_order(order_id: int):
        """
        Marks a tracked TCGplayer order as completed/delivered and moves ONLY its remaining
        unreceived cards from binder_name='Ordered' into the destination binder.
        """
        user = get_current_user()
        order = db.session.get(TCGPlayerOrder, order_id)
        if not order or order.user_id != user.id:
            return jsonify({"error": "Order not found."}), 404

        data = request.get_json(silent=True) or {}
        destination_binder = (
            data.get("binder_name")
            or order.target_binder_name
            or "Acquired"
        ).strip() or "Acquired"

        if order.status == "completed":
            return jsonify({
                "success": True,
                "message": f"Order {order.order_number} is already marked complete.",
                "order": order.to_dict(),
                "promoted_cards": 0,
            })

        items = order.get_items()
        remaining_items: List[Dict[str, Any]] = []
        updated_items: List[Dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            it_copy = dict(it)
            qty = max(1, int(it_copy.get("quantity") or 1))
            rec_qty = min(qty, max(0, int(it_copy.get("received_qty") or (qty if it_copy.get("received") else 0))))
            rem = max(0, qty - rec_qty)
            if rem > 0:
                rem_item = dict(it_copy)
                rem_item["quantity"] = rem
                remaining_items.append(rem_item)
            it_copy["quantity"] = qty
            it_copy["received_qty"] = qty
            it_copy["received"] = True
            it_copy["received_binder"] = it_copy.get("received_binder") or destination_binder
            updated_items.append(it_copy)

        move_stats = {"promoted_cards": 0, "total_quantity_moved": 0}
        if remaining_items:
            move_stats = inventory_manager.complete_order_cards_in_binder(
                user_id=user.id,
                order_items=remaining_items,
                destination_binder=destination_binder,
            )

        order.items_json = json.dumps(updated_items)
        order.status = "completed"
        order.target_binder_name = destination_binder
        order.completed_at = utc_now()
        db.session.commit()

        log_activity(
            "ORDER_COMPLETED",
            details=f"Completed TCGplayer order {order.order_number}: moved {move_stats['total_quantity_moved']} card(s) from 'Ordered' to '{destination_binder}' binder",
            user=user,
        )

        return jsonify({
            "success": True,
            "message": f"Order {order.order_number} marked complete! Moved {move_stats['total_quantity_moved']} card(s) into your '{destination_binder}' binder.",
            "order": order.to_dict(),
            "promoted_cards": move_stats["promoted_cards"],
            "total_quantity_moved": move_stats["total_quantity_moved"],
            "binder_name": destination_binder,
        })

    @app.route("/api/orders/tcgplayer/<int:order_id>/receive-items", methods=["POST"])
    @login_required
    def receive_tcgplayer_order_items(order_id: int):
        """
        Updates per-card arrival checkoff state on an order (partial delivery),
        moving checked cards from 'Ordered' into destination binder and reverting unchecked cards.
        """
        user = get_current_user()
        order = db.session.get(TCGPlayerOrder, order_id)
        if not order or order.user_id != user.id:
            return jsonify({"error": "Order not found."}), 404

        data = request.get_json(silent=True) or {}
        destination_binder = (
            data.get("binder_name")
            or order.target_binder_name
            or "Acquired"
        ).strip() or "Acquired"

        items = order.get_items()
        if not items:
            return jsonify({"error": "Order contains no items."}), 400

        # Normalize existing items
        norm_items: List[Dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            it_c = dict(it)
            qty = max(1, int(it_c.get("quantity") or 1))
            if order.status == "completed":
                rec = qty
            else:
                rec = min(qty, max(0, int(it_c.get("received_qty") or (qty if it_c.get("received") else 0))))
            it_c["quantity"] = qty
            it_c["received_qty"] = rec
            it_c["received"] = rec >= qty
            norm_items.append(it_c)

        updates_by_idx: Dict[int, int] = {}
        if data.get("receive_all"):
            for idx, it in enumerate(norm_items):
                updates_by_idx[idx] = it["quantity"]
        else:
            for upd in data.get("items") or []:
                try:
                    idx = int(upd.get("index"))
                    if 0 <= idx < len(norm_items):
                        max_q = norm_items[idx]["quantity"]
                        if "received_qty" in upd:
                            new_q = min(max_q, max(0, int(upd["received_qty"])))
                        elif "received" in upd:
                            new_q = max_q if bool(upd["received"]) else 0
                        else:
                            continue
                        updates_by_idx[idx] = new_q
                except (ValueError, TypeError):
                    continue

        to_promote: List[Dict[str, Any]] = []
        to_revert_by_binder: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

        for idx, new_rec in updates_by_idx.items():
            item = norm_items[idx]
            prev_rec = item["received_qty"]
            delta = new_rec - prev_rec
            if delta > 0:
                move_it = dict(item)
                move_it["quantity"] = delta
                to_promote.append(move_it)
                item["received_binder"] = destination_binder
            elif delta < 0:
                rev_binder = (item.get("received_binder") or order.target_binder_name or destination_binder or "Acquired").strip() or "Acquired"
                rev_it = dict(item)
                rev_it["quantity"] = abs(delta)
                to_revert_by_binder[rev_binder].append(rev_it)
                if new_rec == 0:
                    item["received_binder"] = ""
            item["received_qty"] = new_rec
            item["received"] = new_rec >= item["quantity"]

        moved_qty = 0
        reverted_qty = 0
        if to_promote:
            p_stats = inventory_manager.complete_order_cards_in_binder(
                user_id=user.id,
                order_items=to_promote,
                destination_binder=destination_binder,
            )
            moved_qty = p_stats["total_quantity_moved"]
        for src_b, rev_list in to_revert_by_binder.items():
            r_stats = inventory_manager.revert_order_cards_to_ordered(
                user_id=user.id,
                order_items=rev_list,
                source_binder=src_b,
            )
            reverted_qty += r_stats["total_quantity_reverted"]

        total_q = sum(it["quantity"] for it in norm_items)
        total_rec = sum(it["received_qty"] for it in norm_items)

        if total_rec >= total_q and total_q > 0:
            order.status = "completed"
            order.completed_at = utc_now()
        elif total_rec > 0:
            order.status = "partial"
            order.completed_at = None
        else:
            order.status = "shipped" if (order.tracking_number or order.shipped_at) else "ordered"
            order.completed_at = None

        order.target_binder_name = destination_binder
        order.items_json = json.dumps(norm_items)
        db.session.commit()

        return jsonify({
            "success": True,
            "order": order.to_dict(),
            "moved_to_binder_qty": moved_qty,
            "reverted_to_ordered_qty": reverted_qty,
            "binder_name": destination_binder,
        })

    @app.route("/api/orders/tcgplayer/bulk-complete", methods=["POST"])
    @login_required
    def bulk_complete_tcgplayer_orders():
        """Marks multiple tracked TCGplayer orders complete into a chosen binder."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        order_ids = data.get("order_ids") or []
        dest_binder = (data.get("binder_name") or "").strip()
        if not order_ids or not isinstance(order_ids, list):
            return jsonify({"error": "Select at least one order to complete."}), 400

        try:
            valid_ids = [int(oid) for oid in order_ids]
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid order IDs."}), 400

        orders = TCGPlayerOrder.query.filter(
            TCGPlayerOrder.id.in_(valid_ids),
            TCGPlayerOrder.user_id == user.id,
        ).all()

        completed_count = 0
        total_qty_moved = 0
        updated_orders: List[Dict[str, Any]] = []

        for order in orders:
            if order.status == "completed":
                updated_orders.append(order.to_dict())
                continue
            target_b = dest_binder or order.target_binder_name or "Acquired"
            items = order.get_items()
            rem_items = []
            upd_items = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                it_c = dict(it)
                qty = max(1, int(it_c.get("quantity") or 1))
                rec_qty = min(qty, max(0, int(it_c.get("received_qty") or (qty if it_c.get("received") else 0))))
                rem = max(0, qty - rec_qty)
                if rem > 0:
                    ri = dict(it_c)
                    ri["quantity"] = rem
                    rem_items.append(ri)
                it_c["quantity"] = qty
                it_c["received_qty"] = qty
                it_c["received"] = True
                it_c["received_binder"] = it_c.get("received_binder") or target_b
                upd_items.append(it_c)

            if rem_items:
                stats = inventory_manager.complete_order_cards_in_binder(
                    user_id=user.id,
                    order_items=rem_items,
                    destination_binder=target_b,
                )
                total_qty_moved += stats["total_quantity_moved"]

            order.items_json = json.dumps(upd_items)
            order.status = "completed"
            order.target_binder_name = target_b
            order.completed_at = utc_now()
            completed_count += 1
            updated_orders.append(order.to_dict())

        db.session.commit()
        if completed_count:
            log_activity(
                "ORDER_COMPLETED",
                details=f"Bulk completed {completed_count} TCGplayer order(s), moving {total_qty_moved} card(s)",
                user=user,
            )

        return jsonify({
            "success": True,
            "completed_count": completed_count,
            "total_quantity_moved": total_qty_moved,
            "orders": updated_orders,
            "message": f"Marked {completed_count} order(s) complete and moved {total_qty_moved} card(s) to binder.",
        })

    @app.route("/api/orders/tcgplayer/<int:order_id>", methods=["PATCH"])
    @login_required
    def update_tcgplayer_order(order_id: int):
        """Updates seller, tracking info, destination binder, or ordered/shipped status on an order."""
        user = get_current_user()
        order = db.session.get(TCGPlayerOrder, order_id)
        if not order or order.user_id != user.id:
            return jsonify({"error": "Order not found."}), 404

        data = request.get_json(silent=True) or {}
        if "seller_summary" in data and str(data["seller_summary"]).strip():
            order.seller_summary = str(data["seller_summary"]).strip()[:255]
        if "target_binder_name" in data and str(data["target_binder_name"]).strip():
            order.target_binder_name = str(data["target_binder_name"]).strip()[:255]
        if "carrier" in data:
            order.carrier = str(data["carrier"] or "").strip()[:50] or None
        if "tracking_number" in data:
            t_num = str(data["tracking_number"] or "").strip()[:120]
            order.tracking_number = t_num or None
            if t_num and not order.carrier:
                order.carrier = _infer_carrier_from_url_or_number("", t_num)
            if t_num and not data.get("tracking_url"):
                order.tracking_url = _build_tracking_url(order.carrier or "", t_num)
            elif not t_num and "tracking_url" not in data:
                order.tracking_url = None
        if "tracking_url" in data:
            order.tracking_url = str(data["tracking_url"] or "").strip()[:512] or None

        if "status" in data and order.status in ("ordered", "shipped"):
            req_status = str(data["status"] or "").strip().lower()
            if req_status in ("ordered", "shipped"):
                order.status = req_status
                if req_status == "shipped" and not order.shipped_at:
                    order.shipped_at = utc_now()
        elif order.tracking_number and order.status == "ordered":
            order.status = "shipped"
            if not order.shipped_at:
                order.shipped_at = utc_now()

        db.session.commit()
        return jsonify({"success": True, "order": order.to_dict()})

    @app.route("/api/orders/tcgplayer/<int:order_id>", methods=["DELETE"])
    @login_required
    def delete_tcgplayer_order(order_id: int):
        """Deletes a tracked TCGplayer order record and removes only its remaining unreceived 'Ordered' cards."""
        user = get_current_user()
        order = db.session.get(TCGPlayerOrder, order_id)
        if not order or order.user_id != user.id:
            return jsonify({"error": "Order not found."}), 404

        remove_ordered_cards = request.args.get("remove_ordered_cards", "true").lower() in ("true", "1", "yes")
        if order.status in ("ordered", "shipped", "partial") and remove_ordered_cards:
            ordered_rows = UserInventoryCard.query.filter(
                UserInventoryCard.user_id == user.id,
                db.func.lower(db.func.coalesce(UserInventoryCard.binder_name, "")) == "ordered",
            ).all()
            for item in order.get_items():
                if not isinstance(item, dict):
                    continue
                qty = max(1, int(item.get("quantity") or 1))
                rec_qty = min(qty, max(0, int(item.get("received_qty") or (qty if item.get("received") else 0))))
                qty_to_remove = max(0, qty - rec_qty)
                if qty_to_remove <= 0:
                    continue
                c_name = (item.get("card_name") or item.get("name") or "").strip()
                m_keys = get_card_match_keys(c_name)
                for r in ordered_rows:
                    if r.quantity > 0 and bool(get_card_match_keys(r.name) & m_keys):
                        take = min(r.quantity, qty_to_remove)
                        r.quantity -= take
                        qty_to_remove -= take
                        if r.quantity <= 0:
                            db.session.delete(r)
                        if qty_to_remove <= 0:
                            break

        ord_num = order.order_number
        db.session.delete(order)
        db.session.commit()
        inventory_manager.bump_inventory_version(user.id)

        return jsonify({
            "success": True,
            "message": f"Removed order {ord_num}.",
            "deleted_order_id": order_id,
        })

    @app.route("/api/orders/tcgplayer/duplicates", methods=["GET"])
    @login_required
    def scan_tcgplayer_order_duplicates():
        """Scans existing tracked orders for duplicates/redundant summaries and 'Ordered' binder discrepancies."""
        user = get_current_user()
        analysis = _analyze_tcgplayer_order_duplicates(user.id)
        return jsonify({
            "success": True,
            "duplicate_groups": analysis["duplicate_groups"],
            "duplicate_groups_count": analysis["duplicate_groups_count"],
            "orders_to_remove_count": analysis["orders_to_remove_count"],
            "ordered_binder_actual_qty": analysis["ordered_binder_actual_qty"],
            "ordered_binder_expected_qty": analysis["ordered_binder_expected_qty"],
            "ordered_binder_excess_qty": analysis["ordered_binder_excess_qty"],
            "ordered_binder_missing_qty": analysis["ordered_binder_missing_qty"],
        })

    @app.route("/api/orders/tcgplayer/duplicates/cleanup", methods=["POST"])
    @login_required
    def cleanup_tcgplayer_order_duplicates():
        """Merges metadata into kept orders, deletes duplicate order rows, and reconciles the 'Ordered' binder."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        reconcile_binder = bool(data.get("reconcile_ordered_binder", True))

        analysis = _analyze_tcgplayer_order_duplicates(user.id)
        removed_ids: List[int] = []

        for grp in analysis["duplicate_groups"]:
            keeper_dict = grp["keep_order"]
            keeper = db.session.get(TCGPlayerOrder, int(keeper_dict["id"]))
            if not keeper or keeper.user_id != user.id:
                continue

            if not keeper.package_fingerprint:
                keeper.package_fingerprint = compute_package_fingerprint(keeper.get_items())
            if not keeper.parent_order_number:
                keeper.parent_order_number = extract_parent_order_number(keeper.order_number or "")

            for rem_dict in grp.get("remove_orders") or []:
                dup = db.session.get(TCGPlayerOrder, int(rem_dict["id"]))
                if not dup or dup.user_id != user.id or dup.id == keeper.id:
                    continue
                if grp.get("reason") == "duplicate_package":
                    if _is_generic_seller(keeper.seller_summary or "") and not _is_generic_seller(dup.seller_summary or ""):
                        keeper.seller_summary = dup.seller_summary
                    if _is_generic_order_number(keeper.order_number or "") and not _is_generic_order_number(dup.order_number or ""):
                        keeper.order_number = dup.order_number
                        keeper.parent_order_number = extract_parent_order_number(dup.order_number or "")
                    if not keeper.tracking_number and dup.tracking_number:
                        keeper.tracking_number = dup.tracking_number
                        keeper.carrier = keeper.carrier or dup.carrier
                        keeper.tracking_url = keeper.tracking_url or dup.tracking_url
                    if not keeper.email_message_id and dup.email_message_id:
                        keeper.email_message_id = dup.email_message_id
                    if keeper.status == "ordered" and dup.status == "shipped":
                        keeper.status = "shipped"
                        keeper.shipped_at = keeper.shipped_at or dup.shipped_at or utc_now()
                db.session.delete(dup)
                removed_ids.append(dup.id)

        db.session.flush()

        binder_stats = {"removed_excess_qty": 0, "added_missing_qty": 0, "final_ordered_qty": analysis["ordered_binder_expected_qty"]}
        if reconcile_binder:
            binder_stats = inventory_manager.reconcile_ordered_binder(
                user_id=user.id,
                expected_unreceived_items=analysis["expected_unreceived_items"],
            )
        else:
            db.session.commit()

        log_activity(
            "ORDER_DUPLICATE_CLEANUP",
            details=f"Cleaned {len(removed_ids)} duplicate TCGplayer order(s); adjusted Ordered binder (-{binder_stats['removed_excess_qty']}/+{binder_stats['added_missing_qty']})",
            user=user,
        )

        return jsonify({
            "success": True,
            "removed_orders_count": len(removed_ids),
            "removed_order_ids": removed_ids,
            "binder_reconciliation": binder_stats,
            "message": f"Removed {len(removed_ids)} duplicate order(s) and reconciled Ordered binder ({binder_stats['final_ordered_qty']} card(s) in transit).",
        })

    @app.route("/api/card/price-intel")
    @login_required
    def card_price_intel():
        """Returns real-time price intelligence and good-price deal targets for a card."""
        name = request.args.get("name", "").strip()
        finish = request.args.get("finish", "nonfoil").strip().lower()
        set_code = request.args.get("set_code", "").strip().upper() or None

        if not name:
            return jsonify({"error": "Card name required."}), 400

        market_price = None
        if set_code and set_code != "ANY":
            prints = scryfall_provider.search_card_prints(name)
            match_print = next((p for p in prints if p.get("set_code", "").upper() == set_code), None)
            if match_print and match_print.get("prices"):
                p_dict = match_print["prices"]
                p_val = p_dict.get("usd_foil") if finish == "foil" else (p_dict.get("usd_etched") if finish == "etched" else p_dict.get("usd"))
                if p_val:
                    try:
                        market_price = float(p_val)
                    except (ValueError, TypeError):
                        pass
        else:
            cheapest = scryfall_provider.get_cheapest_tcgplayer_price(name, finish=finish)
            market_price = cheapest.get("price") if cheapest and cheapest.get("in_stock") else None

        good_target = round(market_price * 0.90, 2) if market_price and market_price > 0 else None
        great_target = round(market_price * 0.80, 2) if market_price and market_price > 0 else None
        fair_target = round(market_price, 2) if market_price and market_price > 0 else None

        return jsonify({
            "name": name,
            "finish": finish,
            "market_price": market_price,
            "targets": {
                "great_deal_20": great_target,
                "good_deal_10": good_target,
                "fair_market": fair_target,
            }
        })

    @app.route("/api/user/settings", methods=["GET"])
    @login_required
    def get_user_settings():
        """Returns the authenticated user's profile and notification settings."""
        user = get_current_user(attached=True)
        return jsonify({
            "user": user.to_dict(),
            "discord_webhook_url": user.discord_webhook_url,
            "global_discord_webhook_set": bool(Config.DISCORD_WEBHOOK_URL),
        })

    @app.route("/api/user/settings/webhook", methods=["POST"])
    @login_required
    def update_user_discord_webhook():
        """Updates or clears the authenticated user's private Discord Webhook URL."""
        user = get_current_user(attached=True)
        data = request.get_json(silent=True) or {}
        raw_url = data.get("discord_webhook_url")

        if raw_url is not None and str(raw_url).strip() != "":
            valid, clean_url_or_err = User.validate_discord_webhook_url(raw_url)
            if not valid:
                return jsonify({"error": clean_url_or_err}), 400
            user.discord_webhook_url = clean_url_or_err
        else:
            user.discord_webhook_url = None

        db.session.commit()
        _invalidate_user_cache(user.id)
        log_activity("SETTINGS_UPDATE", details="Updated Discord Webhook configuration", user=user)
        return jsonify({
            "message": "Discord webhook configuration saved successfully.",
            "discord_webhook_url": user.discord_webhook_url,
            "user": user.to_dict(),
        }), 200

    @app.route("/api/discord/test", methods=["POST"])
    @login_required
    def test_discord_webhook():
        """Test Discord webhook integration with optional candidate URL."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        target_url = data.get("webhook_url") or data.get("discord_webhook_url")

        success, msg = deal_engine.send_test_discord_notification(webhook_url=target_url, user=user)
        if success:
            return jsonify({"message": msg}), 200
        return jsonify({"error": msg}), 400

    @app.route("/api/settings/telemetry")
    @login_required
    def get_telemetry():
        """Returns current surveillance cadence, worker heartbeat, and telemetry status."""
        user = get_current_user()
        keys = [
            "poll_interval_hours",
            "auto_poll_enabled",
            "notify_mm_stock_enabled",
            "notify_ck_stock_enabled",
            "notify_scg_stock_enabled",
            "notify_csi_stock_enabled",
            "notify_gsg_stock_enabled",
            "notify_tof_stock_enabled",
            "notify_mp_stock_enabled",
            "ebay_link_mode",
            "last_poll_time",
            "last_poll_status",
            "last_poll_count",
            "last_poll_deals",
            "worker_heartbeat",
            "worker_status",
        ]
        vals = SystemSetting.get_many(keys)

        def _parse_bool(k: str, default: bool = True) -> bool:
            v = vals.get(k)
            if v is not None and v != "":
                return v.strip().lower() in ("true", "1", "yes", "on")
            return default

        try:
            interval_hours = float(vals["poll_interval_hours"]) if vals.get("poll_interval_hours") else Config.POLL_INTERVAL_HOURS
        except (ValueError, TypeError):
            interval_hours = Config.POLL_INTERVAL_HOURS

        auto_enabled = _parse_bool("auto_poll_enabled", True)
        notify_mm_stock = _parse_bool("notify_mm_stock_enabled", True)
        notify_ck_stock = _parse_bool("notify_ck_stock_enabled", True)
        notify_scg_stock = _parse_bool("notify_scg_stock_enabled", True)
        notify_csi_stock = _parse_bool("notify_csi_stock_enabled", True)
        notify_gsg_stock = _parse_bool("notify_gsg_stock_enabled", True)
        notify_tof_stock = _parse_bool("notify_tof_stock_enabled", True)
        notify_mp_stock = _parse_bool("notify_mp_stock_enabled", True)
        ebay_link_mode = vals.get("ebay_link_mode") or "direct"
        last_poll_time = vals.get("last_poll_time") or None
        last_poll_status = vals.get("last_poll_status") or "No surveillance cycles recorded."
        last_poll_count = vals.get("last_poll_count") or "0"
        last_poll_deals = vals.get("last_poll_deals") or "0"
        worker_heartbeat = vals.get("worker_heartbeat") or None
        worker_status = vals.get("worker_status") or "standby"

        return jsonify({
            "poll_interval_hours": interval_hours,
            "auto_poll_enabled": auto_enabled,
            "notify_mm_stock_enabled": notify_mm_stock,
            "notify_ck_stock_enabled": notify_ck_stock,
            "notify_scg_stock_enabled": notify_scg_stock,
            "notify_csi_stock_enabled": notify_csi_stock,
            "notify_gsg_stock_enabled": notify_gsg_stock,
            "notify_tof_stock_enabled": notify_tof_stock,
            "notify_mp_stock_enabled": notify_mp_stock,
            "ebay_link_mode": ebay_link_mode,
            "last_poll_time": last_poll_time,
            "recent_poll_times": SystemSetting.get_recent_successful_runs("registry", limit=3),
            "last_poll_status": last_poll_status,
            "last_poll_count": int(last_poll_count) if str(last_poll_count).isdigit() else 0,
            "last_poll_deals": int(last_poll_deals) if str(last_poll_deals).isdigit() else 0,
            "worker_heartbeat": worker_heartbeat,
            "worker_status": worker_status,
            "user_discord_webhook_url": user.discord_webhook_url if user else None,
            "global_discord_webhook_set": bool(Config.DISCORD_WEBHOOK_URL),
        })

    @app.route("/api/settings/cadence", methods=["POST"])
    @login_required
    def update_cadence():
        """Updates surveillance cadence interval, auto-refresh toggle, and alert preferences."""
        data = request.get_json(silent=True) or {}
        interval_raw = data.get("poll_interval_hours")
        auto_enabled_raw = data.get("auto_poll_enabled")
        notify_mm_raw = data.get("notify_mm_stock_enabled")
        notify_ck_raw = data.get("notify_ck_stock_enabled")
        notify_scg_raw = data.get("notify_scg_stock_enabled")
        notify_csi_raw = data.get("notify_csi_stock_enabled")
        notify_gsg_raw = data.get("notify_gsg_stock_enabled")
        notify_tof_raw = data.get("notify_tof_stock_enabled")
        notify_mp_raw = data.get("notify_mp_stock_enabled")
        ebay_mode_raw = data.get("ebay_link_mode")

        updates: dict[str, any] = {}
        if interval_raw is not None:
            try:
                interval_float = float(interval_raw)
                if interval_float <= 0:
                    return jsonify({"error": "Interval must be greater than 0 hours."}), 400
                updates["poll_interval_hours"] = round(interval_float, 2)
            except (ValueError, TypeError):
                return jsonify({"error": "Invalid interval value."}), 400

        if auto_enabled_raw is not None:
            updates["auto_poll_enabled"] = "true" if bool(auto_enabled_raw) else "false"
        if notify_mm_raw is not None:
            updates["notify_mm_stock_enabled"] = "true" if bool(notify_mm_raw) else "false"
        if notify_ck_raw is not None:
            updates["notify_ck_stock_enabled"] = "true" if bool(notify_ck_raw) else "false"
        if notify_scg_raw is not None:
            updates["notify_scg_stock_enabled"] = "true" if bool(notify_scg_raw) else "false"
        if notify_csi_raw is not None:
            updates["notify_csi_stock_enabled"] = "true" if bool(notify_csi_raw) else "false"
        if notify_gsg_raw is not None:
            updates["notify_gsg_stock_enabled"] = "true" if bool(notify_gsg_raw) else "false"
        if notify_tof_raw is not None:
            updates["notify_tof_stock_enabled"] = "true" if bool(notify_tof_raw) else "false"
        if notify_mp_raw is not None:
            updates["notify_mp_stock_enabled"] = "true" if bool(notify_mp_raw) else "false"
        if ebay_mode_raw is not None:
            updates["ebay_link_mode"] = "search" if str(ebay_mode_raw).lower() == "search" else "direct"

        if updates:
            SystemSetting.set_many(updates)

        current_interval = SystemSetting.get_float("poll_interval_hours", default=Config.POLL_INTERVAL_HOURS)
        current_auto = SystemSetting.get_bool("auto_poll_enabled", default=True)
        current_mm = SystemSetting.get_bool("notify_mm_stock_enabled", default=True)
        current_ck = SystemSetting.get_bool("notify_ck_stock_enabled", default=True)
        current_scg = SystemSetting.get_bool("notify_scg_stock_enabled", default=True)
        current_csi = SystemSetting.get_bool("notify_csi_stock_enabled", default=True)
        current_gsg = SystemSetting.get_bool("notify_gsg_stock_enabled", default=True)
        current_tof = SystemSetting.get_bool("notify_tof_stock_enabled", default=True)
        current_mp = SystemSetting.get_bool("notify_mp_stock_enabled", default=True)
        current_ebay = SystemSetting.get_val("ebay_link_mode", default="direct")

        return jsonify({
            "message": f"Surveillance configuration committed: every {current_interval}h ({'Active' if current_auto else 'Paused'}).",
            "poll_interval_hours": current_interval,
            "auto_poll_enabled": current_auto,
            "notify_mm_stock_enabled": current_mm,
            "notify_ck_stock_enabled": current_ck,
            "notify_scg_stock_enabled": current_scg,
            "notify_csi_stock_enabled": current_csi,
            "notify_gsg_stock_enabled": current_gsg,
            "notify_tof_stock_enabled": current_tof,
            "notify_mp_stock_enabled": current_mp,
            "ebay_link_mode": current_ebay,
        })

    @app.route("/api/settings/ebay-preference", methods=["POST"])
    @login_required
    def update_ebay_preference():
        """Updates global default eBay link navigation mode."""
        data = request.get_json(silent=True) or {}
        mode = "search" if str(data.get("ebay_link_mode", "")).lower() == "search" else "direct"
        SystemSetting.set_val("ebay_link_mode", mode)
        return jsonify({
            "message": f"eBay default navigation updated to {'Direct Lowest Listing' if mode == 'direct' else 'Search Results Page'}.",
            "ebay_link_mode": mode,
        })

    @app.route("/api/worker/trigger", methods=["POST"])
    @login_required
    def trigger_worker_poll():
        """Signals the standalone worker via database flag and runs manual price poll."""
        SystemSetting.set_val("manual_poll_requested", "true")
        results = deal_engine.poll_all_cards(notify=True)
        return jsonify({
            "message": f"Surveillance scan completed: {len(results)} targets refreshed.",
            "count": len(results),
        })

    # ---------------------------------------------------------
    # Commander Deck Intelligence & Gemini AI Analysis Routes
    # ---------------------------------------------------------
    _gemini_models_cache: dict[str, tuple[float, list]] = {}

    def _get_cached_gemini_models(effective_key: str) -> list:
        """Caches Gemini model availability list for 5 minutes to avoid blocking page navigations."""
        if not effective_key:
            return GEMINI_SUPPORTED_MODELS
        import time
        now_ts = time.time()
        cached = _gemini_models_cache.get(effective_key)
        if cached and (now_ts - cached[0]) < 300:
            return cached[1]
        models = GeminiAnalyzer.get_available_models(effective_key)
        _gemini_models_cache[effective_key] = (now_ts, models)
        return models

    def _query_user_recent_decks(user):
        """Queries user's Commander decks (large AI JSON blobs deferred by model configuration)."""
        if not user:
            return []
        query = DeckAnalysis.query if user.is_admin else DeckAnalysis.query.filter(
            db.or_(DeckAnalysis.user_id == user.id, DeckAnalysis.user_id == None)
        )
        return query.order_by(DeckAnalysis.created_at.desc()).limit(100).all()

    BASIC_LAND_NAMES = {
        "plains", "island", "swamp", "mountain", "forest", "wastes",
        "snow-covered plains", "snow-covered island", "snow-covered swamp",
        "snow-covered mountain", "snow-covered forest"
    }

    def _attach_ownership_and_allocations(deck_dict: dict, user_id: Optional[int]) -> dict:
        """Enriches deck cards_data with collection binder ownership, other deck allocations,
        and copy deficit conflict warnings, plus an overall ownership_summary."""
        if not deck_dict or not user_id:
            return deck_dict

        cards_data = deck_dict.get("cards_data")
        if not cards_data or not isinstance(cards_data, list):
            return deck_dict

        try:
            # 1. Fetch user inventory cards (lightweight rows)
            inv_rows = inventory_manager.get_owned_rows(user_id)
            owned_map: Dict[str, int] = defaultdict(int)
            for c_name, c_qty, _ in inv_rows:
                qty = max(1, int(c_qty or 1))
                for k in get_card_match_keys(c_name):
                    owned_map[k] += qty

            # 2. Fetch user watchlist items
            watched_items = WatchlistItem.query.filter_by(user_id=user_id, is_active=True).all()
            watched_map: Dict[str, bool] = {}
            for wi in watched_items:
                for k in get_card_match_keys(wi.name):
                    watched_map[k] = bool(wi.is_deal)

            # 3. Cross-deck card allocations
            allocations = InventoryManager.get_user_card_allocations(user_id, current_deck_id=deck_dict.get("id"))

            # 4. Enrich each card in deck_dict
            total_deck_cards = 0
            owned_card_count = 0
            unowned_card_count = 0
            shared_card_count = 0
            conflict_card_count = 0
            cost_to_complete = 0.0

            for c in cards_data:
                c_name = c.get("name", "").strip()
                if not c_name:
                    continue
                qty = max(1, int(c.get("quantity", 1)))
                total_deck_cards += qty
                clean_name = c_name.lower()
                clean_front = clean_name.split(" // ")[0].strip() if " // " in clean_name else clean_name
                type_line = (c.get("type_line") or "").lower()
                is_basic = (clean_name in BASIC_LAND_NAMES or clean_front in BASIC_LAND_NAMES or ("basic" in type_line and "land" in type_line))

                keys = get_card_match_keys(c_name)
                owned_qty = max((owned_map.get(k, 0) for k in keys), default=0)

                # Match allocation
                alloc_info = next((allocations[k] for k in keys if k in allocations), None)
                other_decks = []
                allocated_total = qty
                if alloc_info:
                    other_decks = [d for d in alloc_info.get("decks", []) if not d.get("is_current")]
                    has_current = any(d.get("is_current") for d in alloc_info.get("decks", []))
                    if has_current:
                        allocated_total = alloc_info.get("total_allocated", qty)
                    else:
                        allocated_total = alloc_info.get("total_allocated", 0) + qty

                deficit = 0 if is_basic else (max(0, allocated_total - owned_qty) if other_decks else 0)
                is_watched = any(k in watched_map for k in keys)
                is_deal = any(watched_map.get(k, False) for k in keys)

                is_owned = (owned_qty > 0) or is_basic
                if is_owned:
                    owned_card_count += qty
                else:
                    unowned_card_count += qty
                    card_price = float(c.get("price") or c.get("price_usd") or 0.0)
                    cost_to_complete += card_price * qty

                if other_decks:
                    shared_card_count += 1
                if other_decks and deficit > 0:
                    conflict_card_count += 1

                c["owned_qty"] = owned_qty
                c["is_owned"] = is_owned
                c["other_decks"] = other_decks
                c["other_deck_count"] = len(other_decks)
                c["allocated_total"] = allocated_total
                c["copy_deficit"] = deficit
                c["is_watched"] = is_watched
                c["is_deal"] = is_deal

            deck_dict["ownership_summary"] = {
                "total_cards": total_deck_cards,
                "owned_count": owned_card_count,
                "owned_cards": owned_card_count,
                "unowned_count": unowned_card_count,
                "unowned_cards": unowned_card_count,
                "shared_count": shared_card_count,
                "shared_cards": shared_card_count,
                "conflict_count": conflict_card_count,
                "deficit_conflicts": conflict_card_count,
                "cost_to_complete": round(cost_to_complete, 2),
                "unowned_est_cost": round(cost_to_complete, 2),
                "owned_pct": round((owned_card_count / total_deck_cards * 100.0), 1) if total_deck_cards > 0 else 100.0,
            }
        except Exception as e:
            logger.error(f"Error enriching deck ownership and allocations: {e}", exc_info=True)

        return deck_dict

    def _compute_fleet_stats(recent_decks, user_id=None):
        """Helper to aggregate high-level Commander fleet portfolio metrics."""
        fleet_count = len(recent_decks)
        total_portfolio_value = 0.0
        cmc_sum = 0.0
        cmc_count = 0
        power_sum = 0.0
        power_count = 0
        color_freq = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0, "C": 0}
        power_brackets = {"Casual (1-4)": 0, "Focused (5-6)": 0, "Optimized (7-8)": 0, "High Power / cEDH (9-10)": 0, "Pre-AI Ready": 0}
        archetype_freq: Dict[str, int] = defaultdict(int)

        # Inventory owned copy lookup for deficit calculation
        owned_map: Dict[str, int] = defaultdict(int)
        if user_id:
            try:
                inv_rows = inventory_manager.get_owned_rows(user_id)
                for c_name, c_qty, _ in inv_rows:
                    qty = max(1, int(c_qty or 1))
                    for k in get_card_match_keys(c_name):
                        owned_map[k] += qty
            except Exception as e:
                logger.error(f"Error loading inventory for fleet stats: {e}")

        # Card usage aggregation across fleet
        staple_tracker: Dict[str, Dict[str, Any]] = {}

        deck_dicts = []
        for d in recent_decks:
            d_dict = d.to_dict(include_full=False)
            d_dict["archetype"] = d.archetype or d_dict.get("archetype") or "Midrange"
            d_dict["synergy_score"] = (d.get_stats().get("rule_evaluation") or {}).get("synergy_score", 0)
            deck_dicts.append(d_dict)

            # Archetype breakdown
            arch = d.archetype or "Midrange"
            archetype_freq[arch] += 1

            # Value (already resolved in d_dict)
            val = d_dict.get("total_value")
            if val is not None:
                total_portfolio_value += float(val)

            # CMC (already resolved in d_dict)
            cmc = d_dict.get("avg_cmc")
            if cmc is not None and float(cmc) > 0:
                cmc_sum += float(cmc)
                cmc_count += 1

            # Power level & bracket
            if d.power_level is not None:
                pwr = float(d.power_level)
                power_sum += pwr
                power_count += 1
                if pwr < 5.0:
                    power_brackets["Casual (1-4)"] += 1
                elif pwr < 7.0:
                    power_brackets["Focused (5-6)"] += 1
                elif pwr < 9.0:
                    power_brackets["Optimized (7-8)"] += 1
                else:
                    power_brackets["High Power / cEDH (9-10)"] += 1
            else:
                power_brackets["Pre-AI Ready"] += 1

            # Colors (already resolved in d_dict)
            cols = d_dict.get("color_identity") or []
            if not cols:
                color_freq["C"] += 1
            else:
                for c in cols:
                    if c in color_freq:
                        color_freq[c] += 1

            # Staple tracking across parsed cards
            try:
                parsed_cards = d.get_parsed_cards()
                for c in parsed_cards:
                    c_name = c.get("name", "").strip()
                    if not c_name:
                        continue
                    clean_name = c_name.lower()
                    clean_front = clean_name.split(" // ")[0].strip() if " // " in clean_name else clean_name
                    type_line = (c.get("type_line") or "").lower()
                    if clean_name in BASIC_LAND_NAMES or clean_front in BASIC_LAND_NAMES or ("basic" in type_line and "land" in type_line):
                        continue

                    primary_key = clean_front
                    qty = max(1, int(c.get("quantity", 1)))
                    price_val = float(c.get("price") or c.get("price_usd") or 0.0)

                    if primary_key not in staple_tracker:
                        staple_tracker[primary_key] = {
                            "name": c_name,
                            "type_line": c.get("type_line", "Card"),
                            "mana_cost": c.get("mana_cost", ""),
                            "cmc": c.get("cmc", 0),
                            "image_uri": c.get("image_uri") or c.get("small_image_uri") or "",
                            "price": price_val,
                            "deck_count": 0,
                            "total_allocated": 0,
                            "decks": [],
                        }

                    entry = staple_tracker[primary_key]
                    entry["deck_count"] += 1
                    entry["total_allocated"] += qty
                    entry["decks"].append({
                        "id": d.id,
                        "name": d.deck_name,
                        "commander_name": d.commander_name,
                        "quantity": qty,
                    })
                    if not entry["image_uri"] and (c.get("image_uri") or c.get("small_image_uri")):
                        entry["image_uri"] = c.get("image_uri") or c.get("small_image_uri")
                    if price_val > 0 and entry["price"] == 0:
                        entry["price"] = price_val
            except Exception as e:
                logger.error(f"Error parsing cards for fleet staples in deck {d.id}: {e}")

        # Compute owned and copy deficits for shared staples (present in >= 2 decks)
        shared_staples = []
        for primary_key, st in staple_tracker.items():
            if st["deck_count"] >= 2:
                keys = get_card_match_keys(st["name"])
                owned_qty = max((owned_map.get(k, 0) for k in keys), default=0) if user_id else 0
                deficit = max(0, st["total_allocated"] - owned_qty)
                st["owned_qty"] = owned_qty
                st["deficit"] = deficit
                shared_staples.append(st)

        shared_staples.sort(key=lambda s: (s["deck_count"], s["deficit"], s["total_allocated"]), reverse=True)
        shared_staples = shared_staples[:50]

        archetype_distribution = [
            {"archetype": arch, "count": count, "percent": round((count / fleet_count * 100.0), 1) if fleet_count > 0 else 0}
            for arch, count in sorted(archetype_freq.items(), key=lambda x: x[1], reverse=True)
        ]

        avg_fleet_cmc = round(cmc_sum / cmc_count, 2) if cmc_count > 0 else 0.0
        avg_fleet_power = round(power_sum / power_count, 1) if power_count > 0 else None
        avg_deck_value = round(total_portfolio_value / fleet_count, 2) if fleet_count > 0 else 0.0

        fleet_stats = {
            "total_decks": fleet_count,
            "total_portfolio_value": round(total_portfolio_value, 2),
            "avg_deck_value": avg_deck_value,
            "avg_fleet_cmc": avg_fleet_cmc,
            "avg_fleet_power": avg_fleet_power,
            "color_frequencies": color_freq,
            "power_brackets": power_brackets,
            "archetype_distribution": archetype_distribution,
            "shared_staples": shared_staples,
        }
        return deck_dicts, fleet_stats

    @app.route("/commander")
    @app.route("/deck-analyzer")
    @login_required
    def commander_hub_page():
        """Commander Hub - Fleet Overview & Strategic Command Station."""
        user = get_current_user()
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        has_gemini_key = bool(effective_key)

        available_models = _get_cached_gemini_models(effective_key)
        recent_decks = _query_user_recent_decks(user)
        deck_dicts, fleet_stats = _compute_fleet_stats(recent_decks, user_id=user.id if user else None)

        log_activity("PAGE_VIEW", details="Accessed Commander Deck Hub", user=user)

        initial_view = request.args.get("view", "vault")
        initial_deck_id = request.args.get("deck_id")
        initial_tab = request.args.get("tab")

        return render_template(
            "commander_hub.html",
            has_gemini_key=has_gemini_key,
            supported_models=available_models,
            default_model=SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL),
            recent_decks=deck_dicts,
            decks=deck_dicts,
            fleet_stats=fleet_stats,
            active_tab="deck_analyzer",
            initial_view=initial_view,
            initial_deck_id=initial_deck_id,
            initial_tab=initial_tab,
        )

    @app.route("/commander/analyzer")
    @app.route("/commander/analyzer/<int:deck_id>")
    @login_required
    def commander_analyzer_page(deck_id=None):
        """Direct route to Deck Inspector / Analyzer view."""
        user = get_current_user()
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        has_gemini_key = bool(effective_key)
        available_models = _get_cached_gemini_models(effective_key)
        recent_decks = _query_user_recent_decks(user)

        deck_dicts, fleet_stats = _compute_fleet_stats(recent_decks, user_id=user.id if user else None)
        target_id = deck_id or request.args.get("deck_id")
        log_activity("PAGE_VIEW", details=f"Accessed Commander Analyzer for Deck {target_id or 'New'}", user=user)

        return render_template(
            "commander_hub.html",
            has_gemini_key=has_gemini_key,
            supported_models=available_models,
            default_model=SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL),
            recent_decks=deck_dicts,
            decks=deck_dicts,
            fleet_stats=fleet_stats,
            active_tab="deck_analyzer",
            initial_view="inspector",
            initial_deck_id=target_id,
            initial_tab=request.args.get("tab", "stats"),
        )

    @app.route("/commander/compare")
    @app.route("/deck-overview")
    @login_required
    def commander_compare_page():
        """Commander Deck Overview & Head-to-Head Comparison Station."""
        user = get_current_user()
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        has_gemini_key = bool(effective_key)
        available_models = _get_cached_gemini_models(effective_key)
        recent_decks = _query_user_recent_decks(user)

        deck_dicts, fleet_stats = _compute_fleet_stats(recent_decks)
        log_activity("PAGE_VIEW", details="Accessed Commander Compare", user=user)

        return render_template(
            "commander_hub.html",
            has_gemini_key=has_gemini_key,
            supported_models=available_models,
            default_model=SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL),
            recent_decks=deck_dicts,
            decks=deck_dicts,
            fleet_stats=fleet_stats,
            active_tab="deck_analyzer",
            initial_view="compare",
        )

    @app.route("/commander/upgrades/<int:deck_id>")
    @login_required
    def commander_upgrades_page(deck_id):
        """Direct route to Deck Upgrades tab."""
        user = get_current_user()
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        has_gemini_key = bool(effective_key)
        available_models = _get_cached_gemini_models(effective_key)
        recent_decks = _query_user_recent_decks(user)

        deck_dicts, fleet_stats = _compute_fleet_stats(recent_decks)
        log_activity("PAGE_VIEW", details=f"Accessed Commander Upgrades for Deck {deck_id}", user=user)

        return render_template(
            "commander_hub.html",
            has_gemini_key=has_gemini_key,
            supported_models=available_models,
            default_model=SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL),
            recent_decks=deck_dicts,
            decks=deck_dicts,
            fleet_stats=fleet_stats,
            active_tab="deck_analyzer",
            initial_view="inspector",
            initial_deck_id=deck_id,
            initial_tab="upgrades",
        )

    @app.route("/commander/import")
    @login_required
    def commander_import_page():
        """Direct route to Deck Ingestion / Import Station."""
        user = get_current_user()
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        has_gemini_key = bool(effective_key)
        available_models = _get_cached_gemini_models(effective_key)
        recent_decks = _query_user_recent_decks(user)

        deck_dicts, fleet_stats = _compute_fleet_stats(recent_decks)
        log_activity("PAGE_VIEW", details="Accessed Commander Import Station", user=user)

        return render_template(
            "commander_hub.html",
            has_gemini_key=has_gemini_key,
            supported_models=available_models,
            default_model=SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL),
            recent_decks=deck_dicts,
            decks=deck_dicts,
            fleet_stats=fleet_stats,
            active_tab="deck_analyzer",
            initial_view="ingest",
        )

    deck_analyzer = DeckAnalyzer(scryfall_provider=scryfall_provider)
    deck_comparator = DeckComparator()

    def _enrich_and_compute_deck_metadata(parsed: dict) -> dict:
        """Helper to batch-enrich parsed deck cards with Scryfall metadata and calculate all tactical stats via DeckAnalyzer."""
        card_names = [c["name"] for c in parsed.get("cards", [])]
        scryfall_map, unresolved = scryfall_provider.get_cards_collection(card_names)

        enriched_cards = []
        for c in parsed.get("cards", []):
            raw_name = c["name"]
            name = normalize_card_name(raw_name)
            qty = c.get("quantity", 1)
            meta = scryfall_map.get(name.lower(), {})
            if not meta:
                for k in get_card_match_keys(name):
                    if k in scryfall_map:
                        meta = scryfall_map[k]
                        break

            img_uri = meta.get("image_uri") or meta.get("small_image_uri") or c.get("image_uri")
            small_img = meta.get("small_image_uri") or c.get("small_image_uri") or img_uri
            art_crop = meta.get("art_crop_uri") or img_uri
            price_usd = meta.get("prices", {}).get("usd") or c.get("price_usd")
            card_cmc = meta.get("cmc") if meta.get("cmc") is not None else (c.get("cmc") if c.get("cmc") is not None else 0)

            card_obj = {
                "name": name,
                "quantity": qty,
                "section": c.get("section", "mainboard"),
                "set_code": c.get("set_code") or meta.get("set_code", ""),
                "collector_number": c.get("collector_number") or meta.get("collector_number", ""),
                "image_uri": img_uri,
                "small_image_uri": small_img,
                "art_crop_uri": art_crop,
                "mana_cost": meta.get("mana_cost", "") or c.get("mana_cost", ""),
                "cmc": card_cmc,
                "type_line": meta.get("type_line", "Unknown"),
                "oracle_text": meta.get("oracle_text", ""),
                "colors": meta.get("colors", []),
                "color_identity": meta.get("color_identity", []),
                "rarity": meta.get("rarity", ""),
                "price_usd": price_usd,
                "price_usd_foil": meta.get("prices", {}).get("usd_foil"),
                "tcgplayer_url": meta.get("tcgplayer_url"),
                "card_faces": meta.get("card_faces", []) or c.get("card_faces", []),
                "produced_mana": meta.get("produced_mana", []) or c.get("produced_mana", []),
                "keywords": meta.get("keywords", []) or c.get("keywords", []),
                "legalities": meta.get("legalities", {}) or c.get("legalities", {}),
            }
            enriched_cards.append(card_obj)

        # Commander artwork
        commander_art = parsed.get("commander_art")
        if not commander_art:
            for cmd_name in parsed.get("commander", []):
                clean_cmd = normalize_card_name(cmd_name)
                cmd_meta = scryfall_map.get(clean_cmd.lower(), {})
                if not cmd_meta:
                    for k in get_card_match_keys(clean_cmd):
                        if k in scryfall_map:
                            cmd_meta = scryfall_map[k]
                            break
                if cmd_meta.get("art_crop_uri"):
                    commander_art = cmd_meta["art_crop_uri"]
                    break
                elif cmd_meta.get("image_uri"):
                    commander_art = cmd_meta["image_uri"]
                    break

        clean_deck_name = fix_mojibake(re.sub(r"<[^>]+>", "", parsed.get("deck_name", "Commander Deck"))).strip()
        is_pauper_flag = bool(parsed.get("is_pauper") or parsed.get("deck_format") == "pauper_commander")
        format_flag = "pauper_commander" if is_pauper_flag else (parsed.get("deck_format") or "commander")

        deck_payload = {
            "deck_name": clean_deck_name or "Commander Deck",
            "commander": [re.sub(r"<[^>]+>", "", c).strip() for c in parsed.get("commander", [])],
            "commander_art": commander_art,
            "cards": enriched_cards,
            "source_type": parsed.get("source_type", "text"),
            "raw_text": parsed.get("raw_text", ""),
            "is_pauper": is_pauper_flag,
            "deck_format": format_flag,
        }

        analyzed = deck_analyzer.analyze(deck_payload)

        return {
            "deck_name": analyzed["deck_name"],
            "commander": analyzed["commander"],
            "commander_art": commander_art,
            "cards": analyzed["cards"],
            "total_cards": analyzed["total_cards"],
            "source_type": parsed.get("source_type", "text"),
            "raw_text": parsed.get("raw_text", ""),
            "unresolved_cards": unresolved,
            "stats": analyzed["stats"],
            "scryfall_map": scryfall_map,
            "is_pauper": analyzed.get("is_pauper", is_pauper_flag),
            "deck_format": analyzed.get("deck_format", format_flag),
            "rule_evaluation": analyzed.get("rule_evaluation") or analyzed.get("stats", {}).get("rule_evaluation", {}),
        }

    @app.route("/api/deck/parse", methods=["POST"])
    @login_required
    def api_deck_parse():
        """Parses deck list or ManaBox URL into structured card format with Scryfall metadata."""
        data = request.get_json(silent=True) or {}
        source = data.get("source", "").strip()
        source_type = data.get("source_type", "auto").strip()
        is_pauper_input = data.get("is_pauper")

        if not source:
            return jsonify({"error": "No deck source or card list provided."}), 400

        try:
            parsed = DeckParser.parse(source, source_type=source_type, is_pauper=is_pauper_input)
            enriched = _enrich_and_compute_deck_metadata(parsed)
            return jsonify({"success": True, **enriched})
        except DeckParseError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error(f"Unexpected error in api_deck_parse: {e}", exc_info=True)
            return jsonify({"error": f"Failed to parse deck: {str(e)}"}), 500

    @app.route("/api/deck/save", methods=["POST"])
    @login_required
    def api_deck_save():
        """Parses, enriches with Scryfall metadata, and saves a deck directly to the user's Vault without running AI."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        source = data.get("source", "").strip()
        source_type = data.get("source_type", "auto").strip()
        provided_deck = data.get("deck_data")

        try:
            if provided_deck and "cards" in provided_deck:
                deck_data = provided_deck
            else:
                if not source:
                    return jsonify({"error": "No deck source provided."}), 400
                is_pauper_in = data.get("is_pauper")
                parsed = DeckParser.parse(source, source_type=source_type, is_pauper=is_pauper_in)
                deck_data = _enrich_and_compute_deck_metadata(parsed)

            stats = deck_data.get("stats", {})
            cmdr_name = ", ".join(deck_data.get("commander", [])) or "Commander"
            color_id_str = ",".join(stats.get("color_identity", []))

            is_pauper_flag = bool(
                deck_data.get("is_pauper")
                or data.get("is_pauper")
                or deck_data.get("deck_format") == "pauper_commander"
                or data.get("deck_format") == "pauper_commander"
            )
            format_flag = "pauper_commander" if is_pauper_flag else (deck_data.get("deck_format") or data.get("deck_format") or "commander")

            import json
            deck_entry = DeckAnalysis(
                user_id=user.id if user else None,
                deck_name=deck_data.get("deck_name", "Commander Deck"),
                commander_name=cmdr_name,
                commander_art=deck_data.get("commander_art"),
                source_url=source if source.startswith("http") else None,
                source_type=deck_data.get("source_type", "text"),
                raw_decklist=deck_data.get("raw_text", ""),
                cards_data=json.dumps(deck_data.get("cards", [])),
                stats_json=json.dumps(stats),
                analysis_json=None,
                total_cards=deck_data.get("total_cards", 100),
                total_value=stats.get("total_value"),
                avg_cmc=stats.get("avg_cmc"),
                color_identity=color_id_str,
                is_pauper=is_pauper_flag,
                deck_format=format_flag,
            )
            db.session.add(deck_entry)
            db.session.commit()

            log_activity("DECK_SAVE", details=f"Saved Commander deck '{deck_entry.deck_name}' to Vault", user=user)

            return jsonify({
                "success": True,
                "analysis_id": deck_entry.id,
                "deck": deck_entry.to_dict(include_full=True),
            })
        except DeckParseError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error(f"Error in api_deck_save: {e}", exc_info=True)
            return jsonify({"error": f"Failed to save deck: {str(e)}"}), 500

    @app.route("/api/deck/bulk-import", methods=["POST"])
    @login_required
    def api_deck_bulk_import():
        """Batch-imports multiple ManaBox/Moxfield/Archidekt links into the user's Deck Vault."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        raw_text = data.get("text", "").strip()
        urls = data.get("urls", [])

        if raw_text:
            # Split by newlines, commas, or semicolons
            extracted_urls = [u.strip() for u in re.split(r"[\r\n,;]+", raw_text) if u.strip().startswith("http")]
            urls.extend(extracted_urls)

        # Deduplicate URLs
        urls = list(dict.fromkeys(urls))
        if not urls:
            return jsonify({"error": "No valid deck URLs provided. Please paste one or more ManaBox or MTG deck links."}), 400

        imported = []
        failed = []

        import json
        for url in urls:
            try:
                parsed = DeckParser.parse(url, source_type="auto")
                enriched = _enrich_and_compute_deck_metadata(parsed)
                stats = enriched.get("stats", {})
                cmdr_name = ", ".join(enriched.get("commander", [])) or "Unknown Commander"
                color_id_str = ",".join(stats.get("color_identity", []))

                is_pauper_flag = bool(enriched.get("is_pauper") or enriched.get("deck_format") == "pauper_commander")
                format_flag = "pauper_commander" if is_pauper_flag else (enriched.get("deck_format") or "commander")

                entry = DeckAnalysis(
                    user_id=user.id if user else None,
                    deck_name=enriched.get("deck_name", "Commander Deck"),
                    commander_name=cmdr_name,
                    commander_art=enriched.get("commander_art"),
                    source_url=url,
                    source_type=enriched.get("source_type", "manabox_url"),
                    raw_decklist=enriched.get("raw_text", ""),
                    cards_data=json.dumps(enriched.get("cards", [])),
                    stats_json=json.dumps(stats),
                    total_cards=enriched.get("total_cards", 100),
                    total_value=stats.get("total_value"),
                    avg_cmc=stats.get("avg_cmc"),
                    color_identity=color_id_str,
                    is_pauper=is_pauper_flag,
                    deck_format=format_flag,
                )
                db.session.add(entry)
                imported.append(entry)
            except Exception as e:
                logger.warning(f"Failed to import deck URL {url}: {e}")
                failed.append({"url": url, "error": str(e)})

        if imported:
            db.session.commit()
            log_activity("DECK_BULK_IMPORT", details=f"Bulk imported {len(imported)} Commander decks into Vault", user=user)

        return jsonify({
            "success": True,
            "imported_count": len(imported),
            "failed_count": len(failed),
            "imported": [d.to_dict(include_full=False) for d in imported],
            "failed": failed,
        })

    @app.route("/api/deck/<int:deck_id>/sync", methods=["POST"])
    @login_required
    def api_deck_sync(deck_id):
        """Re-fetches and updates a saved deck from its source ManaBox / web URL or refreshes Scryfall pricing and stats."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        try:
            import json
            if entry.source_url:
                parsed = DeckParser.parse(entry.source_url, source_type=entry.source_type or "auto", is_pauper=entry.is_pauper_commander)
            elif entry.raw_decklist:
                parsed = DeckParser.parse(entry.raw_decklist, source_type=entry.source_type or "text", is_pauper=entry.is_pauper_commander)
            elif entry.cards_data:
                cards = entry.get_parsed_cards()
                parsed = {
                    "deck_name": entry.deck_name,
                    "commander": [c.strip() for c in entry.commander_name.split(",") if c.strip()] if entry.commander_name else [],
                    "commander_art": entry.commander_art,
                    "cards": cards,
                    "source_type": entry.source_type or "text",
                    "raw_text": entry.raw_decklist or "",
                    "is_pauper": entry.is_pauper_commander,
                    "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
                }
            else:
                return jsonify({"error": "No decklist or source link available to refresh."}), 400

            enriched = _enrich_and_compute_deck_metadata(parsed)
            stats = enriched.get("stats", {})

            entry.deck_name = enriched.get("deck_name") or entry.deck_name
            entry.commander_name = ", ".join(enriched.get("commander", [])) or entry.commander_name
            if enriched.get("commander_art"):
                entry.commander_art = enriched.get("commander_art")
            entry.cards_data = json.dumps(enriched.get("cards", []))
            entry.stats_json = json.dumps(stats)
            entry.total_cards = enriched.get("total_cards", 100)
            entry.total_value = stats.get("total_value")
            entry.avg_cmc = stats.get("avg_cmc")
            entry.color_identity = ",".join(stats.get("color_identity", []))
            if enriched.get("is_pauper") is not None:
                entry.is_pauper = enriched["is_pauper"]
                entry.deck_format = enriched.get("deck_format", "pauper_commander" if entry.is_pauper else "commander")
            entry.updated_at = utc_now()

            db.session.commit()
            source_desc = entry.source_url if entry.source_url else "decklist"
            log_activity("DECK_SYNC", details=f"Synced deck '{entry.deck_name}' from {source_desc}", user=user)

            return jsonify({
                "success": True,
                "message": f"Successfully refreshed '{entry.deck_name}' with the latest card and pricing data.",
                "deck": entry.to_dict(include_full=True),
            })
        except Exception as e:
            logger.error(f"Error syncing deck {deck_id}: {e}", exc_info=True)
            return jsonify({"error": f"Failed to sync deck: {str(e)}"}), 500

    @app.route("/api/deck/<int:deck_id>/format", methods=["POST"])
    @login_required
    def api_deck_set_format(deck_id: int):
        """Sets or toggles deck format ('commander' vs 'pauper_commander' / is_pauper) and re-evaluates rules."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        data = request.get_json(silent=True) or {}
        deck_format = data.get("deck_format")
        is_pauper = data.get("is_pauper")

        if is_pauper is None and deck_format:
            is_pauper = (deck_format == "pauper_commander")
        elif is_pauper is not None:
            is_pauper = bool(is_pauper)
            deck_format = "pauper_commander" if is_pauper else "commander"
        else:
            is_pauper = not entry.is_pauper_commander
            deck_format = "pauper_commander" if is_pauper else "commander"

        entry.is_pauper = is_pauper
        entry.deck_format = deck_format

        cards = entry.get_parsed_cards()
        cmdrs = [c.strip() for c in entry.commander_name.split(",") if c.strip()] if entry.commander_name else []
        analyzed_telemetry = deck_analyzer.analyze({
            "deck_name": entry.deck_name,
            "commander": cmdrs,
            "cards": cards,
            "is_pauper": is_pauper,
            "deck_format": deck_format,
        })
        import json
        entry.cards_data = json.dumps(cards)
        entry.stats_json = json.dumps(analyzed_telemetry.get("stats", {}))
        entry.updated_at = utc_now()
        db.session.commit()

        log_activity("DECK_FORMAT_CHANGE", details=f"Changed deck '{entry.deck_name}' format to {deck_format}", user=user)

        return jsonify({
            "success": True,
            "is_pauper": entry.is_pauper_commander,
            "deck_format": entry.deck_format,
            "rule_evaluation": analyzed_telemetry.get("rule_evaluation", {}),
            "deck": entry.to_dict(include_full=True),
        })

    @app.route("/api/deck/<int:deck_id>/analyze", methods=["POST"])
    @login_required
    def api_deck_analyze_saved(deck_id):
        """Runs Gemini AI analysis on an existing saved deck and saves results in place."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        data = request.get_json(silent=True) or {}
        default_model = SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        model = data.get("model") or default_model
        user_api_key = data.get("api_key", "").strip()
        custom_instructions = data.get("custom_instructions", "").strip()

        effective_key = user_api_key or SystemSetting.get_val("gemini_api_key") or app.config.get("GEMINI_API_KEY")
        if not effective_key:
            return jsonify({
                "error": "Gemini API key is required. Please set GEMINI_API_KEY or configure your key in the settings modal."
            }), 400

        cards = entry.get_parsed_cards()
        if not cards:
            return jsonify({"error": "Saved deck contains no card entries."}), 400

        try:
            import json
            card_names = [c["name"] for c in cards]
            scryfall_map, _ = scryfall_provider.get_cards_collection(card_names)

            cmdrs = [c.strip() for c in entry.commander_name.split(",") if c.strip()] if entry.commander_name else []
            analyzed_telemetry = deck_analyzer.analyze({
                "deck_name": entry.deck_name,
                "commander": cmdrs,
                "cards": cards,
                "is_pauper": entry.is_pauper_commander,
                "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
            })
            stats = analyzed_telemetry.get("stats", {})

            deck_payload = {
                "deck_name": entry.deck_name,
                "commander": cmdrs,
                "cards": cards,
                "total_cards": entry.total_cards,
                "raw_text": entry.raw_decklist or "",
                "stats": stats,
                "is_pauper": entry.is_pauper_commander,
                "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
            }

            analyzer = GeminiAnalyzer(api_key=effective_key, model=model)
            analysis_result = analyzer.analyze_deck(
                deck_data=deck_payload,
                scryfall_metadata=scryfall_map,
                custom_instructions=custom_instructions,
            )

            # Enrich ratings and upgrades with Scryfall images & prices
            if "card_ratings" in analysis_result and isinstance(analysis_result["card_ratings"], list):
                for item in analysis_result["card_ratings"]:
                    c_name = item.get("card_name", "")
                    meta = scryfall_map.get(c_name.lower(), {})
                    item["image_uri"] = meta.get("image_uri") or meta.get("small_image_uri")
                    item["small_image_uri"] = meta.get("small_image_uri")
                    item["mana_cost"] = meta.get("mana_cost", "")
                    item["type_line"] = meta.get("type_line", "")
                    item["cmc"] = meta.get("cmc", 0)
                    item["price_usd"] = meta.get("prices", {}).get("usd")
                    item["tcgplayer_url"] = meta.get("tcgplayer_url")

            if "upgrades" in analysis_result and isinstance(analysis_result["upgrades"], list):
                upgrade_names = [u.get("card_in", "") for u in analysis_result["upgrades"] if u.get("card_in")]
                upgrade_names += [u.get("card_out", "") for u in analysis_result["upgrades"] if u.get("card_out")]
                extra_meta, _ = scryfall_provider.get_cards_collection(upgrade_names)

                for u in analysis_result["upgrades"]:
                    card_in = u.get("card_in", "")
                    card_out = u.get("card_out", "")
                    in_meta = extra_meta.get(card_in.lower()) or scryfall_map.get(card_in.lower(), {})
                    out_meta = extra_meta.get(card_out.lower()) or scryfall_map.get(card_out.lower(), {})

                    u["card_in_image"] = in_meta.get("image_uri") or in_meta.get("small_image_uri")
                    u["card_in_price"] = in_meta.get("prices", {}).get("usd")
                    u["card_in_mana"] = in_meta.get("mana_cost", "")
                    u["card_in_type"] = in_meta.get("type_line", "")
                    u["card_in_tcg"] = in_meta.get("tcgplayer_url")

                    u["card_out_image"] = out_meta.get("image_uri") or out_meta.get("small_image_uri")
                    u["card_out_price"] = out_meta.get("prices", {}).get("usd")
                    u["card_out_mana"] = out_meta.get("mana_cost", "")

            # Update entry
            power_level = analysis_result.get("estimated_power_level")
            if power_level:
                try:
                    power_level = float(power_level)
                except Exception:
                    power_level = None

            actual_model = analysis_result.get("_model_used") or analyzer.model or model
            entry.stats_json = json.dumps(stats)
            entry.analysis_json = json.dumps(analysis_result)
            entry.model_used = actual_model
            entry.power_level = power_level
            entry.power_bracket = analysis_result.get("power_bracket")
            entry.archetype = analysis_result.get("archetype") or stats.get("archetype")
            entry.total_value = stats.get("total_value", entry.total_value)
            entry.avg_cmc = stats.get("avg_cmc", entry.avg_cmc)
            entry.upgrades_json = None  # Invalidate cached tactical upgrades so recommendations reflect new card ratings
            entry.updated_at = utc_now()
            db.session.commit()

            log_activity("DECK_ANALYSIS", details=f"Analyzed saved Commander deck '{entry.deck_name}' via {actual_model}", user=user)

            return jsonify({
                "success": True,
                "deck": entry.to_dict(include_full=True),
                "analysis": analysis_result,
            })
        except GeminiAnalysisError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error(f"Error in api_deck_analyze_saved: {e}", exc_info=True)
            return jsonify({"error": f"Analysis execution failed: {str(e)}"}), 500

    @app.route("/api/deck/analyze", methods=["POST"])
    @login_required
    def api_deck_analyze():
        """Runs Google Gemini analysis on a Commander deck source."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        source = data.get("source", "").strip()
        source_type = data.get("source_type", "auto").strip()
        default_model = SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        model = data.get("model") or default_model
        user_api_key = data.get("api_key", "").strip()
        custom_instructions = data.get("custom_instructions", "").strip()
        save_result = data.get("save", True)

        provided_deck = data.get("deck_data")

        # Resolve effective API key
        effective_key = user_api_key or SystemSetting.get_val("gemini_api_key") or app.config.get("GEMINI_API_KEY")
        if not effective_key:
            return jsonify({
                "error": "Gemini API key is required. Please set GEMINI_API_KEY in .env or configure your key in the settings modal."
            }), 400

        try:
            if provided_deck and "cards" in provided_deck:
                deck_data = provided_deck
            else:
                if not source:
                    return jsonify({"error": "No deck source provided for analysis."}), 400
                is_pauper_in = data.get("is_pauper")
                parsed = DeckParser.parse(source, source_type=source_type, is_pauper=is_pauper_in)
                deck_data = _enrich_and_compute_deck_metadata(parsed)

            is_pauper_flag = bool(
                deck_data.get("is_pauper")
                or data.get("is_pauper")
                or deck_data.get("deck_format") == "pauper_commander"
                or data.get("deck_format") == "pauper_commander"
            )
            format_flag = "pauper_commander" if is_pauper_flag else (deck_data.get("deck_format") or data.get("deck_format") or "commander")
            deck_data["is_pauper"] = is_pauper_flag
            deck_data["deck_format"] = format_flag

            scryfall_map = deck_data.get("scryfall_map")
            if not scryfall_map:
                card_names = [c["name"] for c in deck_data.get("cards", [])]
                scryfall_map, _ = scryfall_provider.get_cards_collection(card_names)

            analyzer = GeminiAnalyzer(api_key=effective_key, model=model)
            analysis_result = analyzer.analyze_deck(
                deck_data=deck_data,
                scryfall_metadata=scryfall_map,
                custom_instructions=custom_instructions,
            )

            # Enrich analysis card ratings and upgrades with Scryfall images & prices
            if "card_ratings" in analysis_result and isinstance(analysis_result["card_ratings"], list):
                for item in analysis_result["card_ratings"]:
                    c_name = item.get("card_name", "")
                    meta = scryfall_map.get(c_name.lower(), {})
                    item["image_uri"] = meta.get("image_uri") or meta.get("small_image_uri")
                    item["small_image_uri"] = meta.get("small_image_uri")
                    item["mana_cost"] = meta.get("mana_cost", "")
                    item["type_line"] = meta.get("type_line", "")
                    item["cmc"] = meta.get("cmc", 0)
                    item["price_usd"] = meta.get("prices", {}).get("usd")
                    item["tcgplayer_url"] = meta.get("tcgplayer_url")

            # Enrich upgrade recommendations with Scryfall info
            if "upgrades" in analysis_result and isinstance(analysis_result["upgrades"], list):
                upgrade_names = [u.get("card_in", "") for u in analysis_result["upgrades"] if u.get("card_in")]
                upgrade_names += [u.get("card_out", "") for u in analysis_result["upgrades"] if u.get("card_out")]
                extra_meta, _ = scryfall_provider.get_cards_collection(upgrade_names)

                for u in analysis_result["upgrades"]:
                    card_in = u.get("card_in", "")
                    card_out = u.get("card_out", "")
                    in_meta = extra_meta.get(card_in.lower()) or scryfall_map.get(card_in.lower(), {})
                    out_meta = extra_meta.get(card_out.lower()) or scryfall_map.get(card_out.lower(), {})

                    u["card_in_image"] = in_meta.get("image_uri") or in_meta.get("small_image_uri")
                    u["card_in_price"] = in_meta.get("prices", {}).get("usd")
                    u["card_in_mana"] = in_meta.get("mana_cost", "")
                    u["card_in_type"] = in_meta.get("type_line", "")
                    u["card_in_tcg"] = in_meta.get("tcgplayer_url")

                    u["card_out_image"] = out_meta.get("image_uri") or out_meta.get("small_image_uri")
                    u["card_out_price"] = out_meta.get("prices", {}).get("usd")
                    u["card_out_mana"] = out_meta.get("mana_cost", "")

            # Save to database if requested
            saved_id = None
            if save_result:
                import json
                power_level = analysis_result.get("estimated_power_level")
                if power_level:
                    try:
                        power_level = float(power_level)
                    except Exception:
                        power_level = None

                stats = deck_data.get("stats", {})
                cmdr_name = ", ".join(analysis_result.get("commander", [])) or (deck_data.get("commander", [""])[0])
                color_id_str = ",".join(stats.get("color_identity", []))

                actual_model = analysis_result.get("_model_used") or analyzer.model or model
                deck_entry = DeckAnalysis(
                    user_id=user.id if user else None,
                    deck_name=analysis_result.get("deck_name") or deck_data.get("deck_name", "Commander Deck"),
                    commander_name=cmdr_name,
                    commander_art=deck_data.get("commander_art"),
                    source_url=source if source.startswith("http") else None,
                    source_type=deck_data.get("source_type", "text"),
                    raw_decklist=deck_data.get("raw_text", ""),
                    cards_data=json.dumps(deck_data.get("cards", [])),
                    stats_json=json.dumps(stats),
                    analysis_json=json.dumps(analysis_result),
                    model_used=actual_model,
                    power_level=power_level,
                    power_bracket=analysis_result.get("power_bracket"),
                    archetype=analysis_result.get("archetype"),
                    total_cards=deck_data.get("total_cards", 100),
                    total_value=stats.get("total_value"),
                    avg_cmc=stats.get("avg_cmc"),
                    color_identity=color_id_str,
                    is_pauper=is_pauper_flag,
                    deck_format=format_flag,
                )
                db.session.add(deck_entry)
                db.session.commit()
                saved_id = deck_entry.id
                log_activity("DECK_ANALYSIS", details=f"Analyzed Commander deck '{deck_entry.deck_name}' via {actual_model}", user=user)

            saved_deck_dict = deck_data
            if save_result and deck_entry:
                try:
                    saved_deck_dict = deck_entry.to_dict(include_full=True)
                    _attach_ownership_and_allocations(saved_deck_dict, user.id if user else None)
                except Exception:
                    saved_deck_dict = deck_data
                    if saved_id:
                        saved_deck_dict["id"] = saved_id

            return jsonify({
                "success": True,
                "analysis_id": saved_id,
                "deck": saved_deck_dict,
                "analysis": analysis_result,
            })

        except GeminiAnalysisError as e:
            return jsonify({"error": str(e)}), 400
        except DeckParseError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error(f"Error in api_deck_analyze: {e}", exc_info=True)
            return jsonify({"error": f"Analysis execution failed: {str(e)}"}), 500

    @app.route("/api/deck/history", methods=["GET"])
    @login_required
    def api_deck_history():
        """Returns all saved decks with telemetry summary for the active user's Deck Vault."""
        user = get_current_user()
        if not user:
            return jsonify([])

        query = DeckAnalysis.query if user.is_admin else DeckAnalysis.query.filter(db.or_(DeckAnalysis.user_id == user.id, DeckAnalysis.user_id == None))
        entries = query.order_by(DeckAnalysis.created_at.desc()).limit(100).all()
        return jsonify([e.to_dict(include_full=False) for e in entries])

    @app.route("/api/deck/history/<int:analysis_id>", methods=["GET"])
    @login_required
    def api_deck_get_history(analysis_id):
        """Returns full saved deck details, cards, stats, and AI analysis by ID."""
        user = get_current_user()
        entry = DeckAnalysis.query.options(db.undefer_group("ai_blobs")).filter_by(id=analysis_id).first()
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        deck_dict = entry.to_dict(include_full=True)
        _attach_ownership_and_allocations(deck_dict, user.id if user else None)
        return jsonify(deck_dict)

    @app.route("/api/deck/history/<int:analysis_id>", methods=["DELETE", "POST"])
    @login_required
    def api_deck_delete_history(analysis_id):
        """Deletes a saved deck from the user's Deck Vault."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, analysis_id)
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        deck_title = entry.deck_name
        db.session.delete(entry)
        db.session.commit()
        log_activity("DECK_DELETE", details=f"Deleted saved deck '{deck_title}' from Vault", user=user)
        return jsonify({"message": f"Saved deck '{deck_title}' deleted successfully."})

    @app.route("/api/deck/gemini-key", methods=["POST"])
    @login_required
    def api_deck_gemini_key():
        """Tests and saves Gemini API Key into system settings."""
        data = request.get_json(silent=True) or {}
        api_key = str(data.get("api_key", "")).strip()
        default_model = SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        raw_model = str(data.get("model") or default_model).strip()
        model = raw_model if raw_model in GEMINI_ALLOWED_MODEL_IDS else GEMINI_DEFAULT_MODEL

        if not api_key:
            return jsonify({"error": "API key cannot be blank."}), 400

        is_valid, msg = GeminiAnalyzer.test_api_key(api_key, model=model)
        if not is_valid:
            return jsonify({"error": msg}), 400

        SystemSetting.set_val("gemini_api_key", api_key)
        SystemSetting.set_val("gemini_default_model", model)

        return jsonify({
            "success": True,
            "message": "Gemini API key successfully verified and stored in system settings.",
        })

    @app.route("/api/deck/gemini-status", methods=["GET"])
    @login_required
    def api_deck_gemini_status():
        """Returns current Gemini API key configuration status and supported models."""
        has_env = bool(app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip())
        db_key = SystemSetting.get_val("gemini_api_key")
        has_db = bool(db_key and db_key.strip())

        key_source = "env" if has_env else ("database" if has_db else "none")
        raw_default = SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        default_model = raw_default if raw_default in GEMINI_ALLOWED_MODEL_IDS else GEMINI_DEFAULT_MODEL
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        models = GeminiAnalyzer.get_available_models(effective_key) if (has_env or has_db) else GEMINI_SUPPORTED_MODELS

        return jsonify({
            "has_key": has_env or has_db,
            "key_source": key_source,
            "default_model": default_model,
            "supported_models": models,
        })

    @app.route("/api/deck/compare", methods=["POST"])
    @login_required
    def api_deck_compare():
        """Computes comprehensive side-by-side comparison data for 2 to 4 selected Commander decks or raw decklists."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        deck_ids = data.get("deck_ids")

        # Check if raw decklists or payload objects were supplied
        deck_a_raw = data.get("deck_a") or data.get("deck_a_text")
        deck_b_raw = data.get("deck_b") or data.get("deck_b_text")
        deck_a_id = data.get("deck_a_id")
        deck_b_id = data.get("deck_b_id")

        if not deck_ids and deck_a_id and deck_b_id:
            deck_ids = [deck_a_id, deck_b_id]

        comparison_decks = []
        deck_card_sets = []
        all_unique_cards = {}

        if deck_ids:
            if not isinstance(deck_ids, list) or len(deck_ids) < 2:
                return jsonify({"error": "Please select at least 2 decks to compare."}), 400
            if len(deck_ids) > 4:
                return jsonify({"error": "You can compare up to 4 decks simultaneously."}), 400

            # Fetch decks
            decks = []
            for did in deck_ids:
                try:
                    did_int = int(did)
                except (ValueError, TypeError):
                    continue
                entry = db.session.get(DeckAnalysis, did_int)
                if entry and (user.is_admin or not entry.user_id or entry.user_id == user.id):
                    decks.append(entry)

            if len(decks) < 2:
                return jsonify({"error": "Could not find at least 2 authorized decks to compare."}), 404

            for d in decks:
                cards = d.get_parsed_cards()
                stats = d.get_stats()
                analysis = d.get_analysis()

                card_names_set = set()
                cards_by_name = {}
                for c in cards:
                    cname = (c.get("name") or "").strip()
                    if cname:
                        cname_key = cname.lower()
                        card_names_set.add(cname_key)
                        cards_by_name[cname_key] = c
                        if cname_key not in all_unique_cards:
                            all_unique_cards[cname_key] = c

                deck_card_sets.append({
                    "id": d.id,
                    "name": d.deck_name,
                    "card_set": card_names_set,
                    "cards_by_name": cards_by_name,
                })

                # Top 5 most expensive cards
                priced_cards = []
                for c in cards:
                    p = c.get("price_usd")
                    if p is not None:
                        try:
                            p_val = float(p)
                            priced_cards.append({
                                "name": c.get("name"),
                                "price": p_val,
                                "type_line": c.get("type_line", ""),
                                "cmc": c.get("cmc", 0),
                                "image_uri": c.get("image_uri") or c.get("small_image_uri"),
                                "tcgplayer_url": c.get("tcgplayer_url"),
                            })
                        except (ValueError, TypeError):
                            pass
                priced_cards.sort(key=lambda x: x["price"], reverse=True)
                top_cards = priced_cards[:5]

                total_cards_count = d.total_cards or sum(c.get("quantity", 1) for c in cards) or 100
                type_counts = stats.get("type_counts", {})
                land_count = type_counts.get("Lands", stats.get("land_count", 0))
                nonland_count = total_cards_count - land_count

                # Heuristic archetype
                archetype = stats.get("archetype") or deck_comparator.determine_archetype(stats)

                deck_item = {
                    "id": d.id,
                    "deck_name": d.deck_name,
                    "commander_name": d.commander_name or "Commander",
                    "commander_art": d.commander_art or (cards[0].get("image_uri") if cards else None),
                    "power_level": d.power_level or (analysis.get("estimated_power_level") if analysis else None),
                    "power_bracket": d.power_bracket or (analysis.get("power_bracket") if analysis else "Pre-AI Ready"),
                    "archetype": archetype,
                    "total_cards": total_cards_count,
                    "land_count": land_count,
                    "nonland_count": nonland_count,
                    "total_value": d.total_value if d.total_value is not None else stats.get("total_value", 0.0),
                    "avg_cmc": d.avg_cmc if d.avg_cmc is not None else stats.get("avg_cmc", 0.0),
                    "color_identity": d.get_color_identity_list(),
                    "cmc_curve": stats.get("cmc_curve", {}),
                    "type_counts": type_counts,
                    "stats": stats,
                    "top_cards": top_cards,
                    "cards": cards,
                    "has_ai_analysis": d.has_ai_analysis,
                    "summary": analysis.get("overall_summary") if analysis else None,
                    "win_conditions": analysis.get("win_conditions") if analysis else [],
                }
                comparison_decks.append(deck_item)

        elif deck_a_raw and deck_b_raw:
            # Parse raw decklists
            def parse_raw_or_payload(raw):
                if isinstance(raw, dict) and "cards" in raw:
                    return _enrich_and_compute_deck_metadata(raw)
                parsed = DeckParser.parse(str(raw), source_type="auto")
                return _enrich_and_compute_deck_metadata(parsed)

            deck_a_meta = parse_raw_or_payload(deck_a_raw)
            deck_b_meta = parse_raw_or_payload(deck_b_raw)

            for idx, d_meta in enumerate([deck_a_meta, deck_b_meta], start=1):
                cards = d_meta.get("cards", [])
                stats = d_meta.get("stats", {})
                card_names_set = set()
                cards_by_name = {}
                for c in cards:
                    cname = (c.get("name") or "").strip()
                    if cname:
                        cname_key = cname.lower()
                        card_names_set.add(cname_key)
                        cards_by_name[cname_key] = c
                        if cname_key not in all_unique_cards:
                            all_unique_cards[cname_key] = c

                deck_card_sets.append({
                    "id": idx,
                    "name": d_meta.get("deck_name", f"Deck {idx}"),
                    "card_set": card_names_set,
                    "cards_by_name": cards_by_name,
                })

                type_counts = stats.get("type_counts", {})
                total_cards_count = d_meta.get("total_cards", len(cards))
                land_count = type_counts.get("Lands", stats.get("land_count", 0))
                nonland_count = total_cards_count - land_count
                archetype = stats.get("archetype") or deck_comparator.determine_archetype(stats)

                deck_item = {
                    "id": idx,
                    "deck_name": d_meta.get("deck_name", f"Deck {idx}"),
                    "commander_name": ", ".join(d_meta.get("commander", [])) or "Commander",
                    "commander_art": d_meta.get("commander_art"),
                    "power_level": None,
                    "power_bracket": "Pre-AI Ready",
                    "archetype": archetype,
                    "total_cards": total_cards_count,
                    "land_count": land_count,
                    "nonland_count": nonland_count,
                    "total_value": stats.get("total_value", 0.0),
                    "avg_cmc": stats.get("avg_cmc", 0.0),
                    "color_identity": stats.get("color_identity", []),
                    "cmc_curve": stats.get("cmc_curve", {}),
                    "type_counts": type_counts,
                    "stats": stats,
                    "top_cards": [],
                    "cards": cards,
                    "has_ai_analysis": False,
                    "summary": None,
                    "win_conditions": [],
                }
                comparison_decks.append(deck_item)
        else:
            return jsonify({"error": "Please provide either deck_ids or two decklists to compare."}), 400

        # Compute Shared Cards Analysis
        shared_in_all = set.intersection(*[ds["card_set"] for ds in deck_card_sets]) if deck_card_sets else set()
        all_deck_sets = [ds["card_set"] for ds in deck_card_sets]
        shared_in_multiple = set()
        for i in range(len(all_deck_sets)):
            for j in range(i + 1, len(all_deck_sets)):
                shared_in_multiple.update(all_deck_sets[i].intersection(all_deck_sets[j]))

        def format_card_list(names_set):
            res = []
            for n in sorted(list(names_set)):
                card_obj = all_unique_cards.get(n, {})
                price_val = None
                if card_obj.get("price_usd") is not None:
                    try:
                        price_val = float(card_obj.get("price_usd"))
                    except (ValueError, TypeError):
                        pass
                res.append({
                    "name": card_obj.get("name", n.title()),
                    "type_line": card_obj.get("type_line", ""),
                    "cmc": card_obj.get("cmc", 0),
                    "mana_cost": card_obj.get("mana_cost", ""),
                    "price_usd": price_val,
                    "image_uri": card_obj.get("image_uri") or card_obj.get("small_image_uri"),
                })
            return res

        shared_all_list = format_card_list(shared_in_all)
        shared_multiple_list = format_card_list(shared_in_multiple - shared_in_all)

        unique_per_deck = {}
        for ds in deck_card_sets:
            other_sets = [other["card_set"] for other in deck_card_sets if other["id"] != ds["id"]]
            other_union = set.union(*other_sets) if other_sets else set()
            unique_names = ds["card_set"] - other_union
            unique_per_deck[str(ds["id"])] = {
                "count": len(unique_names),
                "sample": format_card_list(unique_names)[:12],
            }

        resp_payload = {
            "success": True,
            "deck_count": len(comparison_decks),
            "decks": comparison_decks,
            "shared_all": shared_all_list,
            "shared_multiple": shared_multiple_list,
            "unique_per_deck": unique_per_deck,
        }

        # If comparing exactly 2 decks, compute complete comparator delta matrix and profiles
        if len(comparison_decks) == 2:
            comp_diff = deck_comparator.compare(
                {"cards": comparison_decks[0].get("cards", []), "stats": comparison_decks[0].get("stats", {})},
                {"cards": comparison_decks[1].get("cards", []), "stats": comparison_decks[1].get("stats", {})},
            )
            resp_payload["delta_matrix"] = comp_diff.get("delta_matrix")
            resp_payload["interaction_profile"] = comp_diff.get("interaction_profile")
            resp_payload["card_advantage_profile"] = comp_diff.get("card_advantage_profile")
            resp_payload["velocity_profile"] = comp_diff.get("velocity_profile")
            resp_payload["archetype_a"] = comp_diff.get("archetype_a")
            resp_payload["archetype_b"] = comp_diff.get("archetype_b")

        return jsonify(resp_payload)

    # ----------------------------------------------------------------------
    # Secret Lair Commander Fleet Intelligence & Drop Advisor Endpoints
    # ----------------------------------------------------------------------

    @app.route("/add-evaluator")
    @app.route("/secret-lair")
    @login_required
    def add_evaluator_page():
        """Card Add Evaluator & Secret Lair Add Analysis Suite Hub."""
        user = get_current_user()
        has_env_key = bool(app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip())
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        has_gemini_key = bool(effective_key)

        available_models = _get_cached_gemini_models(effective_key) if has_gemini_key else GEMINI_SUPPORTED_MODELS
        default_model = SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)

        recent_decks = _query_user_recent_decks(user)
        deck_dicts, fleet_stats = _compute_fleet_stats(recent_decks)

        card_history = []
        sl_history = []
        if user:
            c_query = CardAddAnalysis.query if user.is_admin else CardAddAnalysis.query.filter(db.or_(CardAddAnalysis.user_id == user.id, CardAddAnalysis.user_id == None))
            card_history = [
                r.to_dict(include_details=False)
                for r in c_query.options(db.defer(CardAddAnalysis.analysis_json), db.defer(CardAddAnalysis.input_text)).order_by(CardAddAnalysis.created_at.desc()).limit(20).all()
            ]

            sl_query = SecretLairAnalysis.query if user.is_admin else SecretLairAnalysis.query.filter(db.or_(SecretLairAnalysis.user_id == user.id, SecretLairAnalysis.user_id == None))
            sl_history = [
                r.to_dict(include_details=False)
                for r in sl_query.options(db.defer(SecretLairAnalysis.analysis_json)).order_by(SecretLairAnalysis.created_at.desc()).limit(20).all()
            ]

        requested_mode = request.args.get("mode")
        if not requested_mode:
            requested_mode = "secret_lair" if request.path == "/secret-lair" else "cards"

        log_activity("PAGE_VIEW", details=f"Accessed Add Analysis Suite (mode: {requested_mode})", user=user)

        return render_template(
            "add_evaluator.html",
            has_gemini_key=has_gemini_key,
            supported_models=available_models,
            default_model=default_model,
            decks=deck_dicts,
            card_history=card_history,
            sl_history=sl_history,
            history=sl_history,
            initial_mode=requested_mode,
            active_tab="add_evaluator" if requested_mode != "secret_lair" else "secret_lair",
        )

    @app.route("/api/add-evaluator/evaluate", methods=["POST"])
    @login_required
    def api_add_evaluator_evaluate():
        """Evaluates candidate cards or Secret Lair drops against user's Commander fleet."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        mode = (data.get("mode") or "cards").lower().strip()
        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = (data.get("api_key") or "").strip() or app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        selected_deck_ids = data.get("deck_ids")
        model = data.get("model") or SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        custom_instructions = data.get("custom_instructions", "").strip()
        save_to_history = data.get("save_to_history", True)
        use_gemini = data.get("use_gemini", True) and bool(effective_key)

        # Resolve target Commander decks
        query = DeckAnalysis.query if user.is_admin else DeckAnalysis.query.filter(db.or_(DeckAnalysis.user_id == user.id, DeckAnalysis.user_id == None))
        all_user_decks = query.order_by(DeckAnalysis.created_at.desc()).all()

        target_decks = []
        if selected_deck_ids and isinstance(selected_deck_ids, list):
            target_ids_set = {int(did) for did in selected_deck_ids if str(did).isdigit()}
            target_decks = [d for d in all_user_decks if d.id in target_ids_set]
        if not target_decks:
            target_decks = all_user_decks

        if not target_decks:
            return jsonify({"error": "No Commander decks found in your vault to evaluate against. Please import a deck first."}), 400

        deck_payloads = []
        for d in target_decks:
            deck_payloads.append({
                "id": d.id,
                "deck_name": d.deck_name,
                "commander_name": d.commander_name,
                "commander_art": d.commander_art,
                "color_identity": d.color_identity,
                "archetype": d.archetype or "Commander Synergy",
                "cards": d.get_parsed_cards(),
                "stats": d.get_stats(),
                "analysis": d.get_analysis(),
                "is_pauper": d.is_pauper_commander,
                "deck_format": d.deck_format,
            })

        offline = bool(data.get("offline", False))

        # Build user collection index for binder matching
        user_inventory_index = _build_user_inventory_match_index(user.id if user else 0)

        if mode == "secret_lair":
            url_or_text = (data.get("url") or data.get("raw_text") or "").strip()
            if not url_or_text:
                return jsonify({"error": "Please provide a Secret Lair preview URL or announcement text."}), 400
            try:
                suite_result = card_add_evaluator.evaluate_secret_lair_suite(
                    url_or_text=url_or_text,
                    decks=deck_payloads,
                    use_gemini=use_gemini,
                    custom_instructions=custom_instructions,
                    model=model,
                    api_key=effective_key,
                    offline=offline,
                    user_inventory_index=user_inventory_index,
                )
            except Exception as e:
                logger.error(f"Secret Lair evaluation failed: {e}", exc_info=True)
                return jsonify({"error": f"Secret Lair evaluation failed: {str(e)}"}), 400

            saved_id = None
            if save_to_history:
                try:
                    target_ids_str = ",".join(str(d["id"]) for d in deck_payloads)
                    rec = SecretLairAnalysis(
                        user_id=user.id,
                        title=suite_result.get("title") or "Secret Lair Superdrop",
                        source_url=suite_result.get("source_url"),
                        banner_image=suite_result.get("banner_image"),
                        drops_data=json.dumps(suite_result.get("drops", [])),
                        analysis_json=json.dumps(suite_result.get("fleet_analysis", {})),
                        model_used=suite_result.get("_model_used", model),
                        target_deck_ids=target_ids_str,
                    )
                    db.session.add(rec)
                    db.session.commit()
                    saved_id = rec.id
                except Exception as db_err:
                    logger.error(f"Failed to persist SecretLairAnalysis: {db_err}")
                    db.session.rollback()

            log_activity("ANALYSIS", details=f"Evaluated Secret Lair: {suite_result.get('title')}", user=user)
            suite_result["success"] = True
            suite_result["id"] = saved_id
            return jsonify(suite_result)

        else:
            # Mode == 'cards' (single or list)
            raw_cards = data.get("cards") or data.get("raw_text") or ""
            parsed_cards = card_add_evaluator.parse_card_input(raw_cards)
            if not parsed_cards:
                return jsonify({"error": "Please enter at least one valid Magic: The Gathering card name."}), 400

            enriched_cards = card_add_evaluator.enrich_cards(parsed_cards)
            suite_result = card_add_evaluator.evaluate_cards_suite(
                cards=enriched_cards,
                decks=deck_payloads,
                use_gemini=use_gemini,
                custom_instructions=custom_instructions,
                model=model,
                api_key=effective_key,
                offline=offline,
                user_inventory_index=user_inventory_index,
            )

            if "error" in suite_result:
                return jsonify(suite_result), 400

            if len(enriched_cards) == 1:
                title_text = f"Card Evaluation: {enriched_cards[0].get('canonical_name', 'Card')}"
                source_type = "single_card"
            else:
                title_text = f"Batch Add Analysis: {len(enriched_cards)} Cards ({enriched_cards[0].get('canonical_name')}, ...)"
                source_type = "card_list"

            saved_id = None
            if save_to_history:
                try:
                    target_ids_str = ",".join(str(d["id"]) for d in deck_payloads)
                    rec = CardAddAnalysis(
                        user_id=user.id,
                        title=title_text,
                        source_type=source_type,
                        input_text=str(raw_cards)[:2000],
                        cards_data=json.dumps(enriched_cards),
                        analysis_json=json.dumps(suite_result),
                        model_used=suite_result.get("_model_used", model),
                        target_deck_ids=target_ids_str,
                    )
                    db.session.add(rec)
                    db.session.commit()
                    saved_id = rec.id
                except Exception as db_err:
                    logger.error(f"Failed to persist CardAddAnalysis: {db_err}")
                    db.session.rollback()

            log_activity("ANALYSIS", details=f"Evaluated {len(enriched_cards)} card adds against {len(deck_payloads)} decks", user=user)

            suite_result["success"] = True
            suite_result["id"] = saved_id
            suite_result["title"] = title_text
            suite_result["cards"] = enriched_cards
            return jsonify(suite_result)

    @app.route("/api/add-evaluator/history", methods=["GET"])
    @login_required
    def api_add_evaluator_history():
        """Returns history of card add analyses."""
        user = get_current_user()
        query = CardAddAnalysis.query if user.is_admin else CardAddAnalysis.query.filter(db.or_(CardAddAnalysis.user_id == user.id, CardAddAnalysis.user_id == None))
        records = query.order_by(CardAddAnalysis.created_at.desc()).limit(30).all()
        return jsonify([r.to_dict() for r in records])

    @app.route("/api/add-evaluator/history/<int:analysis_id>", methods=["GET", "DELETE"])
    @login_required
    def api_add_evaluator_history_item(analysis_id: int):
        """Retrieves or deletes a single saved CardAddAnalysis record."""
        user = get_current_user()
        entry = db.session.get(CardAddAnalysis, analysis_id)
        if not entry:
            return jsonify({"error": "Saved analysis not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        if request.method == "DELETE":
            try:
                db.session.delete(entry)
                db.session.commit()
                return jsonify({"success": True, "message": "Analysis deleted."})
            except Exception as e:
                db.session.rollback()
                return jsonify({"error": str(e)}), 500

        return jsonify(entry.to_dict())

    # ----------------------------------------------------------------------
    # Timewalked Commander Bracket & "Feels Like" Deck Analyzer Endpoints
    # ----------------------------------------------------------------------

    def _extract_vault_deck_for_timewalked(entry: DeckAnalysis) -> tuple[str, list[str], dict[str, int], list[dict[str, Any]]]:
        """Extracts (deck_name, commanders, mainboard_counts, pre_resolved_cards) from a DeckAnalysis record."""
        d_name = entry.deck_name or "Commander Deck"
        cmdrs = [c.strip() for c in (entry.commander_name or "").split(",") if c.strip()]
        cmdrs_lower = {c.lower() for c in cmdrs}
        parsed_cards = entry.get_parsed_cards() or []
        mainboard: dict[str, int] = {}

        if parsed_cards:
            for c in parsed_cards:
                c_name = (c.get("name") or "").strip()
                if not c_name:
                    continue
                sec = (c.get("section") or "mainboard").lower()
                if sec in ("sideboard", "maybeboard", "considering"):
                    continue
                qty = max(1, int(c.get("quantity", 1) or 1))
                if sec == "commander" or c_name.lower() in cmdrs_lower:
                    if c_name not in cmdrs and c_name.lower() not in cmdrs_lower:
                        cmdrs.append(c_name)
                        cmdrs_lower.add(c_name.lower())
                else:
                    mainboard[c_name] = mainboard.get(c_name, 0) + qty
        elif entry.raw_decklist:
            parsed_cmdrs, mainboard = parse_timewalked_decklist(entry.raw_decklist)
            if not cmdrs and parsed_cmdrs:
                cmdrs = parsed_cmdrs

        return d_name, cmdrs, mainboard, parsed_cards

    def _resolve_timewalked_deck_input(data: dict[str, Any], user: User, offline: bool = False):
        """Resolves deck input from various modes into (deck_name, commanders, mainboard, pre_resolved_cards, edhrec_profile, deck_id)."""
        mode = (data.get("mode") or "text_or_url").lower().strip()
        deck_name = (data.get("deck_name") or "").strip()
        commanders: list[str] = []
        mainboard: dict[str, int] = {}
        pre_resolved_cards: list[dict[str, Any]] = []
        edhrec_profile: dict[str, Any] | None = None
        deck_id_val: int | None = None

        if mode == "vault_deck":
            deck_id = data.get("deck_id") or data.get("source")
            if not deck_id or not str(deck_id).isdigit():
                raise ValueError("Valid deck_id is required for vault_deck mode.")
            entry = db.session.get(DeckAnalysis, int(deck_id))
            if not entry:
                raise LookupError("Saved Commander deck not found.")
            if not user.is_admin and entry.user_id and entry.user_id != user.id:
                raise PermissionError("Access denied.")
            v_name, commanders, mainboard, pre_resolved_cards = _extract_vault_deck_for_timewalked(entry)
            if not deck_name:
                deck_name = v_name
            deck_id_val = entry.id

        elif mode == "edhrec_commander":
            cmdr_query = (data.get("commander_name") or data.get("source") or "").strip()
            if not cmdr_query:
                raise ValueError("Please provide a Commander name to profile on EDHREC.")
            try:
                edhrec_client = TimewalkedEdhrecClient(TimewalkedHttpJsonClient(offline=offline))
                edhrec_profile = edhrec_client.get_commander_profile(cmdr_query)
                commanders = [edhrec_profile["commander"]]
                mainboard = edhrec_profile["average_deck_mainboard"]
                if not deck_name:
                    deck_name = f"EDHREC Average Deck: {edhrec_profile['commander']}"
            except Exception as edh_err:
                logger.warning(f"EDHREC profile lookup failed for '{cmdr_query}': {edh_err}")
                raise ValueError(f"Could not fetch EDHREC average deck for '{cmdr_query}'. Verify spelling ({edh_err}).")

        else:
            # mode == "text_or_url"
            source = (data.get("source") or data.get("raw_text") or "").strip()
            if not source:
                raise ValueError("Please paste a Commander decklist or deck URL to analyze.")

            is_archidekt = "archidekt.com" in source.lower() or source.isdigit()
            is_url = source.lower().startswith("http://") or source.lower().startswith("https://")

            if is_archidekt and not offline:
                try:
                    arch = TimewalkedArchidektClient(TimewalkedHttpJsonClient(offline=offline))
                    fetched_name, commanders, mainboard = arch.fetch_deck(source)
                    if not deck_name:
                        deck_name = fetched_name
                except Exception:
                    parsed = DeckParser.parse(source)
                    if not deck_name:
                        deck_name = parsed.get("deck_name") or "Imported Commander Deck"
                    commanders = parsed.get("commander") or []
                    for c in parsed.get("cards", []):
                        if c.get("section") == "commander":
                            if c["name"] not in commanders:
                                commanders.append(c["name"])
                        elif c.get("section", "mainboard") == "mainboard":
                            mainboard[c["name"]] = mainboard.get(c["name"], 0) + int(c.get("quantity", 1) or 1)
            elif is_url:
                parsed = DeckParser.parse(source)
                if not deck_name:
                    deck_name = parsed.get("deck_name") or "Imported Commander Deck"
                commanders = parsed.get("commander") or []
                for c in parsed.get("cards", []):
                    if c.get("section") == "commander":
                        if c["name"] not in commanders:
                            commanders.append(c["name"])
                    elif c.get("section", "mainboard") == "mainboard":
                        mainboard[c["name"]] = mainboard.get(c["name"], 0) + int(c.get("quantity", 1) or 1)
            else:
                commanders, mainboard = parse_timewalked_decklist(source)
                if not deck_name:
                    deck_name = "Custom Commander Deck"

        # Apply explicit commander override if supplied by user
        cmdr_override = data.get("commanders") or data.get("commander")
        if cmdr_override:
            if isinstance(cmdr_override, str):
                override_list = [c.strip() for c in re.split(r"[,;\n]+", cmdr_override) if c.strip()]
            elif isinstance(cmdr_override, list):
                override_list = [str(c).strip() for c in cmdr_override if c and str(c).strip()]
            else:
                override_list = []
            if override_list:
                commanders = override_list
                cmdr_low = {c.lower() for c in commanders}
                mainboard = {k: v for k, v in mainboard.items() if k.lower() not in cmdr_low}

        if not mainboard and not commanders:
            raise ValueError("No valid Magic: The Gathering cards were found in the input.")

        if not deck_name:
            deck_name = f"{' // '.join(commanders)} Commander" if commanders else "Untitled Commander Deck"

        return deck_name, commanders, mainboard, pre_resolved_cards, edhrec_profile, deck_id_val

    def _build_user_inventory_match_index(user_id: int) -> dict[str, dict[str, Any]]:
        """Builds an index of user collection cards for quick matching by all match keys."""
        owned_index: dict[str, dict[str, Any]] = {}
        if not user_id:
            return owned_index

        # Load lightweight columns: name, quantity, binder_name, price_usd
        inv_rows = db.session.query(
            UserInventoryCard.name,
            UserInventoryCard.quantity,
            UserInventoryCard.binder_name,
            UserInventoryCard.price_usd
        ).filter(UserInventoryCard.user_id == user_id).all()

        for c_name, c_qty, c_binder, c_price in inv_rows:
            qty = max(1, int(c_qty or 1))
            b_name = (c_binder or "").strip()
            # Generate clean keys matching Timewalked clean_card_key
            raw_key = re.sub(r"['’,\-\s]+", "", c_name.strip().lower())
            front_key = re.sub(r"['’,\-\s]+", "", c_name.split(" // ")[0].strip().lower()) if " // " in c_name else raw_key

            for k in {raw_key, front_key}:
                if k not in owned_index:
                    owned_index[k] = {
                        "name": c_name,
                        "qty": 0,
                        "binders": set(),
                        "price_usd": c_price,
                    }
                owned_index[k]["qty"] += qty
                if b_name:
                    owned_index[k]["binders"].add(b_name)

        return owned_index

    @app.route("/timewalked")
    @login_required
    def timewalked_page():
        """Timewalked Commander Bracket & 'Feels Like' Deck Analyzer Hub."""
        user = get_current_user()
        recent_decks = []
        if user:
            query = DeckAnalysis.query if user.is_admin else DeckAnalysis.query.filter(
                db.or_(DeckAnalysis.user_id == user.id, DeckAnalysis.user_id == None)
            )
            recent_decks = query.order_by(DeckAnalysis.created_at.desc()).all()

        deck_dicts, _ = _compute_fleet_stats(recent_decks)
        initial_deck_id = request.args.get("deck_id", type=int)

        log_activity("PAGE_VIEW", details="Accessed Timewalked Bracket Analyzer", user=user)

        return render_template(
            "timewalked.html",
            decks=deck_dicts,
            bracket_names=TIMEWALKED_BRACKET_NAMES,
            initial_deck_id=initial_deck_id,
            active_tab="timewalked",
        )

    @app.route("/api/timewalked/analyze", methods=["POST"])
    @login_required
    def api_timewalked_analyze():
        """Evaluates a Commander deck into 'On Paper' Bracket (1-5) and 'Feels Like' Score (1.0-5.0) with itemized receipts."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        mode = (data.get("mode") or "text_or_url").lower().strip()
        offline = bool(data.get("offline", False))
        excluded_raw = data.get("excluded_cards") or []
        excluded_cards = [str(c).strip() for c in excluded_raw if c and str(c).strip()]

        classifier = TimewalkedDeckClassifier(offline=offline)

        try:
            deck_name, commanders, mainboard, pre_resolved_cards, edhrec_profile, _ = _resolve_timewalked_deck_input(
                data=data, user=user, offline=offline
            )

            baseline_res = classifier.classify(
                commanders=commanders,
                mainboard=mainboard,
                deck_name=deck_name,
                pre_resolved_cards=pre_resolved_cards,
            )

            if excluded_cards:
                excl_lower = {c.lower() for c in excluded_cards}
                filtered_main = {k: v for k, v in mainboard.items() if k.lower() not in excl_lower}
                filtered_cmdrs = [c for c in commanders if c.lower() not in excl_lower] or commanders
                active_res = classifier.classify(
                    commanders=filtered_cmdrs,
                    mainboard=filtered_main,
                    deck_name=f"{deck_name} (What-If Tuned)",
                    pre_resolved_cards=pre_resolved_cards,
                )
                baseline_dict = baseline_res.to_dict()
            else:
                active_res = baseline_res
                baseline_dict = None

            ascii_report = format_timewalked_report(active_res)
            log_activity(
                "TIMEWALKED_ANALYZE",
                details=f"Timewalked analysis: {active_res.deck_name} (Paper B{active_res.on_paper_bracket} / Feels {active_res.feels_like_score})",
                user=user,
            )

            return jsonify({
                "success": True,
                "mode": mode,
                "result": active_res.to_dict(),
                "baseline": baseline_dict,
                "excluded_cards": excluded_cards,
                "ascii_report": ascii_report,
                "edhrec_profile": edhrec_profile,
            })
        except (ValueError, DeckParseError) as pe:
            return jsonify({"error": str(pe)}), 400
        except LookupError as le:
            return jsonify({"error": str(le)}), 404
        except PermissionError as pere:
            return jsonify({"error": str(pere)}), 403
        except Exception as e:
            logger.exception("Error in api_timewalked_analyze")
            return jsonify({"error": f"Failed to classify deck: {e}"}), 500

    @app.route("/api/timewalked/suggested-upgrades", methods=["POST"])
    @login_required
    def api_timewalked_suggested_upgrades():
        """Generates Timewalked-style suggested cards, cross-referencing user collection binder for free upgrades."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        offline = bool(data.get("offline", False))
        limit = max(1, min(100, int(data.get("limit") or 30)))
        dismissed_names = data.get("dismissed") or []

        try:
            deck_name, commanders, mainboard, pre_resolved_cards, edhrec_profile, deck_id_val = _resolve_timewalked_deck_input(
                data=data, user=user, offline=offline
            )

            # 1. Build owned collection index for this user
            owned_index = _build_user_inventory_match_index(user.id if user else 0)

            # 2. Get card allocations across user's other decks
            allocations = InventoryManager.get_user_card_allocations(
                user_id=user.id if user else 0,
                current_deck_id=deck_id_val,
            )

            # 3. Quick on-paper bracket + game changer check for bracket guardrails
            classifier = TimewalkedDeckClassifier(offline=offline)
            quick_res = classifier.classify(
                commanders=commanders,
                mainboard=mainboard,
                deck_name=deck_name,
                pre_resolved_cards=pre_resolved_cards,
            )

            # 4. EDHREC fetcher delegating to app's cached EDHREC provider
            def _fetch_edhrec(cmdr: str, partner: Optional[str] = None) -> Optional[dict[str, Any]]:
                if offline:
                    return None
                provider = getattr(app, "edhrec_provider", None) or edhrec_provider
                if not provider:
                    return None
                cmdr_slug = f"{cmdr} {partner}".strip() if partner else cmdr
                return provider.get_commander_data(cmdr_slug)

            # 5. Initialize Timewalked Suggested Upgrade Engine
            engine = TimewalkedSuggestedUpgradeEngine(
                edhrec_fetcher=_fetch_edhrec,
                scryfall=classifier.scryfall,
                spellbook=classifier.spellbook,
            )

            suggestions = engine.suggest(
                commanders=commanders,
                mainboard=mainboard,
                owned_index=owned_index,
                allocations=allocations,
                on_paper_bracket=quick_res.on_paper_bracket,
                game_changer_count=len(quick_res.game_changers),
                dismissed_names=dismissed_names,
                limit_per_tier=limit,
                pre_resolved_cards=pre_resolved_cards,
                almost_included_combos=getattr(quick_res, "almost_included_combos", None),
            )

            suggestions["deck_name"] = deck_name
            suggestions["deck_id"] = deck_id_val
            suggestions["on_paper_bracket"] = quick_res.on_paper_bracket
            suggestions["feels_like_score"] = quick_res.feels_like_score

            log_activity(
                "TIMEWALKED_UPGRADES",
                details=f"Generated Timewalked suggested upgrades for {deck_name}: {suggestions.get('free_count', 0)} Free / {suggestions.get('buy_count', 0)} Buy",
                user=user,
            )

            return jsonify({
                "success": True,
                "data": suggestions,
            })
        except (ValueError, DeckParseError) as pe:
            return jsonify({"error": str(pe)}), 400
        except LookupError as le:
            return jsonify({"error": str(le)}), 404
        except PermissionError as pere:
            return jsonify({"error": str(pere)}), 403
        except Exception as e:
            logger.exception("Error in api_timewalked_suggested_upgrades")
            return jsonify({"error": f"Failed to generate suggested upgrades: {e}"}), 500
            logger.exception("Error in api_timewalked_analyze")
            return jsonify({"error": f"Failed to classify deck: {e}"}), 500

    @app.route("/api/timewalked/fleet", methods=["POST"])
    @login_required
    def api_timewalked_fleet():
        """Scans the user's saved Commander decks and returns a Fleet Bracket & Feels-Like Matrix."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        offline = bool(data.get("offline", False))

        query = DeckAnalysis.query if user.is_admin else DeckAnalysis.query.filter(
            db.or_(DeckAnalysis.user_id == user.id, DeckAnalysis.user_id == None)
        )
        all_user_decks = query.order_by(DeckAnalysis.created_at.desc()).all()
        if not all_user_decks:
            return jsonify({"error": "No Commander decks found in your vault."}), 400

        classifier = TimewalkedDeckClassifier(offline=offline)
        fleet_results = []

        for entry in all_user_decks:
            try:
                d_name, cmdrs, mainboard, pre_cards = _extract_vault_deck_for_timewalked(entry)
                if not mainboard and not cmdrs:
                    continue
                res = classifier.classify(
                    commanders=cmdrs,
                    mainboard=mainboard,
                    deck_name=d_name,
                    pre_resolved_cards=pre_cards,
                )
                delta = round(res.feels_like_score - res.on_paper_bracket, 1)
                fleet_results.append({
                    "deck_id": entry.id,
                    "deck_name": entry.deck_name,
                    "commander_name": entry.commander_name or (" // ".join(cmdrs) if cmdrs else "Unspecified"),
                    "commander_art": entry.commander_art,
                    "color_identity": entry.get_color_identity_list(),
                    "total_cards": res.total_cards,
                    "avg_cmc_nonland": res.avg_cmc_nonland,
                    "on_paper_bracket": res.on_paper_bracket,
                    "on_paper_label": res.on_paper_label,
                    "feels_like_score": res.feels_like_score,
                    "delta": delta,
                    "estimated_win_turn": res.estimated_win_turn,
                    "game_changers_count": len(res.game_changers),
                    "game_changers": res.game_changers,
                    "combos_count": len(res.combos),
                    "summary_verdict": res.summary_verdict,
                })
            except Exception as e:
                logger.warning(f"Skipping deck {entry.id} in Timewalked fleet scan: {e}")

        fleet_results.sort(key=lambda x: (x["feels_like_score"], x["on_paper_bracket"]), reverse=True)

        log_activity(
            "TIMEWALKED_FLEET_SCAN",
            details=f"Scanned {len(fleet_results)} Commander decks in Timewalked Fleet Matrix",
            user=user,
        )

        return jsonify({
            "success": True,
            "total_scanned": len(fleet_results),
            "fleet": fleet_results,
        })

    @app.route("/api/secret-lair/analyze", methods=["POST"])
    @login_required
    def api_secret_lair_analyze():
        """Executes preview scraping, Scryfall market valuation, and Gemini fleet synergy analysis."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}

        url_or_text = (data.get("url") or data.get("raw_text") or "").strip()
        if not url_or_text:
            return jsonify({"error": "Please provide a Secret Lair preview URL or announcement text."}), 400

        db_key = SystemSetting.get_val("gemini_api_key")
        effective_key = (data.get("api_key") or "").strip() or app.config.get("GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY", "").strip() or (db_key.strip() if db_key else "")
        if not effective_key:
            return jsonify({"error": "Gemini API key is required. Configure your key in system settings."}), 400

        selected_deck_ids = data.get("deck_ids")
        model = data.get("model") or SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        custom_instructions = data.get("custom_instructions", "").strip()
        save_to_history = data.get("save_to_history", True)

        # 1. Fetch & Parse Announcement
        scraper = SecretLairScraper()
        try:
            announcement = scraper.fetch_announcement(url_or_text)
        except Exception as e:
            return jsonify({"error": f"Failed to fetch announcement: {str(e)}"}), 400

        drops, bundles = scraper.parse_drops(announcement["text"], api_key=effective_key, html=announcement.get("html"))
        if not drops:
            return jsonify({"error": "No Secret Lair drops or cards could be parsed from the provided content."}), 400

        # 2. Enrich with Scryfall Pricing and EV
        evaluator = SecretLairFinancialEvaluator(scryfall_provider)
        enriched_drops = evaluator.enrich_drops_with_scryfall(drops)

        # 3. Resolve Target Commander Decks
        query = DeckAnalysis.query if user.is_admin else DeckAnalysis.query.filter(db.or_(DeckAnalysis.user_id == user.id, DeckAnalysis.user_id == None))
        all_user_decks = query.order_by(DeckAnalysis.created_at.desc()).all()

        target_decks = []
        if selected_deck_ids and isinstance(selected_deck_ids, list):
            target_ids_set = {int(did) for did in selected_deck_ids if str(did).isdigit()}
            target_decks = [d for d in all_user_decks if d.id in target_ids_set]
        if not target_decks:
            target_decks = all_user_decks

        if not target_decks:
            return jsonify({"error": "No Commander decks found in your vault to analyze against. Please import a deck first."}), 400

        deck_payloads = []
        for d in target_decks:
            deck_payloads.append({
                "id": d.id,
                "deck_name": d.deck_name,
                "commander_name": d.commander_name,
                "color_identity": d.color_identity,
                "archetype": d.archetype or "Commander Synergy",
                "cards": d.get_parsed_cards()[:60],
            })

        # 4. Dispatch to Gemini Fleet Synergy Advisor
        advisor = SecretLairGeminiAdvisor(api_key=effective_key, model=model)
        try:
            fleet_analysis = advisor.analyze_fleet_synergy(
                superdrop_title=announcement["title"],
                drops=enriched_drops,
                bundles=bundles,
                commander_decks=deck_payloads,
                custom_instructions=custom_instructions,
            )
        except GeminiAnalysisError as g_err:
            return jsonify({"error": str(g_err)}), 502
        except Exception as e:
            return jsonify({"error": f"Tactical analysis failed: {str(e)}"}), 500

        # 5. Save to database if requested
        saved_id = None
        if save_to_history:
            try:
                target_ids_str = ",".join(str(d["id"]) for d in deck_payloads)
                rec = SecretLairAnalysis(
                    user_id=user.id,
                    title=announcement["title"] or "Secret Lair Superdrop",
                    source_url=announcement["source_url"],
                    banner_image=announcement["banner_image"],
                    drops_data=json.dumps(enriched_drops),
                    analysis_json=json.dumps(fleet_analysis),
                    model_used=fleet_analysis.get("_model_used", model),
                    target_deck_ids=target_ids_str,
                )
                db.session.add(rec)
                db.session.commit()
                saved_id = rec.id
            except Exception as db_err:
                logger.error(f"Failed to persist SecretLairAnalysis: {db_err}")
                db.session.rollback()

        log_activity("ANALYSIS", details=f"Analyzed Secret Lair: {announcement['title']}", user=user)

        return jsonify({
            "success": True,
            "id": saved_id,
            "title": announcement["title"],
            "banner_image": announcement["banner_image"],
            "source_url": announcement["source_url"],
            "drops": enriched_drops,
            "bundles": bundles,
            "analysis": fleet_analysis,
        })

    @app.route("/api/secret-lair/history", methods=["GET"])
    @login_required
    def api_secret_lair_history():
        """Returns list of past Secret Lair analyses."""
        user = get_current_user()
        query = SecretLairAnalysis.query if user.is_admin else SecretLairAnalysis.query.filter(db.or_(SecretLairAnalysis.user_id == user.id, SecretLairAnalysis.user_id == None))
        records = query.order_by(SecretLairAnalysis.created_at.desc()).limit(30).all()
        return jsonify([r.to_dict() for r in records])

    @app.route("/api/secret-lair/history/<int:analysis_id>", methods=["GET", "DELETE"])
    @login_required
    def api_secret_lair_history_item(analysis_id):
        """Retrieves or deletes a single saved Secret Lair analysis."""
        user = get_current_user()
        entry = db.session.get(SecretLairAnalysis, analysis_id)
        if not entry:
            return jsonify({"error": "Saved analysis not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Access denied."}), 403

        if request.method == "DELETE":
            try:
                db.session.delete(entry)
                db.session.commit()
                return jsonify({"success": True, "message": "Analysis deleted."})
            except Exception as e:
                db.session.rollback()
                return jsonify({"error": str(e)}), 500

        return jsonify(entry.to_dict())

    @app.route("/api/secret-lair/quick-add-watchlist", methods=["POST"])
    @login_required
    def api_secret_lair_quick_add_watchlist():
        """Quickly adds a card from Secret Lair analysis directly to the user's Watchlist."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        card_name = data.get("card_name", "").strip()
        if not card_name:
            return jsonify({"error": "Card name is required."}), 400

        scryfall_id = data.get("scryfall_id")
        tag = data.get("tag", "Secret Lair").strip()

        existing = WatchlistItem.query.filter_by(user_id=user.id, name=card_name, is_active=True).first()
        if existing:
            return jsonify({"success": True, "already_exists": True, "message": f"'{card_name}' is already on your watchlist."})

        try:
            image_uri = data.get("image_uri")
            target_price = data.get("target_price")
            if not image_uri or not scryfall_id:
                card_obj = scryfall_provider.get_card_named(card_name)
                if card_obj:
                    scryfall_id = card_obj.get("id")
                    image_uri = card_obj.get("image_uri")
                    if not target_price:
                        p_tcg = scryfall_provider.get_tcgplayer_price(scryfall_id)
                        if p_tcg and p_tcg.get("price"):
                            target_price = round(p_tcg["price"] * 0.9, 2)

            item = WatchlistItem(
                user_id=user.id,
                name=card_name,
                scryfall_id=scryfall_id,
                image_uri=image_uri,
                finish="nonfoil",
                target_price=target_price,
                tag=tag,
                notify_mm_stock=True,
                notify_ck_stock=True,
                notify_scg_stock=True,
                notify_csi_stock=True,
                notify_gsg_stock=True,
                notify_tof_stock=True,
                notify_mp_stock=True,
            )
            db.session.add(item)
            db.session.commit()
            return jsonify({"success": True, "message": f"'{card_name}' successfully added to Watchlist."})
        except Exception as e:
            db.session.rollback()
            return jsonify({"error": str(e)}), 500

    # ----------------------------------------------------------------------
    # Collection Inventory & Dual-Tier Upgrade Endpoints
    # ----------------------------------------------------------------------

    @app.route("/inventory")
    @login_required
    def inventory_view():
        """User collection and inventory dashboard overview page with lightweight shell and fast telemetry."""
        user = get_current_user()
        telemetry = inventory_manager.get_collection_telemetry(user.id)
        telemetry["allocated_cards"] = inventory_manager.get_allocated_cards_count(user.id)
        picker_client_id = app.config.get("GOOGLE_PICKER_CLIENT_ID", "")
        picker_api_key = app.config.get("GOOGLE_PICKER_API_KEY", "")
        picker_app_id = app.config.get("GOOGLE_PICKER_APP_ID", "")
        drive_picker_configured = bool(picker_client_id and picker_api_key and picker_app_id)
        google_drive_oauth_configured = bool(app.config.get("GOOGLE_CLIENT_ID") and app.config.get("GOOGLE_CLIENT_SECRET"))
        google_drive_connected = bool(_get_session_drive_token())
        log_activity("PAGE_VIEW", details="Accessed Collection Inventory Dashboard", user=user)
        return render_template(
            "inventory.html",
            inventory=telemetry,
            saved_gdrive_url=user.inventory_gdrive_url or "",
            saved_gdrive_file_id=user.inventory_gdrive_file_id or "",
            saved_gdrive_file_name=user.inventory_gdrive_file_name or "",
            drive_picker_configured=drive_picker_configured,
            google_drive_oauth_configured=google_drive_oauth_configured,
            google_drive_connected=google_drive_connected,
            google_picker_client_id=picker_client_id,
            google_picker_api_key=picker_api_key,
            google_picker_app_id=picker_app_id,
            user_email=user.email or "",
            active_tab="inventory",
        )

    @app.route("/inventory/share-target", methods=["GET", "POST"])
    def inventory_share_target():
        """Graceful fallback if Android PWA share_target hits Flask without the Service Worker active."""
        return redirect(url_for("inventory_view"))

    @app.route("/api/inventory/cards", methods=["GET"])
    @login_required
    def api_inventory_cards():
        """Returns paginated, searchable, and filtered card inventory records."""
        user = get_current_user()
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 50, type=int)
        q = request.args.get("q", type=str)
        allocation = request.args.get("allocation", "all", type=str)
        foil = request.args.get("foil", "all", type=str)
        sort = request.args.get("sort", "name_asc", type=str)
        deck_id = request.args.get("deck_id", type=int)

        result = inventory_manager.get_paginated_inventory(
            user_id=user.id,
            page=page,
            per_page=per_page,
            q=q,
            allocation=allocation,
            foil=foil,
            sort=sort,
            current_deck_id=deck_id,
        )
        return jsonify({
            "success": True,
            **result,
        })

    @app.route("/api/inventory", methods=["GET"])
    @login_required
    def api_inventory_get():
        """Returns JSON collection telemetry and cards for current user."""
        user = get_current_user()
        deck_id = request.args.get("deck_id", type=int)
        include_cards = request.args.get("include_cards", "false").lower() in ("true", "1", "yes")
        summary = inventory_manager.get_inventory_summary(user.id, current_deck_id=deck_id, include_cards=include_cards)
        return jsonify({
            "success": True,
            "saved_gdrive_url": user.inventory_gdrive_url or "",
            "saved_gdrive_file_id": user.inventory_gdrive_file_id or "",
            "saved_gdrive_file_name": user.inventory_gdrive_file_name or "",
            **summary
        })

    def _parse_bool_flag(val: Any) -> bool:
        if isinstance(val, bool):
            return val
        if val is None:
            return False
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    def _unchanged_inventory_response(
        user: User,
        mode: str,
        extra_response: Optional[Dict[str, Any]] = None,
    ):
        """Returns fast 200 payload when downloaded Drive CSV hash matches the last replace sync."""
        telemetry = inventory_manager.get_collection_telemetry(user.id)
        allocated_cards = inventory_manager.get_allocated_cards_count(user.id)
        payload: Dict[str, Any] = {
            "success": True,
            "unchanged": True,
            "mode": mode,
            "added_count": 0,
            "updated_count": 0,
            **telemetry,
            "allocated_cards": allocated_cards,
            "errors": [],
            "errors_count": 0,
            "parsed_rows": 0,
        }
        if extra_response:
            payload.update(extra_response)
        return jsonify(payload)

    def _import_csv_for_user(
        user: User,
        csv_content: str,
        mode: str,
        activity_action: str,
        source_label: str,
        extra_response: Optional[Dict[str, Any]] = None,
        content_hash: Optional[str] = None,
        is_gdrive_source: bool = False,
    ):
        """Parses ManaBox CSV content, imports into user inventory, logs activity, and returns JSON response."""
        normalized_mode = (mode or "replace").strip().lower()
        if normalized_mode not in ("replace", "merge"):
            normalized_mode = "replace"

        try:
            parsed = ManaBoxInventoryParser.parse(csv_content)
        except InventoryParseError as e:
            return jsonify({"error": str(e), "errors": []}), 400
        except Exception as e:
            logger.error(f"Error parsing inventory CSV: {e}", exc_info=True)
            return jsonify({"error": f"CSV parse error: {str(e)}", "errors": []}), 400

        valid_cards = parsed.get("valid_cards", [])
        errors = parsed.get("errors", [])

        if not valid_cards:
            return jsonify({
                "error": "No valid cards could be parsed from the CSV file.",
                "errors": errors,
                "total_rows": parsed.get("total_rows", 0),
            }), 400

        try:
            import_result = inventory_manager.import_inventory(
                user_id=user.id,
                parsed_cards=valid_cards,
                mode=normalized_mode,
            )
            if normalized_mode == "replace":
                user.inventory_gdrive_sha256 = content_hash if is_gdrive_source else None
                db.session.commit()
                _invalidate_user_cache(user.id)
        except Exception as e:
            logger.error(f"Error importing collection cards for user {user.id}: {e}", exc_info=True)
            try:
                db.session.rollback()
            except Exception:
                pass
            return jsonify({"error": f"Failed to persist collection into database: {str(e)}", "errors": []}), 500

        try:
            log_activity(
                activity_action,
                details=f"{source_label}: Imported {import_result['added_count'] + import_result['updated_count']} cards ({normalized_mode} mode) with {len(errors)} row errors",
                user=user,
            )
        except Exception as e:
            logger.warning(f"Failed to record inventory import activity log ({activity_action}): {e}")

        allocated_cards = inventory_manager.get_allocated_cards_count(user.id)
        payload = {
            "success": True,
            "unchanged": False,
            **import_result,
            "allocated_cards": allocated_cards,
            "errors": errors,
            "errors_count": len(errors),
            "parsed_rows": parsed.get("total_rows", 0),
        }
        if extra_response:
            payload.update(extra_response)
        return jsonify(payload)

    def _run_gdrive_inventory_sync(
        user: User,
        gdrive_url: str,
        mode: str,
        force: bool = False,
        activity_action: str = "INVENTORY_GDRIVE_SYNC",
    ):
        """Downloads CSV from a Google Drive link, skips DB rewrite if SHA-256 matches, otherwise imports."""
        normalized_mode = (mode or "replace").strip().lower()
        if normalized_mode not in ("replace", "merge"):
            normalized_mode = "replace"

        try:
            csv_content, content_hash = ManaBoxInventoryParser.download_gdrive_csv_with_hash(gdrive_url)
        except InventoryParseError as e:
            return jsonify({"error": str(e), "errors": []}), 400
        except Exception as e:
            logger.error(f"Error downloading CSV from Google Drive: {e}", exc_info=True)
            return jsonify({"error": f"Failed to download file from Google Drive: {str(e)}", "errors": []}), 400

        if user.inventory_gdrive_url != gdrive_url:
            user.inventory_gdrive_url = gdrive_url
            db.session.commit()
            _invalidate_user_cache(user.id)

        if (
            normalized_mode == "replace"
            and not force
            and user.inventory_gdrive_sha256
            and user.inventory_gdrive_sha256 == content_hash
        ):
            return _unchanged_inventory_response(
                user,
                normalized_mode,
                extra_response={"gdrive_url": gdrive_url},
            )

        return _import_csv_for_user(
            user=user,
            csv_content=csv_content,
            mode=normalized_mode,
            activity_action=activity_action,
            source_label="Google Drive Link",
            extra_response={"gdrive_url": gdrive_url},
            content_hash=content_hash,
            is_gdrive_source=True,
        )

    @app.route("/api/inventory/upload", methods=["POST"])
    @login_required
    def api_inventory_upload():
        """Parses ManaBox CSV and updates user's collection in replace or merge mode."""
        user = get_current_user(attached=True)
        mode = request.form.get("mode", "replace").strip().lower()
        if mode not in ("replace", "merge"):
            mode = "replace"

        data = request.get_json(silent=True) or {} if request.is_json else {}
        gdrive_url = request.form.get("gdrive_url") or data.get("gdrive_url") or request.args.get("gdrive_url")
        if data.get("mode"):
            mode = str(data.get("mode")).strip().lower()
            if mode not in ("replace", "merge"):
                mode = "replace"
        force = _parse_bool_flag(
            request.form.get("force") if "force" in request.form else (
                data.get("force") if "force" in data else request.args.get("force")
            )
        )

        if gdrive_url and str(gdrive_url).strip():
            return _run_gdrive_inventory_sync(
                user=user,
                gdrive_url=str(gdrive_url).strip(),
                mode=mode,
                force=force,
                activity_action="INVENTORY_IMPORT",
            )

        csv_content = ""
        source_label = "CSV Upload"
        if "file" in request.files:
            file_obj = request.files["file"]
            if file_obj is not None:
                try:
                    raw_bytes = file_obj.read()
                    if not raw_bytes:
                        return jsonify({
                            "error": "The uploaded CSV file is empty (0 bytes). If picking from Google Drive on mobile, wait for the file to finish downloading and try again."
                        }), 400
                    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
                        csv_content = raw_bytes.decode("utf-16", errors="replace")
                    elif b"\x00" in raw_bytes[:8192]:
                        return jsonify({
                            "error": "The selected file appears to be a binary file rather than a ManaBox CSV export."
                        }), 400
                    else:
                        csv_content = raw_bytes.decode("utf-8-sig", errors="replace")
                    display_name = (file_obj.filename or "").strip() or "ManaBox_Collection.csv"
                    source_label = f"Local CSV ({display_name})"
                except Exception as e:
                    return jsonify({"error": f"Failed to read uploaded file: {str(e)}"}), 400
        elif request.is_json:
            csv_content = data.get("csv_content", "")
        else:
            csv_content = request.form.get("csv_content", "")

        if not csv_content or not csv_content.strip():
            return jsonify({"error": "No CSV content, file, or Google Drive link provided for upload."}), 400

        return _import_csv_for_user(
            user=user,
            csv_content=csv_content,
            mode=mode,
            activity_action="INVENTORY_IMPORT",
            source_label=source_label,
            extra_response={"gdrive_url": user.inventory_gdrive_url or ""},
            is_gdrive_source=False,
        )

    @app.route("/api/inventory/sync-gdrive", methods=["POST"])
    @login_required
    def api_inventory_sync_gdrive():
        """Synchronizes collection inventory from saved or provided Google Drive CSV link."""
        user = get_current_user(attached=True)
        data = request.get_json(silent=True) or {}
        gdrive_url = data.get("gdrive_url") or request.form.get("gdrive_url") or user.inventory_gdrive_url
        mode = (data.get("mode") or request.form.get("mode") or "replace").strip().lower()
        if mode not in ("replace", "merge"):
            mode = "replace"
        force = _parse_bool_flag(
            data.get("force") if "force" in data else (
                request.form.get("force") if "force" in request.form else request.args.get("force")
            )
        )

        if not gdrive_url or not str(gdrive_url).strip():
            return jsonify({
                "error": "No Google Drive link found. Please provide a Google Drive share link to your ManaBox CSV."
            }), 400

        return _run_gdrive_inventory_sync(
            user=user,
            gdrive_url=str(gdrive_url).strip(),
            mode=mode,
            force=force,
            activity_action="INVENTORY_GDRIVE_SYNC",
        )

    @app.route("/api/inventory/drive-files", methods=["GET"])
    @login_required
    def api_inventory_drive_files():
        """Lists CSV/Google Sheet files from the user's Google Drive using the server-side session OAuth token."""
        oauth_configured = bool(app.config.get("GOOGLE_CLIENT_ID") and app.config.get("GOOGLE_CLIENT_SECRET"))
        if not oauth_configured:
            return jsonify({
                "error": "Google OAuth is not configured on the server for in-app Drive browsing.",
                "connected": False,
                "oauth_configured": False,
            }), 503

        token = _get_session_drive_token()
        if not token:
            return jsonify({
                "success": True,
                "connected": False,
                "needs_auth": True,
                "auth_url": url_for("google_drive_auth"),
                "files": [],
            }), 200

        q = (request.args.get("q") or "").strip()
        show_all = _parse_bool_flag(request.args.get("all"))
        client = DriveClient()
        try:
            files = client.list_csv_files(token, query=q, show_all=show_all)
        except DrivePickerError as e:
            status = getattr(e, "status_code", 400)
            if status == 401:
                _clear_session_drive_token()
                return jsonify({
                    "error": str(e),
                    "connected": False,
                    "needs_auth": True,
                    "auth_url": url_for("google_drive_auth"),
                }), 401
            return jsonify({"error": str(e), "connected": True}), status
        except Exception as e:
            logger.error(f"Error listing Google Drive files: {e}", exc_info=True)
            return jsonify({"error": f"Failed to list Google Drive files: {str(e)}", "connected": True}), 500

        return jsonify({
            "success": True,
            "connected": True,
            "needs_auth": False,
            "files": files,
        })

    @app.route("/api/inventory/import-drive", methods=["POST"])
    @login_required
    def api_inventory_import_drive():
        """Imports a ManaBox CSV or Google Sheet picked via Google Picker or in-app Drive browser."""
        user = get_current_user(attached=True)
        data = request.get_json(silent=True) or {}
        token = str(data.get("access_token") or "").strip()
        use_session_token = _parse_bool_flag(data.get("use_session_token"))
        mode = str(data.get("mode") or "replace").strip().lower()
        if mode not in ("replace", "merge"):
            mode = "replace"
        file_id = str(data.get("file_id") or "").strip()
        file_name = str(data.get("file_name") or "").strip()
        reuse_last = str(data.get("reuse_last") or "").strip().lower() in ("1", "true", "yes")
        force = _parse_bool_flag(data.get("force"))

        if reuse_last and not file_id:
            file_id = (user.inventory_gdrive_file_id or "").strip()
            if not file_name:
                file_name = (user.inventory_gdrive_file_name or "").strip()

        if not file_id:
            return jsonify({"error": "No Google Drive file selected.", "errors": []}), 400

        client = DriveClient()
        using_server_session = use_session_token or (not token and bool(_get_session_drive_token()))
        if using_server_session:
            session_token = _get_session_drive_token()
            if not session_token:
                return jsonify({
                    "error": "Google Drive session expired. Please reconnect Google Drive.",
                    "needs_auth": True,
                    "auth_url": url_for("google_drive_auth"),
                    "errors": [],
                }), 401
            token = session_token
        else:
            picker_client_id = app.config.get("GOOGLE_PICKER_CLIENT_ID", "")
            if not picker_client_id:
                return jsonify({"error": "Google Drive Picker is not configured on the server.", "errors": []}), 503

            try:
                client.verify_token(token, picker_client_id)
            except DrivePickerError as e:
                return jsonify({"error": str(e), "errors": []}), 401

        try:
            meta = client.get_metadata(file_id, token)
            csv_content = client.download_csv_text(file_id, meta.get("mimeType"), token)
        except DrivePickerError as e:
            status = getattr(e, "status_code", 400)
            if using_server_session and status == 401:
                _clear_session_drive_token()
                return jsonify({
                    "error": str(e),
                    "needs_auth": True,
                    "auth_url": url_for("google_drive_auth"),
                    "errors": [],
                }), 401
            return jsonify({"error": str(e), "errors": []}), 400
        except Exception as e:
            logger.error(f"Error downloading file from Google Drive Picker API: {e}", exc_info=True)
            return jsonify({"error": f"Failed to download file from Google Drive: {str(e)}", "errors": []}), 400

        user.inventory_gdrive_file_id = file_id[:128]
        user.inventory_gdrive_file_name = (meta.get("name") or file_name or "Drive CSV")[:255]
        db.session.commit()
        _invalidate_user_cache(user.id)

        content_hash = ManaBoxInventoryParser.compute_content_hash(csv_content)
        extra_resp = {
            "gdrive_file_id": user.inventory_gdrive_file_id,
            "gdrive_file_name": user.inventory_gdrive_file_name,
        }
        if (
            mode == "replace"
            and not force
            and user.inventory_gdrive_sha256
            and user.inventory_gdrive_sha256 == content_hash
        ):
            return _unchanged_inventory_response(user, mode, extra_response=extra_resp)

        return _import_csv_for_user(
            user=user,
            csv_content=csv_content,
            mode=mode,
            activity_action="INVENTORY_GDRIVE_PICKER_IMPORT",
            source_label=f"Google Drive ({user.inventory_gdrive_file_name})",
            extra_response=extra_resp,
            content_hash=content_hash,
            is_gdrive_source=True,
        )

    @app.route("/api/inventory/card/<int:card_id>", methods=["DELETE"])
    @login_required
    def api_inventory_delete_card(card_id: int):
        """Deletes a single card from the user's inventory."""
        user = get_current_user(attached=True)
        card = db.session.get(UserInventoryCard, card_id)
        if not card or card.user_id != user.id:
            return jsonify({"error": "Card not found in your inventory."}), 404

        card_name = card.name
        db.session.delete(card)
        user.inventory_gdrive_sha256 = None
        db.session.commit()
        _invalidate_user_cache(user.id)
        inventory_manager.bump_inventory_version(user.id)
        log_activity("INVENTORY_DELETE", details=f"Removed '{card_name}' from collection", user=user)
        return jsonify({"success": True, "message": f"Removed '{card_name}' from your collection."})

    @app.route("/api/inventory/clear", methods=["POST"])
    @login_required
    def api_inventory_clear():
        """Clears all inventory cards for the current user."""
        user = get_current_user(attached=True)
        count = UserInventoryCard.query.filter_by(user_id=user.id).delete()
        user.inventory_gdrive_sha256 = None
        db.session.commit()
        _invalidate_user_cache(user.id)
        inventory_manager.bump_inventory_version(user.id)
        log_activity("INVENTORY_CLEAR", details=f"Cleared {count} items from collection", user=user)
        return jsonify({"success": True, "message": f"Successfully cleared {count} collection entries."})

    @app.route("/api/inventory/enrich/status", methods=["GET"])
    @login_required
    def api_inventory_enrich_status():
        """Returns background enrichment status and progress for user's collection."""
        user = get_current_user()
        status = inventory_manager.get_enrichment_status(user.id)
        return jsonify({"success": True, **status})

    @app.route("/api/inventory/enrich/start", methods=["POST"])
    @login_required
    def api_inventory_enrich_start():
        """Triggers asynchronous background collection enrichment for user's collection."""
        user = get_current_user()
        status = inventory_manager.start_background_enrichment(user.id)
        return jsonify({"success": True, **status})

    @app.route("/api/deck/<int:deck_id>/upgrades", methods=["GET"])
    @login_required
    def api_deck_upgrades(deck_id: int):
        """Generates dual-tier upgrade recommendations: Owned Swaps ('In Your Binder') & Shopping List ('To Buy') with EDHREC synergy."""
        user = get_current_user()
        entry = DeckAnalysis.query.options(db.undefer_group("ai_blobs")).filter_by(id=deck_id).first()
        if not entry:
            return jsonify({"error": "Deck not found."}), 404

        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized access to deck."}), 403

        theme = request.args.get("theme", "").strip() or None
        anti_salt = request.args.get("anti_salt", "0").strip().lower() in ("1", "true", "yes", "on")
        force_refresh = request.args.get("refresh", "0").strip().lower() in ("1", "true", "yes", "on")
        is_pauper_arg = request.args.get("is_pauper")
        is_pauper_override = None
        if is_pauper_arg is not None:
            is_pauper_override = is_pauper_arg.strip().lower() in ("1", "true", "yes", "on")

        # If not explicitly refreshed, check if stored upgrades match the requested filters
        current_inv_version = inventory_manager.get_inventory_version(user.id)
        if not force_refresh:
            cached_upgrades = entry.get_upgrades()
            if cached_upgrades and isinstance(cached_upgrades, dict) and cached_upgrades.get("owned_swaps") is not None:
                cached_theme = cached_upgrades.get("theme_applied")
                cached_anti_salt = bool(cached_upgrades.get("anti_salt_applied", False))
                cached_inv_version = cached_upgrades.get("inventory_version", 0)
                # If cached upgrades were not partial and inventory has not been modified since, serve cache
                if cached_theme == theme and cached_anti_salt == anti_salt and not cached_upgrades.get("partial", False) and cached_inv_version == current_inv_version:
                    payload = dict(cached_upgrades)
                    payload["success"] = True
                    payload["deck_id"] = deck_id
                    payload["deck_name"] = entry.deck_name
                    payload["cached"] = True
                    return jsonify(payload)

        user_cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
        allocations = inventory_manager.get_user_card_allocations(user.id, current_deck_id=deck_id)
        ai_analysis = entry.get_analysis()

        # Asynchronously trigger background collection enrichment if any cards lack metadata
        enrich_status = inventory_manager.get_enrichment_status(user.id)
        if enrich_status.get("unresolved_count", 0) > 0 and not enrich_status.get("is_running"):
            enrich_status = inventory_manager.start_background_enrichment(user.id)

        # Ingest EDHREC commander metadata & synergy scores
        edhrec_data = None
        current_edhrec_provider = getattr(app, "edhrec_provider", edhrec_provider)
        current_upgrade_engine = getattr(app, "upgrade_engine", upgrade_engine)
        if entry.commander_name:
            try:
                edhrec_data = current_edhrec_provider.get_commander_data(entry.commander_name, theme=theme)
                if edhrec_data:
                    edhrec_data["top_salt_map"] = current_edhrec_provider.get_top_salt_cards()
            except Exception as e:
                logger.warning(f"Failed to fetch EDHREC data for deck {deck_id}: {e}")

        results = current_upgrade_engine.generate_upgrades(
            deck=entry,
            user_inventory=user_cards,
            allocations=allocations,
            ai_analysis=ai_analysis,
            edhrec_data=edhrec_data,
            theme=theme,
            anti_salt=anti_salt,
            is_pauper=is_pauper_override,
            deck_stats=entry.get_stats(),
            time_budget_s=8.0,
        )

        edhrec_summary = None
        if edhrec_data:
            edhrec_summary = {
                "slug": edhrec_data.get("slug"),
                "rank": edhrec_data.get("rank"),
                "num_decks": edhrec_data.get("num_decks", 0),
                "salt_score": edhrec_data.get("salt_score"),
                "edhrec_url": edhrec_data.get("edhrec_url"),
                "active_theme": edhrec_data.get("active_theme"),
                "themes": edhrec_data.get("themes", []),
                "articles": edhrec_data.get("articles", []),
            }

        response_payload = {
            "success": True,
            "deck_id": deck_id,
            "deck_name": entry.deck_name,
            "cached": False,
            "edhrec": edhrec_summary,
            "enrichment": enrich_status,
            "inventory_version": current_inv_version,
            **results,
        }

        # Persist evaluation results to avoid redundant external calls and preserve has_upgrades status
        try:
            import json
            entry.upgrades_json = json.dumps(response_payload)
            db.session.commit()
        except Exception as e:
            logger.warning(f"Failed to persist upgrades_json for deck {deck_id}: {e}")
            try:
                db.session.rollback()
            except Exception:
                pass

        return jsonify(response_payload)

    @app.route("/api/deck/<int:deck_id>/edhrec", methods=["GET"])
    @login_required
    def api_deck_edhrec(deck_id: int):
        """Fetches EDHREC metadata, rankings, primers, themes, and combo status for a saved deck."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized access to deck."}), 403

        theme = request.args.get("theme", "").strip() or None
        cmdr = entry.commander_name
        if not cmdr:
            return jsonify({"success": True, "found": False, "message": "No commander identified for this deck."})

        current_edhrec_provider = getattr(app, "edhrec_provider", edhrec_provider)
        current_upgrade_engine = getattr(app, "upgrade_engine", upgrade_engine)

        try:
            data = current_edhrec_provider.get_commander_data(cmdr, theme=theme)
            if not data:
                return jsonify({"success": True, "found": False, "commander": cmdr, "message": "Commander not found on EDHREC."})

            cards = entry.get_parsed_cards()
            user_cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
            combo_eval = current_upgrade_engine.evaluate_combos(
                combos=data.get("combos", []),
                deck_cards=cards,
                user_inventory=user_cards,
            )

            return jsonify({
                "success": True,
                "found": True,
                "deck_id": deck_id,
                "commander": cmdr,
                "edhrec": data,
                "combos_evaluation": combo_eval,
            })
        except Exception as e:
            logger.error(f"Error fetching EDHREC metadata for deck {deck_id}: {e}", exc_info=True)
            return jsonify({"success": True, "found": False, "error": str(e)}), 200

    @app.route("/api/edhrec/top-salt", methods=["GET"])
    @login_required
    def api_edhrec_top_salt():
        """Returns top salty cards from EDHREC."""
        try:
            current_edhrec_provider = getattr(app, "edhrec_provider", edhrec_provider)
            salt_cards = current_edhrec_provider.get_top_salt_cards()
            return jsonify({"success": True, "salt_cards": salt_cards})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.route("/api/deck/<int:deck_id>/tactics", methods=["GET"])
    @login_required
    def api_deck_tactics(deck_id: int):
        """Fetches stored Commander Tactics sections and current staleness telemetry."""
        user = get_current_user()
        entry = DeckAnalysis.query.options(db.undefer_group("ai_blobs")).filter_by(id=deck_id).first()
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized access to deck."}), 403

        status = entry.get_tactics_status()
        tactics = entry.get_tactics()
        return jsonify({
            "success": True,
            "deck_id": deck_id,
            "tactics": tactics,
            "status": status,
            "available_sections": TACTICS_SECTIONS,
        })

    @app.route("/api/deck/<int:deck_id>/tactics/<section>", methods=["POST"])
    @login_required
    def api_deck_generate_tactics_section(deck_id: int, section: str):
        """Generates or regenerates a specific Commander Tactics section using Gemini AI."""
        user = get_current_user()
        entry = DeckAnalysis.query.options(db.undefer_group("ai_blobs")).filter_by(id=deck_id).first()
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized access to deck."}), 403

        if section not in TACTICS_SECTIONS:
            return jsonify({"error": f"Invalid tactics section '{section}'."}), 400

        data = request.get_json(silent=True) or {}
        default_model = SystemSetting.get_val("gemini_default_model") or app.config.get("GEMINI_DEFAULT_MODEL", GEMINI_DEFAULT_MODEL)
        model = data.get("model") or default_model
        user_api_key = data.get("api_key", "").strip()

        effective_key = user_api_key or SystemSetting.get_val("gemini_api_key") or app.config.get("GEMINI_API_KEY")
        if not effective_key:
            return jsonify({
                "error": "Gemini API key is required. Please set GEMINI_API_KEY or configure your key in the settings modal."
            }), 400

        cards = entry.get_parsed_cards()
        if not cards:
            return jsonify({"error": "Saved deck contains no card entries."}), 400

        cmdrs = [c.strip() for c in (entry.commander_name or "").split(",") if c.strip()]
        deck_payload = {
            "deck_name": entry.deck_name,
            "commander": cmdrs,
            "cards": cards,
            "color_identity": entry.get_color_identity_list(),
            "is_pauper": entry.is_pauper_commander,
            "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
        }

        # Scryfall metadata enrichment + optional EDHREC combo grounding (fetched concurrently)
        card_names = [c["name"] for c in cards]
        scryfall_map = {}
        extra_context = ""

        def _fetch_scryfall():
            res_map, _ = scryfall_provider.get_cards_collection(card_names)
            return res_map

        if section == "combos" and entry.commander_name:
            current_edhrec_provider = getattr(app, "edhrec_provider", edhrec_provider)
            current_upgrade_engine = getattr(app, "upgrade_engine", upgrade_engine)
            commander_name_str = entry.commander_name

            with ThreadPoolExecutor(max_workers=2) as pool:
                scry_future = pool.submit(_fetch_scryfall)
                edh_future = pool.submit(current_edhrec_provider.get_commander_data, commander_name_str)

                try:
                    scryfall_map = scry_future.result()
                except Exception as e:
                    logger.warning(f"Failed to fetch Scryfall metadata for tactics generation: {e}")
                    scryfall_map = {}

                try:
                    edh_data = edh_future.result()
                    if edh_data and edh_data.get("combos"):
                        eval_res = current_upgrade_engine.evaluate_combos(
                            combos=edh_data.get("combos", []),
                            deck_cards=cards,
                            user_inventory=[],
                        )
                        assembled = eval_res.get("assembled", [])
                        near = eval_res.get("near_combos", [])
                        if assembled:
                            as_lines = [f"- {c.get('name', 'Combo')}: cards [{', '.join(c.get('cards', []))}] -> {c.get('results', '')}" for c in assembled[:5]]
                            extra_context += "Known 100% assembled combos in deck from Commander Spellbook:\n" + "\n".join(as_lines) + "\n"
                        if near:
                            nr_lines = [f"- {c.get('name', 'Near Combo')}: has [{', '.join(c.get('cards_in_deck', []))}], needs [{', '.join(c.get('cards_missing', []))}] -> {c.get('results', '')}" for c in near[:5]]
                            extra_context += "Known near combos missing 1 card from Commander Spellbook:\n" + "\n".join(nr_lines) + "\n"
                except Exception as e:
                    logger.info(f"Skipping EDHREC combo grounding for tactics: {e}")
        else:
            try:
                scryfall_map = _fetch_scryfall()
            except Exception as e:
                logger.warning(f"Failed to fetch Scryfall metadata for tactics generation: {e}")
                scryfall_map = {}

        try:
            analyzer = GeminiAnalyzer(api_key=effective_key, model=model)
            section_result = analyzer.generate_tactics_section(
                section=section,
                deck_data=deck_payload,
                scryfall_metadata=scryfall_map,
                extra_context=extra_context,
                preferred_model=model,
            )

            actual_model = section_result.get("_model_used") or model

            # Safe concurrency merge per deck_id
            lock = _deck_tactics_locks[deck_id]
            with lock:
                db.session.refresh(entry)
                current_tactics = entry.get_tactics() or {}
                if "sections" not in current_tactics or not isinstance(current_tactics["sections"], dict):
                    current_tactics["sections"] = {}
                current_tactics["version"] = 1

                fp = entry.compute_decklist_fingerprint()
                section_record = {
                    "data": section_result,
                    "deck_fingerprint": fp,
                    "model_used": actual_model,
                    "generated_at": utc_now().isoformat(),
                }
                current_tactics["sections"][section] = section_record
                entry.tactics_json = json.dumps(current_tactics)
                entry.updated_at = utc_now()
                db.session.commit()

            log_activity("DECK_TACTICS", details=f"Generated tactics section '{section}' for deck '{entry.deck_name}' via {actual_model}", user=user)

            return jsonify({
                "success": True,
                "deck_id": deck_id,
                "section": section,
                "entry": section_record,
                "status": entry.get_tactics_status(),
            })

        except GeminiAnalysisError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.error(f"Error generating tactics for deck {deck_id} section {section}: {e}", exc_info=True)
            return jsonify({"error": f"Tactics generation failed: {str(e)}"}), 500

    @app.route("/api/deck/<int:deck_id>/tactics", methods=["DELETE"])
    @login_required
    def api_deck_clear_tactics(deck_id: int):
        """Clears all stored Commander Tactics for a deck."""
        user = get_current_user()
        entry = DeckAnalysis.query.options(db.undefer_group("ai_blobs")).filter_by(id=deck_id).first()
        if not entry:
            return jsonify({"error": "Saved deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized access to deck."}), 403

        entry.tactics_json = None
        entry.updated_at = utc_now()
        db.session.commit()

        log_activity("DECK_TACTICS_CLEAR", details=f"Cleared tactics for deck '{entry.deck_name}'", user=user)
        return jsonify({
            "success": True,
            "message": f"Tactics cleared for '{entry.deck_name}'.",
            "status": entry.get_tactics_status(),
        })

    def _update_cached_upgrades_after_modification(
        entry: DeckAnalysis,
        added_card: Optional[str] = None,
        removed_card: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Updates cached upgrades_json in-place after adding, cutting, or swapping a card,
        preventing recommendations from being wiped out.
        """
        cached = entry.get_upgrades()
        if not cached or not isinstance(cached, dict):
            return None
        try:
            def _match(n1: str, n2: str) -> bool:
                a = (n1 or "").strip().lower()
                b = (n2 or "").strip().lower()
                if a == b:
                    return True
                a_front = a.split(" // ")[0].strip() if " // " in a else a
                b_front = b.split(" // ")[0].strip() if " // " in b else b
                return a_front == b_front

            if added_card:
                if "owned_swaps" in cached and isinstance(cached["owned_swaps"], list):
                    prev_len = len(cached["owned_swaps"])
                    cached["owned_swaps"] = [s for s in cached["owned_swaps"] if not _match(s.get("card_in", ""), added_card)]
                    if len(cached["owned_swaps"]) != prev_len:
                        cached["owned_count"] = len(cached["owned_swaps"])

                if "shopping_list" in cached and isinstance(cached["shopping_list"], dict):
                    for bracket in ("budget", "moderate", "high_impact"):
                        if bracket in cached["shopping_list"] and isinstance(cached["shopping_list"][bracket], list):
                            cached["shopping_list"][bracket] = [s for s in cached["shopping_list"][bracket] if not _match(s.get("name", ""), added_card)]

                if "all_shopping_cards" in cached and isinstance(cached["all_shopping_cards"], list):
                    cached["all_shopping_cards"] = [s for s in cached["all_shopping_cards"] if not _match(s.get("name", ""), added_card)]
                    cached["shopping_count"] = len(cached["all_shopping_cards"])

            if removed_card:
                if "owned_swaps" in cached and isinstance(cached["owned_swaps"], list):
                    for s in cached["owned_swaps"]:
                        if _match(s.get("card_out", ""), removed_card):
                            s["card_out"] = "Flexible Slot"

            import json
            entry.upgrades_json = json.dumps(cached)
            return cached
        except Exception as e:
            logger.warning(f"Error updating cached upgrades for deck {entry.id}: {e}")
            return None

    @app.route("/api/deck/<int:deck_id>/apply-swap", methods=["POST"])
    @login_required
    def api_deck_apply_swap(deck_id: int):
        """Applies a proposed card swap: cuts card_out from deck, slots in card_in, and recalculates stats."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Deck not found."}), 404

        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized to edit this deck."}), 403

        data = request.get_json(silent=True) or {}
        card_out_name = data.get("card_out", "").strip()
        card_in_name = data.get("card_in", "").strip()

        if not card_out_name or not card_in_name:
            return jsonify({"error": "Both 'card_out' and 'card_in' card names are required."}), 400

        current_cards = entry.get_parsed_cards()
        if not current_cards:
            return jsonify({"error": "Deck contains no cards."}), 400

        # Helper for bidirectional DFC and exact name matching
        def _match_name(name_a: str, name_b: str) -> bool:
            a = (name_a or "").strip().lower()
            b = (name_b or "").strip().lower()
            if a == b:
                return True
            a_front = a.split(" // ")[0].strip() if " // " in a else a
            b_front = b.split(" // ")[0].strip() if " // " in b else b
            return a_front == b_front

        # Locate card_out in deck
        found_idx = -1
        for idx, c in enumerate(current_cards):
            if _match_name(c.get("name", ""), card_out_name):
                found_idx = idx
                break

        actual_cut_name = card_out_name
        if found_idx == -1:
            total_qty = sum(c.get("quantity", 1) for c in current_cards)
            if total_qty >= 100:
                for idx in range(len(current_cards) - 1, -1, -1):
                    c = current_cards[idx]
                    sec = (c.get("section") or "mainboard").lower()
                    t_line = (c.get("type_line") or "").lower()
                    if sec not in ("commander", "command zone") and "basic" not in t_line:
                        found_idx = idx
                        actual_cut_name = c.get("name", "Card")
                        break
                if found_idx == -1:
                    for idx in range(len(current_cards) - 1, -1, -1):
                        c = current_cards[idx]
                        sec = (c.get("section") or "mainboard").lower()
                        if sec not in ("commander", "command zone"):
                            found_idx = idx
                            actual_cut_name = c.get("name", "Card")
                            break

        out_section = "mainboard"
        if found_idx >= 0:
            out_card = current_cards[found_idx]
            out_qty = out_card.get("quantity", 1)
            out_section = out_card.get("section", "mainboard")

            if out_qty > 1:
                out_card["quantity"] = out_qty - 1
            else:
                current_cards.pop(found_idx)

        target_in_lower = card_in_name.lower().strip()
        already_in_idx = -1
        for idx, c in enumerate(current_cards):
            if _match_name(c.get("name", ""), card_in_name):
                already_in_idx = idx
                break

        if already_in_idx >= 0:
            current_cards[already_in_idx]["quantity"] = current_cards[already_in_idx].get("quantity", 1) + 1
        else:
            inv_card = UserInventoryCard.query.filter(
                UserInventoryCard.user_id == user.id,
                db.or_(
                    db.func.lower(UserInventoryCard.name) == target_in_lower,
                    db.func.lower(UserInventoryCard.name).like(f"{target_in_lower.split(' // ')[0].strip()}%")
                )
            ).first()

            meta_map, _ = scryfall_provider.get_cards_collection([card_in_name])
            meta = meta_map.get(target_in_lower, {})
            if not meta and " // " in card_in_name:
                meta = meta_map.get(card_in_name.split(" // ")[0].lower().strip(), {})

            img = (
                (inv_card.image_uri if inv_card else None)
                or meta.get("image_uri")
                or meta.get("small_image_uri")
            )

            new_card_obj = {
                "name": (inv_card.name if inv_card else None) or meta.get("name") or card_in_name,
                "quantity": 1,
                "section": out_section,
                "set_code": (inv_card.set_code if inv_card else None) or meta.get("set_code", ""),
                "collector_number": (inv_card.collector_number if inv_card else None) or meta.get("collector_number", ""),
                "image_uri": img,
                "small_image_uri": meta.get("small_image_uri") or img,
                "art_crop_uri": meta.get("art_crop_uri") or img,
                "mana_cost": (inv_card.mana_cost if inv_card else None) or meta.get("mana_cost", ""),
                "cmc": inv_card.cmc if (inv_card and inv_card.cmc is not None) else meta.get("cmc", 0),
                "type_line": (inv_card.type_line if inv_card else None) or meta.get("type_line", "Unknown"),
                "oracle_text": (inv_card.oracle_text if inv_card else None) or meta.get("oracle_text", ""),
                "colors": meta.get("colors", []),
                "color_identity": inv_card.get_color_identity_list() if inv_card else meta.get("color_identity", []),
                "rarity": (inv_card.rarity if inv_card else None) or meta.get("rarity", ""),
                "price_usd": inv_card.price_usd if (inv_card and inv_card.price_usd is not None) else meta.get("prices", {}).get("usd"),
                "tcgplayer_url": meta.get("tcgplayer_url"),
                "legalities": meta.get("legalities", {}),
            }
            current_cards.append(new_card_obj)

        cmdrs = [c.strip() for c in (entry.commander_name or "").split(",") if c.strip()]
        analyzed_deck = deck_analyzer.analyze({
            "deck_name": entry.deck_name,
            "commander": cmdrs,
            "cards": current_cards,
            "is_pauper": entry.is_pauper_commander,
            "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
        })

        import json
        new_stats = analyzed_deck.get("stats", {})

        entry.cards_data = json.dumps(current_cards)
        entry.stats_json = json.dumps(new_stats)
        entry.total_cards = sum(c.get("quantity", 1) for c in current_cards)
        entry.total_value = new_stats.get("total_value")
        entry.avg_cmc = new_stats.get("avg_cmc")
        updated_upgrades = _update_cached_upgrades_after_modification(entry, added_card=card_in_name, removed_card=actual_cut_name)
        entry.updated_at = utc_now()
        db.session.commit()

        log_activity(
            "DECK_APPLY_SWAP",
            details=f"Applied card swap in '{entry.deck_name}': +{card_in_name}, -{actual_cut_name}",
            user=user
        )

        msg = f"Successfully slotted {card_in_name} into deck!"
        if found_idx >= 0:
            msg = f"Successfully replaced {actual_cut_name} with {card_in_name}!"

        deck_dict = entry.to_dict(include_full=True)
        _attach_ownership_and_allocations(deck_dict, user.id if user else None)

        return jsonify({
            "success": True,
            "message": msg,
            "deck": deck_dict,
            "upgrades": updated_upgrades,
            "swapped": {
                "card_out": actual_cut_name,
                "card_in": card_in_name,
            },
        })

    @app.route("/api/deck/<int:deck_id>/add-card", methods=["POST"])
    @login_required
    def api_deck_add_card(deck_id: int):
        """Directly adds a single card to a deck and recalculates stats."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized to edit this deck."}), 403

        data = request.get_json(silent=True) or {}
        card_name = (data.get("card_name") or data.get("name") or "").strip()
        if not card_name:
            return jsonify({"error": "Card name is required."}), 400

        current_cards = entry.get_parsed_cards()
        target_lower = card_name.lower()

        found = False
        for c in current_cards:
            c_name = c.get("name", "").strip().lower()
            if c_name == target_lower or (" // " in c_name and c_name.split(" // ")[0].strip() == target_lower):
                c["quantity"] = c.get("quantity", 1) + 1
                found = True
                break

        if not found:
            inv_card = UserInventoryCard.query.filter(
                UserInventoryCard.user_id == user.id,
                db.func.lower(UserInventoryCard.name) == target_lower
            ).first()

            meta_map, _ = scryfall_provider.get_cards_collection([card_name])
            meta = meta_map.get(target_lower, {})

            img = (inv_card.image_uri if inv_card else None) or meta.get("image_uri") or meta.get("small_image_uri")
            new_card = {
                "name": (inv_card.name if inv_card else None) or meta.get("name") or card_name,
                "quantity": 1,
                "section": "mainboard",
                "set_code": (inv_card.set_code if inv_card else None) or meta.get("set_code", ""),
                "collector_number": (inv_card.collector_number if inv_card else None) or meta.get("collector_number", ""),
                "image_uri": img,
                "small_image_uri": meta.get("small_image_uri") or img,
                "art_crop_uri": meta.get("art_crop_uri") or img,
                "mana_cost": (inv_card.mana_cost if inv_card else None) or meta.get("mana_cost", ""),
                "cmc": inv_card.cmc if (inv_card and inv_card.cmc is not None) else meta.get("cmc", 0),
                "type_line": (inv_card.type_line if inv_card else None) or meta.get("type_line", "Unknown"),
                "oracle_text": (inv_card.oracle_text if inv_card else None) or meta.get("oracle_text", ""),
                "colors": meta.get("colors", []),
                "color_identity": inv_card.get_color_identity_list() if inv_card else meta.get("color_identity", []),
                "rarity": (inv_card.rarity if inv_card else None) or meta.get("rarity", ""),
                "price_usd": inv_card.price_usd if (inv_card and inv_card.price_usd is not None) else meta.get("prices", {}).get("usd"),
                "tcgplayer_url": meta.get("tcgplayer_url"),
                "legalities": meta.get("legalities", {}),
            }
            current_cards.append(new_card)

        cmdrs = [c.strip() for c in (entry.commander_name or "").split(",") if c.strip()]
        analyzed_deck = deck_analyzer.analyze({
            "deck_name": entry.deck_name,
            "commander": cmdrs,
            "cards": current_cards,
            "is_pauper": entry.is_pauper_commander,
            "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
        })

        import json
        new_stats = analyzed_deck.get("stats", {})
        entry.cards_data = json.dumps(current_cards)
        entry.stats_json = json.dumps(new_stats)
        entry.total_cards = sum(c.get("quantity", 1) for c in current_cards)
        entry.total_value = new_stats.get("total_value")
        entry.avg_cmc = new_stats.get("avg_cmc")
        _update_cached_upgrades_after_modification(entry, added_card=card_name)
        entry.updated_at = utc_now()
        db.session.commit()

        log_activity("DECK_CARD_ADD", details=f"Added '{card_name}' to deck '{entry.deck_name}'", user=user)

        deck_dict = entry.to_dict(include_full=True)
        _attach_ownership_and_allocations(deck_dict, user.id if user else None)

        return jsonify({
            "success": True,
            "message": f"Successfully added '{card_name}' to {entry.deck_name}!",
            "deck": deck_dict,
        })

    @app.route("/api/deck/<int:deck_id>/remove-card", methods=["POST"])
    @login_required
    def api_deck_remove_card(deck_id: int):
        """Removes a card or decrements its quantity in a deck and recalculates stats."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Deck not found."}), 404
        if not user.is_admin and entry.user_id and entry.user_id != user.id:
            return jsonify({"error": "Unauthorized to edit this deck."}), 403

        data = request.get_json(silent=True) or {}
        card_name = (data.get("card_name") or data.get("name") or "").strip()
        if not card_name:
            return jsonify({"error": "Card name is required."}), 400

        current_cards = entry.get_parsed_cards()
        target_lower = card_name.lower()

        found_idx = -1
        for idx, c in enumerate(current_cards):
            c_name = c.get("name", "").strip().lower()
            if c_name == target_lower or (" // " in c_name and c_name.split(" // ")[0].strip() == target_lower):
                found_idx = idx
                break

        if found_idx == -1:
            return jsonify({"error": f"Card '{card_name}' not found in deck."}), 404

        card = current_cards[found_idx]
        qty = card.get("quantity", 1)
        remove_all = data.get("all", False) or qty <= 1

        if remove_all:
            current_cards.pop(found_idx)
        else:
            card["quantity"] = qty - 1

        cmdrs = [c.strip() for c in (entry.commander_name or "").split(",") if c.strip()]
        analyzed_deck = deck_analyzer.analyze({
            "deck_name": entry.deck_name,
            "commander": cmdrs,
            "cards": current_cards,
            "is_pauper": entry.is_pauper_commander,
            "deck_format": entry.deck_format or ("pauper_commander" if entry.is_pauper_commander else "commander"),
        })

        import json
        new_stats = analyzed_deck.get("stats", {})
        entry.cards_data = json.dumps(current_cards)
        entry.stats_json = json.dumps(new_stats)
        entry.total_cards = sum(c.get("quantity", 1) for c in current_cards)
        entry.total_value = new_stats.get("total_value")
        entry.avg_cmc = new_stats.get("avg_cmc")
        _update_cached_upgrades_after_modification(entry, removed_card=card_name)
        entry.updated_at = utc_now()
        db.session.commit()

        log_activity("DECK_CARD_REMOVE", details=f"Removed '{card_name}' from deck '{entry.deck_name}'", user=user)

        deck_dict = entry.to_dict(include_full=True)
        _attach_ownership_and_allocations(deck_dict, user.id if user else None)

        return jsonify({
            "success": True,
            "message": f"Successfully removed '{card_name}' from {entry.deck_name}.",
            "deck": deck_dict,
        })

    @app.route("/api/deck/<int:deck_id>/wishlist/export", methods=["POST", "GET"])
    @login_required
    def api_deck_wishlist_export(deck_id: int):
        """Generates ManaBox-compatible Wishlist export for external acquisitions."""
        user = get_current_user()
        entry = db.session.get(DeckAnalysis, deck_id)
        if not entry:
            return jsonify({"error": "Deck not found."}), 404

        data = request.get_json(silent=True) or {}
        format_type = (data.get("format") or request.args.get("format") or "csv").lower()

        user_cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
        allocations = inventory_manager.get_user_card_allocations(user.id, current_deck_id=deck_id)
        ai_analysis = entry.get_analysis()

        results = upgrade_engine.generate_upgrades(
            deck=entry,
            user_inventory=user_cards,
            allocations=allocations,
            ai_analysis=ai_analysis,
        )

        acquisitions = results.get("all_shopping_cards", [])
        export_content = DualTierUpgradeEngine.generate_manabox_wishlist_export(acquisitions, format_type=format_type)

        safe_deck_name = re.sub(r"[^a-zA-Z0-9_-]", "_", entry.deck_name)
        filename = f"{safe_deck_name}_ManaBox_Wishlist.{ 'csv' if format_type == 'csv' else 'txt' }"

        from flask import Response
        mimetype = "text/csv" if format_type == "csv" else "text/plain"
        return Response(
            export_content,
            mimetype=mimetype,
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    # =========================================================================
    # Playtest Arena & Multiplayer Commander Routes
    # =========================================================================

    @app.route("/commander/playtest")
    @app.route("/commander/playtest/<int:session_id>")
    @login_required
    def commander_playtest_page(session_id=None):
        """Dedicated full-screen Commander Playtest Arena."""
        user = get_current_user()
        active_session = None
        if session_id:
            active_session = CommanderPlaytestSession.query.options(
                db.undefer_group("pt_state"),
                db.undefer_group("pt_checkpoints"),
            ).filter_by(id=session_id, user_id=user.id).first()
            if not active_session:
                flash("Requested playtest session was not found.", "warning")
                return redirect(url_for("commander_playtest_page"))

        saved_sessions = (
            CommanderPlaytestSession.query.options(db.undefer_group("pt_checkpoints"))
            .filter_by(user_id=user.id)
            .order_by(CommanderPlaytestSession.updated_at.desc())
            .limit(20)
            .all()
        )
        user_decks = _query_user_recent_decks(user)
        deck_dicts, _ = _compute_fleet_stats(user_decks, user_id=user.id if user else None)

        log_activity("PAGE_VIEW", details=f"Accessed Playtest Arena (Session: {session_id or 'Lobby'})", user=user)

        return render_template(
            "playtest.html",
            active_session=active_session.to_dict() if active_session else None,
            saved_sessions=[s.to_dict(include_state=False) for s in saved_sessions],
            decks=deck_dicts,
            preselect_deck_id=request.args.get("deck_id", type=int),
            active_tab="deck_analyzer",
        )

    @app.route("/api/playtest", methods=["POST"])
    @login_required
    def api_playtest_create():
        """Creates a new Commander playtest session from 1 to 4 uploaded decks."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        deck_ids = data.get("deck_ids") or []

        single_deck = data.get("deck_id")
        if single_deck and not deck_ids:
            deck_ids = [int(single_deck)]

        if not deck_ids:
            return jsonify({"error": "At least one deck ID is required."}), 400

        try:
            deck_ids = [int(d) for d in deck_ids]
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid deck ID list."}), 400

        title = data.get("title")
        settings = data.get("settings") or {}

        try:
            built = PlaytestEngine.build_session(
                user_id=user.id,
                deck_ids=deck_ids,
                title=title,
                settings=settings,
            )
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            logger.exception("Error building playtest session")
            return jsonify({"error": f"Failed to build session: {str(e)}"}), 500

        session_entry = CommanderPlaytestSession(
            user_id=user.id,
            title=built["title"],
            deck_ids=json.dumps(built["deck_ids"]),
            num_players=built["num_players"],
            status="active",
            state_json=json.dumps(built["state"]),
            state_version=1,
            turn_number=1,
        )
        db.session.add(session_entry)
        db.session.commit()

        log_activity("PLAYTEST_CREATE", details=f"Created Playtest Session {session_entry.id} ({built['title']})", user=user)

        return jsonify({
            "success": True,
            "session": session_entry.to_dict(),
        }), 201

    @app.route("/api/playtest/<int:session_id>", methods=["GET"])
    @login_required
    def api_playtest_get(session_id: int):
        """Fetches full state for a playtest session."""
        user = get_current_user()
        entry = CommanderPlaytestSession.query.options(
            db.undefer_group("pt_state"),
            db.undefer_group("pt_checkpoints"),
        ).filter_by(id=session_id, user_id=user.id).first()
        if not entry:
            return jsonify({"error": "Playtest session not found."}), 404

        return jsonify({
            "success": True,
            "session": entry.to_dict(),
        })

    @app.route("/api/playtest/<int:session_id>/state", methods=["PUT"])
    @login_required
    def api_playtest_save_state(session_id: int):
        """
        Saves updated game state snapshot with optimistic concurrency check.
        Returns 409 if base_version does not match current state_version.
        """
        user = get_current_user()
        entry = CommanderPlaytestSession.query.filter_by(id=session_id, user_id=user.id).first()
        if not entry:
            return jsonify({"error": "Playtest session not found."}), 404

        data = request.get_json(silent=True) or {}
        new_state = data.get("state")
        base_version = data.get("base_version")

        if new_state is None:
            return jsonify({"error": "Missing 'state' in payload."}), 400

        if base_version is not None and int(base_version) != entry.state_version:
            return jsonify({
                "error": "Conflict: Session was updated elsewhere.",
                "conflict": True,
                "current_version": entry.state_version,
                "session": entry.to_dict(),
            }), 409

        is_valid, err_msg = PlaytestEngine.validate_state(new_state)
        if not is_valid:
            return jsonify({"error": f"Invalid state payload: {err_msg}"}), 400

        entry.state_json = json.dumps(new_state)
        entry.state_version += 1
        entry.turn_number = int(new_state.get("turn", entry.turn_number))
        entry.updated_at = utc_now()
        db.session.commit()

        return jsonify({
            "success": True,
            "state_version": entry.state_version,
            "updated_at": entry.updated_at.isoformat(),
        })

    @app.route("/api/playtest/<int:session_id>/checkpoints", methods=["POST"])
    @login_required
    def api_playtest_save_checkpoint(session_id: int):
        """Saves a named checkpoint snapshot (max 10)."""
        user = get_current_user()
        entry = CommanderPlaytestSession.query.options(
            db.undefer_group("pt_state"),
            db.undefer_group("pt_checkpoints"),
        ).filter_by(id=session_id, user_id=user.id).first()
        if not entry:
            return jsonify({"error": "Playtest session not found."}), 404

        data = request.get_json(silent=True) or {}
        name = (data.get("name") or "").strip() or f"Turn {entry.turn_number}"

        checkpoints = entry.get_checkpoints()
        if len(checkpoints) >= 10:
            checkpoints.pop(0)

        checkpoints.append({
            "name": name,
            "turn": entry.turn_number,
            "timestamp": utc_now().isoformat(),
            "state": entry.get_state(),
        })

        entry.checkpoints_json = json.dumps(checkpoints)
        entry.updated_at = utc_now()
        db.session.commit()

        return jsonify({
            "success": True,
            "checkpoints": checkpoints,
        })

    @app.route("/api/playtest/<int:session_id>/restart", methods=["POST"])
    @login_required
    def api_playtest_restart(session_id: int):
        """Restarts the session with the same decks (Run It Back)."""
        user = get_current_user()
        entry = CommanderPlaytestSession.query.options(
            db.undefer_group("pt_state"),
            db.undefer_group("pt_checkpoints"),
        ).filter_by(id=session_id, user_id=user.id).first()
        if not entry:
            return jsonify({"error": "Playtest session not found."}), 404

        try:
            restarted = PlaytestEngine.restart_session(entry)
            log_activity("PLAYTEST_RESTART", details=f"Restarted Playtest Session {entry.id}", user=user)
            return jsonify({
                "success": True,
                "session": restarted,
            })
        except Exception as e:
            logger.exception("Error restarting playtest session")
            return jsonify({"error": str(e)}), 500

    @app.route("/api/playtest/<int:session_id>/finish", methods=["POST"])
    @login_required
    def api_playtest_finish(session_id: int):
        """Marks playtest session as completed/finished."""
        user = get_current_user()
        entry = CommanderPlaytestSession.query.filter_by(id=session_id, user_id=user.id).first()
        if not entry:
            return jsonify({"error": "Playtest session not found."}), 404

        entry.status = "finished"
        entry.updated_at = utc_now()
        db.session.commit()

        log_activity("PLAYTEST_FINISH", details=f"Finished Playtest Session {entry.id}", user=user)

        return jsonify({
            "success": True,
            "session": entry.to_dict(),
        })

    @app.route("/api/playtest/<int:session_id>", methods=["DELETE"])
    @login_required
    def api_playtest_delete(session_id: int):
        """Deletes a playtest session."""
        user = get_current_user()
        entry = CommanderPlaytestSession.query.filter_by(id=session_id, user_id=user.id).first()
        if not entry:
            return jsonify({"error": "Playtest session not found."}), 404

        db.session.delete(entry)
        db.session.commit()

        log_activity("PLAYTEST_DELETE", details=f"Deleted Playtest Session {session_id}", user=user)

        return jsonify({
            "success": True,
            "message": "Playtest session deleted successfully.",
        })

    @app.route("/api/playtest/sessions", methods=["GET"])
    @login_required
    def api_playtest_list_sessions():
        """Lists playtest sessions for the active user."""
        user = get_current_user()
        sessions = (
            CommanderPlaytestSession.query.options(db.undefer_group("pt_checkpoints"))
            .filter_by(user_id=user.id)
            .order_by(CommanderPlaytestSession.updated_at.desc())
            .all()
        )
        return jsonify({
            "success": True,
            "sessions": [s.to_dict(include_state=False) for s in sessions],
        })

    # =========================================================================
    # GEMINI MOBILE APP & CLOUD RUN MODEL CONTEXT PROTOCOL (MCP) ENDPOINTS
    # =========================================================================
    import queue as _queue
    import uuid as _uuid
    from chimera_mcp import (
        MCP_SERVER_NAME,
        MCP_SERVER_VERSION,
        MCP_TOOLS,
        execute_mcp_tool,
        handle_mcp_payload,
        resolve_mcp_user,
    )

    _mcp_sse_queues: dict[str, _queue.Queue] = {}

    def _add_mcp_cors_headers(resp):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, Authorization, X-API-Key, Accept, Mcp-Session-Id, MCP-Protocol-Version, Last-Event-ID"
        )
        resp.headers["Access-Control-Expose-Headers"] = "Mcp-Session-Id, MCP-Protocol-Version"
        resp.headers["Cache-Control"] = "no-store, no-cache, no-transform"
        return resp

    def _extract_mcp_token() -> str:
        auth_header = request.headers.get("Authorization", "").strip()
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        api_key_header = request.headers.get("X-API-Key", "").strip()
        if api_key_header:
            return api_key_header
        token_arg = (request.args.get("token") or request.args.get("api_key") or "").strip()
        if token_arg:
            return token_arg
        return ""

    def _authenticate_mcp_request():
        token = _extract_mcp_token()
        user = resolve_mcp_user(
            token=token,
            config_api_key=app.config.get("CHIMERA_API_KEY", ""),
            admin_email=app.config.get("ADMIN_EMAIL", ""),
        )
        return user, token

    def _get_external_base_url() -> str:
        configured = app.config.get("APP_BASE_URL", "").strip().rstrip("/")
        if configured:
            return configured
        host_url = request.host_url.rstrip("/")
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").lower()
        if forwarded_proto == "https" or ".run.app" in host_url:
            host_url = host_url.replace("http://", "https://", 1)
        return host_url

    @app.route("/mcp", methods=["GET", "POST", "DELETE", "OPTIONS"])
    def mcp_endpoint():
        """
        Primary Cloud Run Model Context Protocol (MCP) Streamable HTTP (2025-03-26) endpoint
        for Google Gemini Connected Apps.
        - POST /mcp: Stateless Streamable HTTP JSON-RPC 2.0 request/response.
        - GET /mcp: Returns 405 Method Not Allowed per MCP 2025-03-26 spec for stateless servers
          so Google Gemini's proxy does not hang waiting on an infinite SSE stream.
        - DELETE /mcp: Returns 200 OK for session cleanup.
        """
        if request.method == "OPTIONS":
            return _add_mcp_cors_headers(app.make_response(("", 204)))

        if request.method == "DELETE":
            return _add_mcp_cors_headers(app.make_response(("", 200)))

        if not app.config.get("MCP_ENABLED", True):
            return _add_mcp_cors_headers(jsonify({"error": "MCP server is disabled."})), 403

        if request.method == "GET":
            if request.args.get("format") == "json":
                user, _ = _authenticate_mcp_request()
                if not user:
                    return _add_mcp_cors_headers(jsonify({"error": "Unauthorized"})), 401
                return _add_mcp_cors_headers(
                    jsonify({
                        "name": MCP_SERVER_NAME,
                        "version": MCP_SERVER_VERSION,
                        "status": "online",
                        "transport": "streamable-http",
                        "user": user.email,
                        "tools_count": len(MCP_TOOLS),
                    })
                )
            # Per MCP 2025-03-26 Streamable HTTP specification:
            # Stateless servers that do not offer a standalone GET SSE stream MUST return 405 Method Not Allowed
            # so the client (e.g. Google Gemini Connected Apps) proceeds immediately instead of hanging.
            resp_405 = app.make_response(("", 405))
            resp_405.headers["Allow"] = "POST, DELETE, OPTIONS"
            return _add_mcp_cors_headers(resp_405)

        user, token = _authenticate_mcp_request()
        if not user:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32001,
                    "message": "Unauthorized: valid API token required via Authorization Bearer header, X-API-Key header, or ?token= query parameter.",
                },
            }
            return _add_mcp_cors_headers(jsonify(err)), 401

        payload = request.get_json(silent=True)
        if payload is None:
            return _add_mcp_cors_headers(
                jsonify({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error: invalid JSON payload."},
                })
            ), 400

        resp_body, status_code = handle_mcp_payload(payload, user)
        if resp_body is None:
            return _add_mcp_cors_headers(app.make_response(("", status_code)))
        resp = jsonify(resp_body)
        resp.status_code = status_code
        return _add_mcp_cors_headers(resp)

    @app.route("/mcp/sse", methods=["GET", "OPTIONS"])
    def mcp_sse_endpoint():
        """Legacy 2024-11-05 Server-Sent Events (SSE) MCP transport endpoint."""
        if request.method == "OPTIONS":
            return _add_mcp_cors_headers(app.make_response(("", 204)))

        user, token = _authenticate_mcp_request()
        if not user:
            return _add_mcp_cors_headers(jsonify({"error": "Unauthorized"})), 401

        session_id = _uuid.uuid4().hex
        msg_queue: _queue.Queue = _queue.Queue()
        _mcp_sse_queues[session_id] = msg_queue
        single_event = request.args.get("single_event") in ("1", "true", "yes")
        messages_path = f"/mcp/messages?session_id={session_id}&token={token}"

        def _generate_sse():
            try:
                yield f"event: endpoint\ndata: {messages_path}\n\n"
                if single_event:
                    return
                while True:
                    try:
                        msg = msg_queue.get(timeout=15)
                        if msg is None:
                            break
                        yield f"event: message\ndata: {json.dumps(msg)}\n\n"
                    except _queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                _mcp_sse_queues.pop(session_id, None)

        sse_resp = app.response_class(_generate_sse(), mimetype="text/event-stream")
        sse_resp.headers["Cache-Control"] = "no-cache, no-transform"
        sse_resp.headers["X-Accel-Buffering"] = "no"
        return _add_mcp_cors_headers(sse_resp)

    @app.route("/mcp/messages", methods=["POST", "OPTIONS"])
    def mcp_messages_endpoint():
        """Receives JSON-RPC 2.0 messages for active SSE MCP sessions."""
        if request.method == "OPTIONS":
            return _add_mcp_cors_headers(app.make_response(("", 204)))

        user, _ = _authenticate_mcp_request()
        if not user:
            return _add_mcp_cors_headers(
                jsonify({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32001, "message": "Unauthorized"},
                })
            ), 401

        payload = request.get_json(silent=True)
        if payload is None:
            return _add_mcp_cors_headers(
                jsonify({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                })
            ), 400

        session_id = (request.args.get("session_id") or "").strip()
        resp_body, status_code = handle_mcp_payload(payload, user)
        if session_id and session_id in _mcp_sse_queues and resp_body is not None:
            _mcp_sse_queues[session_id].put(resp_body)

        if resp_body is None:
            return _add_mcp_cors_headers(app.make_response(("", 202)))
        resp = jsonify(resp_body)
        resp.status_code = status_code
        return _add_mcp_cors_headers(resp)

    @app.route("/mcp/schema", methods=["GET"])
    def mcp_schema_endpoint():
        """Returns the public MCP tool definitions and server metadata."""
        return _add_mcp_cors_headers(
            jsonify({
                "server": MCP_SERVER_NAME,
                "version": MCP_SERVER_VERSION,
                "tools": MCP_TOOLS,
            })
        )

    @app.route("/gemini-hub")
    @login_required
    def gemini_hub_page():
        """Renders the Gemini Mobile App & Cloud Run MCP Integration Hub."""
        user = get_current_user(attached=True)
        if not user.api_token:
            user.ensure_api_token()
            db.session.commit()
            _invalidate_user_cache(user.id)

        base_url = _get_external_base_url()
        mcp_url = f"{base_url}/mcp?token={user.api_token}"
        mcp_clean_url = f"{base_url}/mcp"

        return render_template(
            "gemini_hub.html",
            current_user=user,
            active_tab="gemini_hub",
            api_token=user.api_token,
            mcp_url=mcp_url,
            mcp_clean_url=mcp_clean_url,
            base_url=base_url,
            mcp_tools=MCP_TOOLS,
        )

    @app.route("/api/user/regenerate-token", methods=["POST"])
    @login_required
    def api_regenerate_user_token():
        """Regenerates the authenticated user's MCP API token."""
        user = get_current_user(attached=True)
        new_token = user.regenerate_api_token()
        db.session.commit()
        _invalidate_user_cache(user.id)
        log_activity("MCP_TOKEN_REGENERATED", details="Regenerated Gemini Mobile MCP API token", user=user)
        base_url = _get_external_base_url()
        return jsonify({
            "success": True,
            "api_token": new_token,
            "mcp_url": f"{base_url}/mcp?token={new_token}",
        })

    @app.route("/api/mcp/test-tool", methods=["POST"])
    @login_required
    def api_mcp_test_tool():
        """Allows testing any Chimera MCP tool directly from the Gemini Hub web UI."""
        user = get_current_user()
        data = request.get_json(silent=True) or {}
        tool_name = (data.get("tool_name") or "").strip()
        arguments = data.get("arguments") or {}
        if not tool_name:
            return jsonify({"error": "tool_name is required."}), 400
        result = execute_mcp_tool(user, tool_name, arguments)
        log_activity("MCP_TOOL_TEST", details=f"Tested MCP tool: {tool_name}", user=user)
        return jsonify({
            "success": not result.get("isError", False),
            "tool_name": tool_name,
            "result": result,
        })


    app._attach_ownership_and_allocations = _attach_ownership_and_allocations
    app._compute_fleet_stats = _compute_fleet_stats
    app._invalidate_user_cache = _invalidate_user_cache
    app._user_auth_cache = _user_auth_cache

    if not app.config.get("TESTING") and app.config.get("AUTO_RESUME_ENRICHMENT_ON_BOOT", False):
        try:
            def _auto_resume():
                with app.app_context():
                    inventory_manager.resume_pending_enrichment()
            threading.Thread(target=_auto_resume, daemon=True).start()
        except Exception as resume_err:
            logger.warning(f"Could not spawn auto-resume enrichment thread: {resume_err}")

    return app


_default_app = None
_default_app_lock = threading.Lock()


def _get_default_app():
    global _default_app
    if _default_app is None:
        with _default_app_lock:
            if _default_app is None:
                _default_app = create_app()
    return _default_app


def __getattr__(name: str):
    """PEP 562 lazy attribute access so importing `create_app` never triggers eager DB/thread boot."""
    if name == "app":
        return _get_default_app()
    if name in ("_attach_ownership_and_allocations", "_compute_fleet_stats"):
        return getattr(_get_default_app(), name, None)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    import webbrowser

    port = int(os.getenv("PORT", 5050))
    debug = os.getenv("FLASK_DEBUG", "0").strip().lower() in ("1", "true", "yes")
    host = os.getenv("HOST", "127.0.0.1" if debug else "0.0.0.0")
    url = f"http://localhost:{port}"
    app = _get_default_app()

    def _open_browser():
        time.sleep(1.2)
        try:
            webbrowser.open(url)
        except Exception:
            pass

    # When Flask debug reloader is active, Werkzeug spawns a child process with WERKZEUG_RUN_MAIN="true".
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        threading.Thread(target=_open_browser, daemon=True).start()

    print(f"Starting Chimaera on {url} (debug={debug}, host={host})")
    app.run(host=host, port=port, debug=debug, threaded=True, use_reloader=debug)
