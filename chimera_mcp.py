"""
Chimera Model Context Protocol (MCP) Server Engine.

Provides stateless Streamable HTTP, Server-Sent Events (SSE), and stdio MCP support
so Google Gemini Mobile App (via Gemini Connected Apps), Custom Gems, and Antigravity
skills can query and interact with the Chimera PostgreSQL / SQLite database on Google Cloud Run.
"""

import json
import logging
import re
import statistics
import sys
from datetime import datetime, timezone
from typing import Any

from card_utils import (
    card_names_match,
    get_card_match_keys,
    normalize_card_name,
    strip_accents,
)
from models import (
    CardAddAnalysis,
    DeckAnalysis,
    MicrocenterItem,
    SavedTcgSeller,
    SecretLairAnalysis,
    SystemSetting,
    User,
    UserInventoryCard,
    VendorPrice,
    WatchlistItem,
    db,
    utc_now,
)

logger = logging.getLogger(__name__)

MCP_SERVER_NAME = "chimera-mtg-mcp"
MCP_SERVER_VERSION = "1.0.0"
SUPPORTED_PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05", "2024-10-07"]
DEFAULT_PROTOCOL_VERSION = "2025-03-26"


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_inventory_summary",
        "description": (
            "Returns a comprehensive summary of the user's Magic: The Gathering card collection "
            "stored in Chimera, including total card count, unique printings, total USD market value, "
            "foil vs non-foil breakdown, binder distribution, color identity breakdown, and top valuable cards."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "top_n": {
                    "type": "integer",
                    "description": "Number of highest-value cards to include in the summary (default 15, max 50).",
                    "default": 15,
                }
            },
            "required": [],
        },
    },
    {
        "name": "check_inventory_cards",
        "description": (
            "Quickly checks whether a single card or multiple Magic: The Gathering cards are present in the user's "
            "inventory collection. Accepts a list of card names, an array of card objects, a single card name, or a "
            "raw decklist string. Returns which cards are owned, total quantities owned, foil/non-foil availability, "
            "binder locations, USD market valuations, and which cards are missing from the collection."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of card names to check in inventory (e.g. ['Rhystic Study', 'Sol Ring', 'Cyclonic Rift']).",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names to check.",
                },
                "card_name": {
                    "type": "string",
                    "description": "A single card name to check (e.g. 'Rhystic Study').",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist or multi-line text containing card names (e.g. '1 Sol Ring\\n2 Rhystic Study').",
                },
                "query": {
                    "type": "string",
                    "description": "Optional search string or comma-separated list of card names.",
                },
                "binder_name": {
                    "type": "string",
                    "description": "Optional binder/folder filter to restrict ownership verification to a specific binder.",
                },
                "include_details": {
                    "type": "boolean",
                    "description": "Whether to include full itemized printing records (set, condition, foil, binder, price) for each matched card. Defaults to true.",
                    "default": True,
                },
                "match_mode": {
                    "type": "string",
                    "enum": ["smart", "exact"],
                    "description": "Matching algorithm: 'smart' (default, handles accents, DFC split cards, and punctuation) or 'exact'.",
                    "default": "smart",
                },
            },
            "required": [],
        },
    },
    {
        "name": "search_inventory",
        "description": (
            "Searches the user's Magic: The Gathering card collection/inventory by card name, "
            "set code, condition, foil finish, binder name, type line, oracle text, or color identity."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Card name or partial name to search for (e.g. 'Rhystic Study', 'Sol Ring', 'Dragon').",
                },
                "set_code": {
                    "type": "string",
                    "description": "Optional set code filter (e.g. 'CMM', 'MH3', 'LTR').",
                },
                "foil": {
                    "type": "string",
                    "description": "Optional finish filter: 'normal', 'foil', or 'etched'.",
                },
                "condition": {
                    "type": "string",
                    "description": "Optional condition filter (e.g. 'Near Mint', 'NM', 'LP').",
                },
                "binder_name": {
                    "type": "string",
                    "description": "Optional binder/folder name filter.",
                },
                "type_line": {
                    "type": "string",
                    "description": "Optional card type filter (e.g. 'Creature', 'Artifact', 'Land', 'Instant').",
                },
                "color_identity": {
                    "type": "string",
                    "description": "Optional color identity filter (e.g. 'U', 'B', 'W,U').",
                },
                "min_price": {
                    "type": "number",
                    "description": "Optional minimum USD price per card.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matching inventory entries to return (default 25, max 100).",
                    "default": 25,
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_watchlist",
        "description": (
            "Retrieves the user's monitored MTG watchlist cards, including target acquisition prices, "
            "baseline market price, statistical vendor median price, live vendor prices (TCGplayer, "
            "Mighty Meeple, eBay), deal statuses, inventory ownership, and portfolio summary statistics. "
            "Supports flexible filtering by card name(s), decklist text, tags, card types, colors, "
            "finish, inventory binder presence, stock status, and price bounds, as well as customizable sorting and grouping."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional card name filter.",
                },
                "cards": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of card names to filter on the watchlist.",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names to filter.",
                },
                "card_name": {
                    "type": "string",
                    "description": "Single card name to filter on the watchlist.",
                },
                "text": {
                    "type": "string",
                    "description": "Optional decklist or multi-line text to filter watchlist items.",
                },
                "tag": {
                    "type": "string",
                    "description": "Optional watchlist tag filter.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of tags to filter (returns cards matching any specified tag).",
                },
                "untagged_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards without a tag.",
                    "default": False,
                },
                "deals_only": {
                    "type": "boolean",
                    "description": "If true, only returns watchlist cards currently at or below their target price.",
                    "default": False,
                },
                "in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards with at least one vendor currently in stock.",
                    "default": False,
                },
                "mm_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at Mighty Meeple.",
                    "default": False,
                },
                "ck_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at Card Kingdom.",
                    "default": False,
                },
                "scg_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at Star City Games.",
                    "default": False,
                },
                "csi_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at CoolStuffInc.",
                    "default": False,
                },
                "gsg_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at Get Some Game.",
                    "default": False,
                },
                "tof_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at Twist of Fate Games.",
                    "default": False,
                },
                "mp_in_stock_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards currently in stock at ManaPool.",
                    "default": False,
                },
                "scarce_only": {
                    "type": "boolean",
                    "description": "If true, only returns cards with scarce store supply (1 tracked store in stock).",
                    "default": False,
                },
                "in_binder": {
                    "type": "boolean",
                    "description": "Optional filter for inventory presence: true = only cards user already owns in inventory; false = only unowned watchlist cards.",
                },
                "color": {
                    "type": "string",
                    "description": "Optional color identity or binder color bucket filter: 'W', 'U', 'B', 'R', 'G', 'Multicolor', 'Colorless', or 'Land'.",
                },
                "card_type": {
                    "type": "string",
                    "description": "Optional primary card type filter: 'Creature', 'Instant', 'Sorcery', 'Artifact', 'Enchantment', 'Planeswalker', 'Land', etc.",
                },
                "finish": {
                    "type": "string",
                    "description": "Optional card finish filter: 'nonfoil', 'foil', or 'etched'.",
                },
                "min_price": {
                    "type": "number",
                    "description": "Optional minimum card price threshold (evaluates median_price or lowest_price).",
                },
                "max_price": {
                    "type": "number",
                    "description": "Optional maximum card price threshold (evaluates median_price or lowest_price).",
                },
                "sort_by": {
                    "type": "string",
                    "enum": [
                        "name_asc",
                        "name_desc",
                        "median_price_desc",
                        "median_price_asc",
                        "market_price_desc",
                        "market_price_asc",
                        "lowest_price_asc",
                        "lowest_price_desc",
                        "target_price_desc",
                        "target_price_asc",
                        "savings_pct_desc",
                        "cmc_asc",
                        "cmc_desc"
                    ],
                    "description": "Order of returned watchlist items. Defaults to 'name_asc'.",
                    "default": "name_asc",
                },
                "group_by": {
                    "type": "string",
                    "enum": ["none", "tag", "color", "type", "price_rating", "finish"],
                    "description": "Optional field to group items by in the response ('tag', 'color', 'type', 'price_rating', 'finish'). Defaults to 'none'.",
                    "default": "none",
                },
                "status": {
                    "type": "string",
                    "enum": ["active", "inactive", "all"],
                    "description": "Filter by watchlist item status: 'active' (default), 'inactive' (removed/acquired history), or 'all'.",
                    "default": "active",
                },
                "include_inactive": {
                    "type": "boolean",
                    "description": "If true, includes inactive (removed/acquired) watchlist items alongside active ones (equivalent to status='all'). Defaults to false.",
                    "default": False,
                },
                "include_vendor_details": {
                    "type": "boolean",
                    "description": "Whether to include full itemized vendor price history objects in each card record. Defaults to true.",
                    "default": True,
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of watchlist items to return (default 500, max 1000).",
                    "default": 500,
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_active_deals",
        "description": (
            "Retrieves all currently active MTG deals across single-card watchlists (TCGplayer, Mighty Meeple, eBay), "
            "MicroCenter local store inventory, and Best Buy retail stock."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Optional source filter: 'all', 'singles', or 'microcenter'.",
                    "default": "all",
                }
            },
            "required": [],
        },
    },
    {
        "name": "get_deck_analyses",
        "description": (
            "Lists the user's saved Commander decks and Gemini tactical deck analyses, or retrieves "
            "detailed analysis, card ratings, mana curve stats, weaknesses, tactics, and upgrade "
            "recommendations for a single deck or multiple decks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "deck_id": {
                    "type": "integer",
                    "description": "Optional specific DeckAnalysis ID to inspect in full detail.",
                },
                "deck_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Optional list of DeckAnalysis IDs to inspect in batch.",
                },
                "query": {
                    "type": "string",
                    "description": "Optional deck name or commander name to search for (e.g. 'Ur-Dragon', 'Sauron').",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of deck or commander names to search/retrieve in batch.",
                },
                "include_cards": {
                    "type": "boolean",
                    "description": "If true when inspecting decks, includes the full parsed card list (defaults to True).",
                    "default": True,
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_deck_cards",
        "description": (
            "Returns cards in one or multiple Commander decks, including quantities, type lines, mana costs, "
            "CMC, USD prices, and color identity. Cards are returned grouped by category (Commander, "
            "Creatures, Instants, Sorceries, Artifacts, Enchantments, Planeswalkers, Lands) and as "
            "clean formatted text decklists."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Name of the deck or commander to retrieve (e.g. 'Ur-Dragon', 'Sauron'). Leave blank to get the user's latest deck.",
                },
                "queries": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of deck names or commanders to retrieve in batch.",
                },
                "deck_id": {
                    "type": "integer",
                    "description": "Optional specific DeckAnalysis ID.",
                },
                "deck_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Optional list of DeckAnalysis IDs to retrieve in batch.",
                },
                "group_by_type": {
                    "type": "boolean",
                    "description": "Whether to group cards by category (Commander, Creatures, Instants, Sorceries, Artifacts, Enchantments, Planeswalkers, Lands). Defaults to True.",
                    "default": True,
                },
            },
            "required": [],
        },
    },
    {
        "name": "search_card_prices",
        "description": (
            "Looks up live Scryfall market pricing and oracle metadata for one or multiple Magic: The Gathering cards, "
            "and cross-references whether the user already owns copies in inventory or tracks them on their watchlist. "
            "Accepts a single card name, an array of card names, a decklist text, or CSV content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cards": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object"}
                        ]
                    },
                    "description": "List of card names (e.g. ['Rhystic Study', 'Sol Ring']) or card objects to price in batch.",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names to look up.",
                },
                "card_name": {
                    "type": "string",
                    "description": "Exact or partial Magic: The Gathering card name (or semicolon-separated card names) to look up.",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist or multi-line text containing card names to price in batch.",
                },
                "csv_content": {
                    "type": "string",
                    "description": "Optional CSV content containing card names to price in batch.",
                },
                "set_code": {
                    "type": "string",
                    "description": "Optional 3-4 letter set code (e.g. 'MH3', 'LTR').",
                },
            },
            "required": [],
        },
    },
    {
        "name": "add_to_watchlist",
        "description": (
            "Adds one or multiple Magic: The Gathering cards to the user's Chimera surveillance watchlist "
            "with optional target buy prices, set codes, finishes, and tags. Accepts a list of card names, "
            "an array of card objects, raw decklist text, ManaBox CSV content, or a single card name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cards": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object"}
                        ]
                    },
                    "description": "List of card names (e.g. ['Smothering Tithe', 'Rhystic Study']) or objects with per-card settings (card_name, target_price, set_code, finish, tag).",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names to add to the watchlist.",
                },
                "card_name": {
                    "type": "string",
                    "description": "A single card name, or semicolon-separated card list (e.g. 'Smothering Tithe' or 'Smothering Tithe; Esper Sentinel').",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist or multi-line text containing card names to add.",
                },
                "csv_content": {
                    "type": "string",
                    "description": "Optional CSV spreadsheet content containing cards to add to the watchlist.",
                },
                "target_price": {
                    "type": "number",
                    "description": "Target USD acquisition price threshold for deal alerts. Applied to all added cards that do not specify an individual target price.",
                },
                "target_strategy": {
                    "type": "string",
                    "enum": ["none", "good_deal", "great_deal"],
                    "description": "Optional automatic target price strategy: 'good_deal' (10% discount off market) or 'great_deal' (20% discount off market).",
                },
                "set_code": {
                    "type": "string",
                    "description": "Optional set code (leave empty or 'ANY' to monitor lowest price across all sets).",
                },
                "finish": {
                    "type": "string",
                    "description": "Card finish: 'nonfoil', 'foil', or 'etched' (default 'nonfoil').",
                    "default": "nonfoil",
                },
                "tag": {
                    "type": "string",
                    "description": "Optional category tag (e.g. 'Staples', 'Ur-Dragon Upgrades'). Applied to all added cards that do not specify a tag.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "modify_watchlist",
        "description": (
            "Modifies one or multiple existing cards on the user's Chimera surveillance watchlist without creating duplicates. "
            "Supports adding/setting, renaming, and removing/clearing category tags (by card names, per-card objects, watchlist IDs, "
            "'filter_tag', 'untagged_only', or 'remove_tag'/'remove_tags'), as well as updating target prices, printing scope "
            "('set_code', 'collector_number', 'is_any_version'), finish, and vendor stock alert flags."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Optional list of WatchlistItem IDs to modify.",
                },
                "card_id": {
                    "type": "integer",
                    "description": "Optional single WatchlistItem ID to modify.",
                },
                "cards": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object"}
                        ]
                    },
                    "description": "List of card names (e.g. ['The One Ring', 'Mana Drain']) or per-card objects with {card_name/name/id, tag, add_tag, remove_tag, clear_tag, target_price, set_code, finish, ...}.",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of existing watchlist card names to modify.",
                },
                "card_name": {
                    "type": "string",
                    "description": "Single watchlist card name or semicolon-separated list (e.g. 'The One Ring; Mana Drain').",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist or multi-line text containing watchlist card names to modify.",
                },
                "filter_tag": {
                    "type": "string",
                    "description": "Optional existing tag filter (case-insensitive) to select or narrow watchlist items to modify (e.g. for renaming a tag).",
                },
                "untagged_only": {
                    "type": "boolean",
                    "description": "If true, selects or narrows to watchlist items that currently have no tag.",
                    "default": False,
                },
                "filter_set_code": {
                    "type": "string",
                    "description": "Optional set code filter to narrow which existing watchlist items are modified (or 'ANY').",
                },
                "filter_finish": {
                    "type": "string",
                    "enum": ["any", "nonfoil", "foil", "etched"],
                    "description": "Optional finish filter to narrow which existing watchlist items are modified.",
                },
                "action": {
                    "type": "string",
                    "enum": ["update", "add_tag", "set_tag", "remove_tag", "clear_tag", "rename_tag"],
                    "description": "Optional operation mode: 'update' (default), 'add_tag'/'set_tag', 'remove_tag', 'clear_tag', or 'rename_tag' (requires 'filter_tag' and 'tag'/'add_tag').",
                    "default": "update",
                },
                "tag": {
                    "type": "string",
                    "description": "Tag to assign to matched watchlist items (max 100 chars). Pass an empty string '' to remove/clear the tag.",
                },
                "add_tag": {
                    "type": "string",
                    "description": "Alias for setting/adding 'tag' on matched watchlist items.",
                },
                "remove_tag": {
                    "type": "string",
                    "description": "Specific tag name to remove from matched items (or from all watchlist items carrying that tag if no card selector is provided).",
                },
                "remove_tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of tag names to remove from matched items (or across all watchlist items carrying any of them if no card selector is provided).",
                },
                "clear_tag": {
                    "type": "boolean",
                    "description": "If true, unconditionally clears the tag on all matched watchlist items.",
                    "default": False,
                },
                "target_price": {
                    "type": "number",
                    "description": "New target USD acquisition price threshold.",
                },
                "clear_target_price": {
                    "type": "boolean",
                    "description": "If true, clears the target price on matched watchlist items.",
                    "default": False,
                },
                "target_strategy": {
                    "type": "string",
                    "enum": ["none", "good_deal", "great_deal"],
                    "description": "Optional automatic target price strategy based on market price: 'good_deal' (10% off) or 'great_deal' (20% off).",
                },
                "set_code": {
                    "type": "string",
                    "description": "New set code (e.g. 'LTR'), or 'ANY'/'' to switch to Any Version.",
                },
                "collector_number": {
                    "type": "string",
                    "description": "New collector number for specific printing tracking.",
                },
                "is_any_version": {
                    "type": "boolean",
                    "description": "If true, switches matched items to track Any Version (clears set_code and collector_number).",
                },
                "finish": {
                    "type": "string",
                    "enum": ["any", "nonfoil", "foil", "etched"],
                    "description": "New finish to monitor: 'any', 'nonfoil', 'foil', or 'etched'.",
                },
                "notify_mm_stock": {
                    "type": "boolean",
                    "description": "Enable/disable Mighty Meeple stock notifications.",
                },
                "notify_ck_stock": {
                    "type": "boolean",
                    "description": "Enable/disable Card Kingdom stock notifications.",
                },
                "notify_scg_stock": {
                    "type": "boolean",
                    "description": "Enable/disable Star City Games stock notifications.",
                },
                "notify_csi_stock": {
                    "type": "boolean",
                    "description": "Enable/disable CoolStuffInc stock notifications.",
                },
                "notify_gsg_stock": {
                    "type": "boolean",
                    "description": "Enable/disable Get Some Game stock notifications.",
                },
                "notify_tof_stock": {
                    "type": "boolean",
                    "description": "Enable/disable Twist of Fate Games stock notifications.",
                },
                "notify_mp_stock": {
                    "type": "boolean",
                    "description": "Enable/disable ManaPool stock notifications.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "check_card_deck_fit",
        "description": (
            "Evaluates how one or multiple Magic: The Gathering cards fit across the user's saved Commander decks: "
            "checks color identity compatibility, whether each card is already in any deck, whether it appears "
            "in saved upgrade recommendations or Card Add / Secret Lair analyses, and whether the user owns copies. "
            "Accepts a single card name, a list of card names or objects, decklist text, or CSV content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cards": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object"}
                        ]
                    },
                    "description": "List of card names (e.g. ['Smothering Tithe', 'Rhystic Study']) or objects to evaluate across all saved decks.",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names to evaluate.",
                },
                "card_name": {
                    "type": "string",
                    "description": "Name of a card (or semicolon-separated list) to check across the user's Commander fleet.",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist or multi-line text containing card names to evaluate in batch.",
                },
                "csv_content": {
                    "type": "string",
                    "description": "Optional CSV content containing card names to evaluate in batch.",
                },
                "deck_id": {
                    "type": "integer",
                    "description": "Optional specific DeckAnalysis ID to restrict the evaluation to a single deck.",
                },
                "query": {
                    "type": "string",
                    "description": "Optional deck or commander name filter to restrict the evaluation.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "upload_inventory",
        "description": (
            "Bulk uploads or imports Magic: The Gathering cards into the user's collection inventory in Chimera. "
            "Accepts a list of card objects/names, raw decklist text, ManaBox CSV content, TCGplayer purchase order text, "
            "or a public Google Drive CSV share link. Defaults to 'merge' mode (adds/increments quantities to existing cards) "
            "and also supports 'replace' mode (clears existing inventory before importing)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cards": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object"}
                        ]
                    },
                    "description": "List of card names or objects with card fields (name, quantity, set_code, collector_number, foil, condition, binder_name, purchase_price).",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names to import.",
                },
                "card_name": {
                    "type": "string",
                    "description": "Single card name, or semicolon-delimited list of card names to import.",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist, multi-line card text, or TCGplayer purchase manifest text.",
                },
                "csv_content": {
                    "type": "string",
                    "description": "Raw ManaBox collection CSV export content.",
                },
                "gdrive_url": {
                    "type": "string",
                    "description": "Public Google Drive share URL or file ID to a ManaBox CSV export.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["merge", "replace"],
                    "description": "Import mode: 'merge' (default, adds quantities to existing inventory) or 'replace' (purges existing inventory first).",
                    "default": "merge",
                },
                "binder_name": {
                    "type": "string",
                    "description": "Default binder/folder name to assign to imported cards (e.g. 'Trade Binder', 'Commander Staples').",
                },
                "condition": {
                    "type": "string",
                    "description": "Default condition for imported cards (e.g. 'Near Mint', 'Lightly Played'). Defaults to 'Near Mint'.",
                    "default": "Near Mint",
                },
                "foil": {
                    "type": "string",
                    "description": "Default finish for imported cards: 'normal', 'foil', or 'etched'. Defaults to 'normal'.",
                    "default": "normal",
                },
            },
            "required": [],
        },
    },
    {
        "name": "upload_decks",
        "description": (
            "Bulk uploads or imports one or multiple Magic: The Gathering Commander decks into the user's Chimera Deck Vault. "
            "Accepts ManaBox, Moxfield, Archidekt, Scryfall, or MTGGoldfish URLs, an array of deck objects, raw decklist text, "
            "or CSV deck exports. Enriches all cards with Scryfall metadata and computes full tactical deck analysis metrics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of public deck URLs to import (ManaBox, Moxfield, Archidekt, Scryfall, MTGGoldfish).",
                },
                "url": {
                    "type": "string",
                    "description": "Single deck URL to import.",
                },
                "decks": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of deck objects containing {deck_name, commander, url, text, csv_content, cards, is_pauper}.",
                },
                "text": {
                    "type": "string",
                    "description": "Decklist or multi-line text for a deck to import.",
                },
                "csv_content": {
                    "type": "string",
                    "description": "CSV content of a deck export to import.",
                },
                "deck_name": {
                    "type": "string",
                    "description": "Optional name for the deck when importing from text/csv.",
                },
                "commander_name": {
                    "type": "string",
                    "description": "Optional commander name when importing from text/csv.",
                },
                "is_pauper": {
                    "type": "boolean",
                    "description": "Whether the deck is Pauper Commander (PDH). Defaults to auto-detect.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "reconcile_watchlist",
        "description": (
            "Bulk removes or reconciles cards from the user's surveillance watchlist that were purchased or acquired. "
            "Accepts a pasted TCGplayer order history manifest, a list of card names, raw text, or specific watchlist IDs. "
            "Optionally ingests acquired cards directly into the user's collection inventory (UserInventoryCard)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "TCGplayer purchase manifest text, decklist, or multi-line card text to reconcile against watchlist.",
                },
                "cards": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "object"}
                        ]
                    },
                    "description": "List of card names or card objects that were acquired to remove from the watchlist.",
                },
                "card_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Alias for 'cards' - list of card names acquired.",
                },
                "card_name": {
                    "type": "string",
                    "description": "Single card name or semicolon-separated list of card names to reconcile.",
                },
                "card_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Optional list of specific WatchlistItem IDs to de-register.",
                },
                "add_to_inventory": {
                    "type": "boolean",
                    "description": "If true, also adds/increments the acquired cards in the user's collection inventory. Defaults to false.",
                    "default": False,
                },
                "binder_name": {
                    "type": "string",
                    "description": "Binder location to assign when add_to_inventory is true (default 'Acquired').",
                    "default": "Acquired",
                },
                "condition": {
                    "type": "string",
                    "description": "Default card condition when adding to inventory (default 'Near Mint').",
                    "default": "Near Mint",
                },
            },
            "required": [],
        },
    },
    {
        "name": "manage_tcgplayer_orders",
        "description": (
            "Lists tracked TCGplayer orders (both in-transit 'ordered' and 'completed'), "
            "imports pasted TCGplayer order text, fetches recent TCGplayer order confirmation emails via Gmail IMAP "
            "(auto-removing matched cards from the watchlist), or marks an order complete "
            "to automatically move its cards from the 'Ordered' binder into the permanent collection binder."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "import", "complete", "fetch_gmail"],
                    "description": "Action to perform: 'list' (default), 'import' (parse pasted order text & remove from watchlist), 'complete' (mark order delivered), or 'fetch_gmail'.",
                    "default": "list",
                },
                "text": {
                    "type": "string",
                    "description": "Pasted TCGplayer order manifest text when action='import'.",
                },
                "order_id": {
                    "type": "integer",
                    "description": "Order ID to mark complete when action='complete'.",
                },
                "order_number": {
                    "type": "string",
                    "description": "Order number to mark complete when action='complete'.",
                },
                "binder_name": {
                    "type": "string",
                    "description": "Destination binder name when importing completed orders or marking an order complete (default 'Acquired').",
                    "default": "Acquired",
                },
                "inventory_mode": {
                    "type": "string",
                    "enum": ["ordered", "completed"],
                    "description": "Inventory status for imported orders: 'ordered' (default, held in 'Ordered' binder) or 'completed'.",
                    "default": "ordered",
                },
                "add_to_inventory": {
                    "type": "boolean",
                    "description": "Whether to add imported cards to inventory (default true).",
                    "default": True,
                },
                "days_back": {
                    "type": "integer",
                    "description": "Number of days back to search Gmail when action='fetch_gmail' (default 7).",
                    "default": 7,
                },
            },
            "required": [],
        },
    },
    {
        "name": "scan_sealed_retailers",
        "description": (
            "Runs an on-demand sweep of the user's watched sealed MTG products across TCGplayer, "
            "Card Kingdom, Star City Games, CoolStuffInc, and Shopify Global Catalog (Shop app), returning a ranked deal comparison "
            "with trusted offers and optional unverified storefronts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional substring filter to scan only matching sealed watchlist items (e.g. 'Wilds of Eldraine', 'Modern Horizons 3').",
                },
                "include_unverified": {
                    "type": "boolean",
                    "description": "If true, also includes best unverified Shopify storefront offers (still excluded from deal triggers). Defaults to False.",
                    "default": False,
                },
                "live": {
                    "type": "boolean",
                    "description": "If true (default), actively polls live retailer prices before returning; if false, returns the latest saved snapshot.",
                    "default": True,
                },
            },
            "required": [],
        },
    },
    {
        "name": "scan_tcgplayer_seller",
        "description": (
            "Scans a specific TCGplayer seller's MTG storefront (via store URL, 8-character sellerKey, or saved seller name) "
            "and defaults to surfacing watchlist hits, Commander deck upgrades, and Commander staples (with optional pure "
            "below-market singles and sealed products) while excluding cards already owned in inventory. "
            "If 'seller' is omitted, lists the user's saved favorite TCGplayer sellers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "seller": {
                    "type": "string",
                    "description": "TCGplayer store URL (?seller=...), feedback URL, 8-character sellerKey, or saved seller name. Omit to list saved sellers.",
                },
                "min_discount_pct": {
                    "type": "number",
                    "description": "Minimum discount percentage below TCGplayer market for pure value singles (default 10.0).",
                    "default": 10.0,
                },
                "min_market": {
                    "type": "number",
                    "description": "Minimum TCGplayer market price USD for full store scan & pure value singles (default 1.0).",
                    "default": 1.0,
                },
                "max_products": {
                    "type": "integer",
                    "description": "Maximum single-card products to scan from the storefront (default 10000, max 25000).",
                    "default": 10000,
                },
                "include_sealed": {
                    "type": "boolean",
                    "description": "Include watched or below-market sealed items from this seller (default false).",
                    "default": False,
                },
                "include_value": {
                    "type": "boolean",
                    "description": "Include pure below-market value singles from this seller (default false).",
                    "default": False,
                },
                "include_deck_upgrades": {
                    "type": "boolean",
                    "description": "Include cards matching cached Commander deck upgrade recommendations (default true).",
                    "default": True,
                },
                "include_commander_staples": {
                    "type": "boolean",
                    "description": "Include widely-played Commander staples (Sol Ring, Signets, Talismans, Counterspells, Ramp, Removal, Staple Lands) (default true).",
                    "default": True,
                },
                "creature_type": {
                    "type": "string",
                    "description": "Optional MTG creature type to scout (e.g. 'Elf', 'Dragon', 'Sliver').",
                },
                "exclude_owned": {
                    "type": "boolean",
                    "description": "Exclude already-owned cards from deck upgrades, creature type, and pure value picks (default true).",
                    "default": True,
                },
                "exclude_owned_all": {
                    "type": "boolean",
                    "description": "Strictly exclude already-owned cards from ALL buckets including Watchlist Hits and Commander Staples (default false).",
                    "default": False,
                },
                "save_seller": {
                    "type": "boolean",
                    "description": "Save this seller to the user's favorite TCGplayer sellers list (default false).",
                    "default": False,
                },
                "note": {
                    "type": "string",
                    "description": "Optional note to store when saving the seller (e.g. 'Black Friday recommendation').",
                },
                "limit_per_bucket": {
                    "type": "integer",
                    "description": "Maximum items returned per recommendation bucket (default 25, max 100).",
                    "default": 25,
                },
            },
            "required": [],
        },
    },
    {
        "name": "find_tcgplayer_combined_carts",
        "description": (
            "Finds TCGplayer sellers stocking BOTH wanted sealed products (watched sealed items or below-market sealed) "
            "AND the user's watchlist singles so orders can be consolidated into one cart with combined shipping."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_sealed": {
                    "type": "integer",
                    "description": "Minimum qualifying sealed products required from a seller (default 1).",
                    "default": 1,
                },
                "min_singles": {
                    "type": "integer",
                    "description": "Minimum qualifying watchlist singles required from a seller (default 1).",
                    "default": 1,
                },
                "price_tolerance_mode": {
                    "type": "string",
                    "enum": ["decent_10", "market_0", "great_minus_10", "target_only", "flex_20"],
                    "description": "Singles pricing threshold mode (default 'decent_10').",
                    "default": "decent_10",
                },
                "sealed_min_discount_pct": {
                    "type": "number",
                    "description": "Minimum % below market for non-watched sealed products (default 0.0).",
                    "default": 0.0,
                },
                "tag_filter": {
                    "type": "string",
                    "description": "Optional watchlist tag filter (default 'all').",
                    "default": "all",
                },
                "exclude_owned": {
                    "type": "boolean",
                    "description": "Exclude watchlist singles already owned in the user's binder/inventory (default false).",
                    "default": False,
                },
                "max_sellers": {
                    "type": "integer",
                    "description": "Maximum candidate sellers to inspect (default 20, max 40).",
                    "default": 20,
                },
            },
            "required": [],
        },
    },
    {
        "name": "optimize_tag_buyout",
        "description": (
            "Finds the lowest-landed-cost way to buy out all active singles under a chosen Watchlist tag "
            "across dedicated MTG retailers (Card Kingdom, Star City Games, CoolStuffInc, Mighty Meeple), "
            "multiple TCGplayer sellers + TCGplayer Direct, or a hybrid combo including shipping & free-shipping thresholds."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tag": {
                    "type": "string",
                    "description": "Watchlist tag name to buy out (or '__untagged__' for untagged cards).",
                },
                "include_dedicated_sites": {
                    "type": "boolean",
                    "description": "Include dedicated MTG stores (Card Kingdom, SCG, CSI, Mighty Meeple). Default true.",
                    "default": True,
                },
                "include_tcgplayer": {
                    "type": "boolean",
                    "description": "Include live TCGplayer marketplace sellers. Default true.",
                    "default": True,
                },
                "include_tcg_direct": {
                    "type": "boolean",
                    "description": "Include virtual TCGplayer Direct pool. Default true.",
                    "default": True,
                },
                "shipping_overrides": {
                    "type": "object",
                    "description": "Optional per-store overrides mapping store name to {enabled, shipping, free_threshold}.",
                },
                "live_refresh_dedicated": {
                    "type": "boolean",
                    "description": "If true, queries dedicated stores live instead of using cached Watchlist prices (default false).",
                    "default": False,
                },
                "exclude_owned": {
                    "type": "boolean",
                    "description": "If true, skips cards already owned in inventory/binder (default false).",
                    "default": False,
                },
                "allow_mp": {
                    "type": "boolean",
                    "description": "Include Moderately Played condition listings on TCGplayer (default false).",
                    "default": False,
                },
                "english_only": {
                    "type": "boolean",
                    "description": "Restrict TCGplayer listings to English (default true).",
                    "default": True,
                },
                "price_tolerance_mode": {
                    "type": "string",
                    "enum": ["smart_50", "no_cap", "flex_20", "decent_10", "market_0"],
                    "description": "Price guardrail mode (default 'smart_50').",
                    "default": "smart_50",
                },
                "consolidation_mode": {
                    "type": "string",
                    "enum": ["balanced", "tight", "fewest", "cheapest"],
                    "description": "Consolidation preference: 'balanced' (default, avoids splits saving < $1.50/pkg), 'tight' (< $3.50/pkg), 'fewest' (minimize packages first), or 'cheapest' (allow 1-card splits).",
                    "default": "balanced",
                },
                "max_packages": {
                    "type": "integer",
                    "description": "Optional maximum number of packages/vendors allowed (1-15).",
                },
            },
            "required": ["tag"],
        },
    },
]


def resolve_mcp_user(token: str | None = None, config_api_key: str | None = None, admin_email: str | None = None) -> User | None:
    """
    Resolves the authenticated User for an MCP request.
    1. Matches a User by their `api_token`.
    2. If `token` matches `CHIMERA_API_KEY` from config, resolves the primary admin user (or first active user).
    """
    clean_token = (token or "").strip()
    if not clean_token:
        return None

    # 1. Check user-specific api_token in database
    user = User.query.filter_by(api_token=clean_token, is_active=True).first()
    if user:
        return user

    # 2. Check master CHIMERA_API_KEY fallback
    if config_api_key and clean_token == config_api_key:
        if admin_email:
            admin_user = User.query.filter(
                db.func.lower(User.email) == admin_email.lower(),
                User.is_active.is_(True),
            ).first()
            if admin_user:
                return admin_user
        admin_user = User.query.filter_by(is_admin=True, is_active=True).order_by(User.id.asc()).first()
        if admin_user:
            return admin_user
        return User.query.filter_by(is_active=True).order_by(User.id.asc()).first()

    return None


def _execute_get_inventory_summary(user: User, args: dict[str, Any]) -> dict[str, Any]:
    top_n = min(max(int(args.get("top_n", 15) or 15), 1), 50)
    cards = UserInventoryCard.query.filter_by(user_id=user.id).all()

    total_qty = 0
    total_value = 0.0
    foil_qty = 0
    nonfoil_qty = 0
    binders: dict[str, int] = {}
    colors: dict[str, int] = {}

    enriched_list: list[dict[str, Any]] = []
    for c in cards:
        qty = int(c.quantity or 1)
        is_foil = bool(c.foil and c.foil.lower() in ("foil", "etched"))
        unit_price = (
            c.price_usd_foil
            if (is_foil and c.price_usd_foil is not None)
            else (c.price_usd or 0.0)
        )
        line_val = round(unit_price * qty, 2)
        total_qty += qty
        total_value += line_val
        if is_foil:
            foil_qty += qty
        else:
            nonfoil_qty += qty

        binder = (c.binder_name or "Unassigned").strip() or "Unassigned"
        binders[binder] = binders.get(binder, 0) + qty

        c_colors = c.get_color_identity_list()
        if not c_colors:
            colors["Colorless"] = colors.get("Colorless", 0) + qty
        else:
            for col in c_colors:
                colors[col] = colors.get(col, 0) + qty

        enriched_list.append({
            "name": c.name,
            "set_code": (c.set_code or "").upper(),
            "quantity": qty,
            "foil": c.foil or "normal",
            "condition": c.condition or "NM",
            "unit_price_usd": round(unit_price, 2),
            "total_value_usd": line_val,
            "binder_name": c.binder_name or "",
        })

    enriched_list.sort(key=lambda x: (x["unit_price_usd"], x["total_value_usd"]), reverse=True)

    return {
        "user_email": user.email,
        "total_cards_quantity": total_qty,
        "unique_inventory_entries": len(cards),
        "total_value_usd": round(total_value, 2),
        "foil_cards_quantity": foil_qty,
        "nonfoil_cards_quantity": nonfoil_qty,
        "binders_breakdown": binders,
        "color_identity_breakdown": colors,
        "top_valuable_cards": enriched_list[:top_n],
    }


def _parse_card_input_list(args: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Extracts and standardizes requested card items from various MCP argument combinations:
    - args["cards"]: list of strings, list of dicts, or comma/newline delimited string
    - args["card_names"]: list of strings or comma/newline delimited string
    - args["card_name"]: single string
    - args["query"]: single string or comma/newline delimited string
    - args["text"]: decklist, multi-line string, or TCGplayer purchase manifest
    - args["csv_content"]: ManaBox or standard MTG CSV export content
    """
    # 0. Check for CSV content first
    csv_text = args.get("csv_content")
    if not csv_text and isinstance(args.get("text"), str):
        candidate_header = args["text"].splitlines()[0].lower() if args["text"].splitlines() else ""
        if "," in candidate_header and ("name" in candidate_header or "binder" in candidate_header or "scryfall" in candidate_header):
            csv_text = args["text"]

    if csv_text and isinstance(csv_text, str) and csv_text.strip():
        try:
            from inventory_parser import ManaBoxInventoryParser
            parsed_csv = ManaBoxInventoryParser.parse(csv_text)
            extracted_csv_cards = []
            for item in parsed_csv.get("valid_cards", []):
                name = item.get("name", "").strip()
                if name:
                    extracted_csv_cards.append({
                        "raw_query": item.get("raw_name") or name,
                        "clean_name": normalize_card_name(name),
                        "quantity": max(1, int(item.get("quantity", 1) or 1)),
                        "set_code": (item.get("set_code") or "").upper().strip() or None,
                        "collector_number": str(item.get("collector_number") or "").strip() or None,
                        "foil": item.get("foil") or "normal",
                        "condition": item.get("condition") or "Near Mint",
                        "binder_name": item.get("binder_name") or "",
                        "purchase_price": item.get("purchase_price"),
                    })
            if extracted_csv_cards:
                return extracted_csv_cards
        except Exception:
            pass

    # 1. Check for TCGplayer purchase format in text
    text_content = args.get("text")
    if text_content and isinstance(text_content, str) and text_content.strip():
        try:
            from tcgplayer_parser import TCGPlayerPurchaseParser, extract_parenthetical_alias
            tcg_items = TCGPlayerPurchaseParser.parse(text_content)
            if tcg_items and len(tcg_items) > 0:
                extracted_tcg = []
                for item in tcg_items:
                    extracted_tcg.append({
                        "raw_query": item.raw_line or item.card_name,
                        "clean_name": normalize_card_name(item.card_name),
                        "alias_name": extract_parenthetical_alias(item.raw_name),
                        "quantity": max(1, int(item.quantity or 1)),
                        "set_name": item.set_name,
                        "collector_number": item.collector_number or None,
                        "condition": item.condition or "Near Mint",
                        "foil": item.finish or "nonfoil",
                        "is_tcgplayer_manifest": True,
                    })
                if extracted_tcg:
                    return extracted_tcg
        except Exception:
            pass

    raw_candidates: list[Any] = []

    # 2. 'cards' or 'card_names'
    for key in ("cards", "card_names"):
        val = args.get(key)
        if val is not None:
            if isinstance(val, list):
                raw_candidates.extend(val)
            elif isinstance(val, str) and val.strip():
                raw_candidates.append(val)

    # 3. 'card_name'
    single_name = args.get("card_name")
    if single_name and isinstance(single_name, str) and single_name.strip():
        raw_candidates.append(single_name)

    # 4. 'text' or 'query'
    if not raw_candidates:
        for key in ("text", "query"):
            val = args.get(key)
            if val and isinstance(val, str) and val.strip():
                raw_candidates.append(val)

    line_pattern = re.compile(
        r"^(?:(\d+)[xX]?\s+)?([^\r\n()]+?)(?:\s+\(([A-Za-z0-9]+)\)\s*([A-Za-z0-9]+)?)?(?:\s+\*.*?\*)?$"
    )

    extracted_items: list[dict[str, Any]] = []

    for item in raw_candidates:
        if isinstance(item, dict):
            name = (item.get("name") or item.get("card_name") or "").strip()
            qty = int(item.get("quantity", 1) or 1)
            if name:
                extracted_items.append({
                    "raw_query": name,
                    "clean_name": normalize_card_name(name),
                    "quantity": max(1, qty),
                    "set_code": (item.get("set_code") or "").upper().strip() or None,
                    "collector_number": str(item.get("collector_number") or "").strip() or None,
                    "foil": item.get("foil") or item.get("finish") or "normal",
                    "condition": item.get("condition") or "Near Mint",
                    "binder_name": item.get("binder_name") or "",
                    "purchase_price": item.get("purchase_price"),
                })
        elif isinstance(item, str):
            clean_str = item.strip()
            if not clean_str:
                continue

            lines = [ln.strip() for ln in clean_str.splitlines() if ln.strip()]
            if len(lines) > 1:
                for line in lines:
                    if line.startswith(("//", "#")) or line.lower() in ("deck", "commander", "mainboard", "sideboard"):
                        continue
                    m = line_pattern.match(line)
                    if m:
                        qty_str, cname, scode, colnum = m.groups()
                        qty = int(qty_str) if qty_str else 1
                        cleaned = normalize_card_name(cname)
                        if cleaned and len(cleaned) >= 2:
                            extracted_items.append({
                                "raw_query": line,
                                "clean_name": cleaned,
                                "quantity": max(1, qty),
                                "set_code": (scode or "").upper().strip() or None,
                                "collector_number": (colnum or "").strip() or None,
                            })
                    else:
                        cleaned = normalize_card_name(line)
                        if cleaned and len(cleaned) >= 2:
                            extracted_items.append({
                                "raw_query": line,
                                "clean_name": cleaned,
                                "quantity": 1,
                            })
            else:
                single_line = lines[0]
                # If only one candidate was provided and it has commas separating what look like cards
                if len(raw_candidates) == 1 and "," in single_line:
                    is_legendary_prefix = any(
                        single_line.lower().startswith(p)
                        for p in (
                            "jace,", "teferi,", "chandra,", "urza,", "karn,",
                            "liliana,", "nissa,", "nicol bolas,", "omnath,", "gisela,"
                        )
                    )
                    comma_parts = [p.strip() for p in single_line.split(",") if p.strip()]
                    if not is_legendary_prefix and len(comma_parts) > 1:
                        for part in comma_parts:
                            m = line_pattern.match(part)
                            if m:
                                qty_str, cname, scode, colnum = m.groups()
                                qty = int(qty_str) if qty_str else 1
                                cleaned = normalize_card_name(cname)
                                if cleaned:
                                    extracted_items.append({
                                        "raw_query": part,
                                        "clean_name": cleaned,
                                        "quantity": max(1, qty),
                                        "set_code": (scode or "").upper().strip() or None,
                                        "collector_number": (colnum or "").strip() or None,
                                    })
                            else:
                                cleaned = normalize_card_name(part)
                                if cleaned:
                                    extracted_items.append({
                                        "raw_query": part,
                                        "clean_name": cleaned,
                                        "quantity": 1,
                                    })
                        continue

                m = line_pattern.match(single_line)
                if m:
                    qty_str, cname, scode, colnum = m.groups()
                    qty = int(qty_str) if qty_str else 1
                    cleaned = normalize_card_name(cname)
                    if cleaned:
                        extracted_items.append({
                            "raw_query": single_line,
                            "clean_name": cleaned,
                            "quantity": max(1, qty),
                            "set_code": (scode or "").upper().strip() or None,
                            "collector_number": (colnum or "").strip() or None,
                        })
                else:
                    cleaned = normalize_card_name(single_line)
                    if cleaned:
                        extracted_items.append({
                            "raw_query": single_line,
                            "clean_name": cleaned,
                            "quantity": 1,
                        })

    return extracted_items


def _execute_check_inventory_cards(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """
    Checks ownership and availability in the user's inventory for one or multiple cards.
    Accepts single cards, lists of card names/objects, or decklist text.
    """
    extracted_items = _parse_card_input_list(args)
    if not extracted_items:
        return {
            "total_queried": 0,
            "found_count": 0,
            "missing_count": 0,
            "all_owned": False,
            "total_owned_quantity": 0,
            "total_found_value_usd": 0.0,
            "owned_card_names": [],
            "missing_card_names": [],
            "found_cards": [],
            "missing_cards": [],
            "cards": [],
            "message": "No cards provided to check. Pass 'cards': ['Card Name 1', 'Card Name 2'] or 'card_name': 'Card Name'.",
        }

    include_details = bool(args.get("include_details", True))
    match_mode = (args.get("match_mode") or "smart").strip().lower()
    binder_name = (args.get("binder_name") or "").strip()

    q = UserInventoryCard.query.filter_by(user_id=user.id)
    if binder_name:
        q = q.filter(UserInventoryCard.binder_name.ilike(f"%{binder_name}%"))
    inventory_cards = q.all()

    # Build fast in-memory lookup indices
    exact_map: dict[str, list[UserInventoryCard]] = {}
    key_map: dict[str, list[UserInventoryCard]] = {}

    for card in inventory_cards:
        c_name = card.name or ""
        c_clean = normalize_card_name(c_name)
        c_lower = c_clean.lower()
        exact_map.setdefault(c_lower, []).append(card)

        for k in get_card_match_keys(c_clean):
            key_map.setdefault(k, []).append(card)

        if card.raw_name:
            r_clean = normalize_card_name(card.raw_name)
            if r_clean and r_clean.lower() != c_lower:
                exact_map.setdefault(r_clean.lower(), []).append(card)
                for k in get_card_match_keys(r_clean):
                    key_map.setdefault(k, []).append(card)

    all_cards: list[dict[str, Any]] = []
    found_cards: list[dict[str, Any]] = []
    missing_cards: list[dict[str, Any]] = []
    owned_names_set: set[str] = set()
    missing_names: list[str] = []

    total_owned_qty = 0
    total_found_val = 0.0

    for req in extracted_items:
        clean_name = req["clean_name"]
        clean_lower = clean_name.lower()
        req_qty = req["quantity"]
        raw_q = req["raw_query"]

        matching_rows: list[UserInventoryCard] = []

        # 1. Exact lowercase match
        if clean_lower in exact_map:
            matching_rows = exact_map[clean_lower]
        # 2. Smart match via canonical keys (accents, DFC front face, mojibake)
        elif match_mode != "exact":
            query_keys = get_card_match_keys(clean_name)
            for k in query_keys:
                if k in key_map:
                    matching_rows = key_map[k]
                    break

            # 3. Fallback: card_names_match loop
            if not matching_rows:
                for card in inventory_cards:
                    if card_names_match(card.name, clean_name):
                        matching_rows = [card]
                        break

        # Deduplicate rows by ID
        unique_matches: list[UserInventoryCard] = []
        seen_ids = set()
        for r in matching_rows:
            if r.id not in seen_ids:
                seen_ids.add(r.id)
                unique_matches.append(r)

        in_inventory = len(unique_matches) > 0
        total_qty = sum(int(c.quantity or 1) for c in unique_matches) if in_inventory else 0
        has_foil = any(bool(c.foil and c.foil.lower() in ("foil", "etched")) for c in unique_matches)
        has_nonfoil = any(not (c.foil and c.foil.lower() in ("foil", "etched")) for c in unique_matches)
        binders = sorted(list({(c.binder_name or "Unassigned").strip() or "Unassigned" for c in unique_matches})) if in_inventory else []

        card_total_val = 0.0
        items_list = []
        for c in unique_matches:
            qty = int(c.quantity or 1)
            is_foil = bool(c.foil and c.foil.lower() in ("foil", "etched"))
            unit_price = (
                c.price_usd_foil
                if (is_foil and c.price_usd_foil is not None)
                else (c.price_usd or 0.0)
            )
            line_val = round(unit_price * qty, 2)
            card_total_val += line_val

            if include_details:
                items_list.append({
                    "id": c.id,
                    "name": c.name,
                    "set_code": (c.set_code or "").upper(),
                    "set_name": c.set_name or "",
                    "collector_number": c.collector_number or "",
                    "quantity": qty,
                    "foil": c.foil or "normal",
                    "condition": c.condition or "NM",
                    "binder_name": (c.binder_name or "Unassigned").strip() or "Unassigned",
                    "price_usd": c.price_usd,
                    "price_usd_foil": c.price_usd_foil,
                    "effective_price": round(unit_price, 2),
                    "total_value_usd": line_val,
                })

        matched_name = unique_matches[0].name if in_inventory else None
        has_sufficient = total_qty >= req_qty if in_inventory else False
        missing_qty = max(0, req_qty - total_qty)

        entry: dict[str, Any] = {
            "query": raw_q,
            "clean_name": clean_name,
            "matched_name": matched_name,
            "in_inventory": in_inventory,
            "total_quantity": total_qty,
            "requested_quantity": req_qty,
            "has_sufficient_quantity": has_sufficient,
            "missing_quantity": missing_qty,
            "has_foil": has_foil,
            "has_nonfoil": has_nonfoil,
            "binders": binders,
            "total_value_usd": round(card_total_val, 2),
        }
        if include_details:
            entry["inventory_items"] = items_list

        all_cards.append(entry)

        if in_inventory:
            found_cards.append(entry)
            owned_names_set.add(matched_name or clean_name)
            total_owned_qty += total_qty
            total_found_val += card_total_val
        else:
            missing_cards.append(entry)
            missing_names.append(raw_q)

    return {
        "total_queried": len(extracted_items),
        "found_count": len(found_cards),
        "missing_count": len(missing_cards),
        "all_owned": len(missing_cards) == 0 and len(extracted_items) > 0,
        "total_owned_quantity": total_owned_qty,
        "total_found_value_usd": round(total_found_val, 2),
        "owned_card_names": sorted(list(owned_names_set)),
        "missing_card_names": missing_names,
        "found_cards": found_cards,
        "missing_cards": missing_cards,
        "cards": all_cards,
    }


def _execute_search_inventory(user: User, args: dict[str, Any]) -> dict[str, Any]:
    # If caller passed multiple cards or a list, seamlessly route to check_inventory_cards
    if args.get("cards") or args.get("card_names"):
        return _execute_check_inventory_cards(user, args)

    query_str = (args.get("query") or args.get("card_name") or "").strip()
    if "\n" in query_str:
        return _execute_check_inventory_cards(user, args)

    limit = min(max(int(args.get("limit", 25) or 25), 1), 100)
    q = UserInventoryCard.query.filter_by(user_id=user.id)
    if query_str:
        q = q.filter(
            db.or_(
                UserInventoryCard.name.ilike(f"%{query_str}%"),
                UserInventoryCard.raw_name.ilike(f"%{query_str}%"),
                UserInventoryCard.oracle_text.ilike(f"%{query_str}%"),
            )
        )

    set_code = (args.get("set_code") or "").strip()
    if set_code:
        q = q.filter(UserInventoryCard.set_code.ilike(set_code))

    foil = (args.get("foil") or "").strip()
    if foil:
        q = q.filter(UserInventoryCard.foil.ilike(f"%{foil}%"))

    condition = (args.get("condition") or "").strip()
    if condition:
        q = q.filter(UserInventoryCard.condition.ilike(f"%{condition}%"))

    binder_name = (args.get("binder_name") or "").strip()
    if binder_name:
        q = q.filter(UserInventoryCard.binder_name.ilike(f"%{binder_name}%"))

    type_line = (args.get("type_line") or "").strip()
    if type_line:
        q = q.filter(UserInventoryCard.type_line.ilike(f"%{type_line}%"))

    color_identity = (args.get("color_identity") or "").strip().upper()
    if color_identity:
        for col in [c.strip() for c in color_identity.split(",") if c.strip()]:
            q = q.filter(UserInventoryCard.color_identity.ilike(f"%{col}%"))

    matches = q.all()

    min_price = args.get("min_price")
    results = []
    for c in matches:
        d = c.to_dict(include_metadata=True)
        eff_price = d.get("effective_price") or 0.0
        if min_price is not None and eff_price < float(min_price):
            continue
        results.append(d)

    results.sort(key=lambda x: (x.get("effective_price") or 0.0, x.get("quantity") or 0), reverse=True)
    total_qty = sum(r.get("quantity", 0) for r in results)

    return {
        "query": query_str or None,
        "total_matching_entries": len(results),
        "total_matching_quantity": total_qty,
        "returned_count": min(len(results), limit),
        "cards": results[:limit],
    }


def _batch_enrich_watchlist_binder_status(user_id: int, items: list[WatchlistItem]) -> None:
    """Precomputes and caches binder status on watchlist items in a single inventory pass to avoid N+1 queries."""
    if not items or not user_id:
        return
    try:
        from inventory_manager import InventoryManager
        inv_rows = InventoryManager.get_owned_rows(user_id)
        if not inv_rows:
            for item in items:
                item.in_binder = False
                item.binder_count = 0
                item.binder_names = []
            return

        owned_map: dict[str, int] = {}
        binder_names_map: dict[str, set[str]] = {}

        for c_name, c_qty, c_binder in inv_rows:
            qty = max(1, int(c_qty or 1))
            b_name = (c_binder or "").strip()
            for k in get_card_match_keys(c_name):
                owned_map[k] = owned_map.get(k, 0) + qty
                if b_name:
                    binder_names_map.setdefault(k, set()).add(b_name)

        for item in items:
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
        logger.debug(f"Failed to batch enrich watchlist binder status: {e}")


def _execute_get_watchlist(user: User, args: dict[str, Any]) -> dict[str, Any]:
    limit = min(max(int(args.get("limit", 500) or 500), 1), 1000)
    deals_only = bool(args.get("deals_only", False))
    in_stock_only = bool(args.get("in_stock_only", False))
    mm_in_stock_only = bool(args.get("mm_in_stock_only", False))
    ck_in_stock_only = bool(args.get("ck_in_stock_only", False))
    scg_in_stock_only = bool(args.get("scg_in_stock_only", False))
    csi_in_stock_only = bool(args.get("csi_in_stock_only", False))
    gsg_in_stock_only = bool(args.get("gsg_in_stock_only", False))
    tof_in_stock_only = bool(args.get("tof_in_stock_only", False))
    mp_in_stock_only = bool(args.get("mp_in_stock_only", False))
    scarce_only = bool(args.get("scarce_only", False))
    untagged_only = bool(args.get("untagged_only", False))
    include_vendor_details = bool(args.get("include_vendor_details", True))
    in_binder_filter = args.get("in_binder")
    if in_binder_filter is not None and not isinstance(in_binder_filter, bool):
        if str(in_binder_filter).strip().lower() in ("true", "1", "yes"):
            in_binder_filter = True
        elif str(in_binder_filter).strip().lower() in ("false", "0", "no"):
            in_binder_filter = False
        else:
            in_binder_filter = None

    color_filter = (args.get("color") or "").strip().lower()
    card_type_filter = (args.get("card_type") or "").strip().lower()
    finish_filter = (args.get("finish") or "").strip().lower()
    min_price_filter = args.get("min_price")
    max_price_filter = args.get("max_price")
    sort_by = (args.get("sort_by") or "name_asc").strip().lower()
    group_by = (args.get("group_by") or "none").strip().lower()

    query_str = (args.get("query") or args.get("card_name") or "").strip()
    tag_str = (args.get("tag") or "").strip()
    tags_list = [t.strip() for t in args.get("tags", []) if isinstance(t, str) and t.strip()]

    # Check if bulk card names filter passed
    filter_cards = _parse_card_input_list(args)
    filter_names_lower = {c["clean_name"].lower() for c in filter_cards} if filter_cards else set()

    status_filter = (args.get("status") or ("all" if args.get("include_inactive") else "active")).strip().lower()
    if status_filter not in ("active", "inactive", "all"):
        status_filter = "active"

    q = WatchlistItem.query.filter_by(user_id=user.id)
    if status_filter == "active":
        q = q.filter(WatchlistItem.is_active.is_(True))
    elif status_filter == "inactive":
        q = q.filter(WatchlistItem.is_active.is_(False))
    if query_str and len(filter_names_lower) <= 1:
        q = q.filter(WatchlistItem.name.ilike(f"%{query_str}%"))
    if untagged_only:
        q = q.filter(db.or_(WatchlistItem.tag.is_(None), WatchlistItem.tag == ""))
    elif tag_str:
        q = q.filter(WatchlistItem.tag.ilike(f"%{tag_str}%"))
    elif tags_list:
        tag_filters = [WatchlistItem.tag.ilike(f"%{tg}%") for tg in tags_list]
        q = q.filter(db.or_(*tag_filters))

    all_user_items_count = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).count()
    inactive_user_items_count = WatchlistItem.query.filter_by(user_id=user.id, is_active=False).count()
    items = q.order_by(WatchlistItem.name.asc()).all()

    # Batch enrich binder status in a single pass to eliminate N+1 queries
    _batch_enrich_watchlist_binder_status(user.id, items)

    filtered_items: list[WatchlistItem] = []
    for item in items:
        if deals_only and not item.is_deal:
            continue
        if in_stock_only and (item.lowest_in_stock_price is None or item.lowest_in_stock_price <= 0):
            continue
        if mm_in_stock_only and not item.mm_in_stock:
            continue
        if ck_in_stock_only and not item.ck_in_stock:
            continue
        if scg_in_stock_only and not item.scg_in_stock:
            continue
        if csi_in_stock_only and not item.csi_in_stock:
            continue
        if gsg_in_stock_only and not item.gsg_in_stock:
            continue
        if tof_in_stock_only and not item.tof_in_stock:
            continue
        if mp_in_stock_only and not item.mp_in_stock:
            continue
        if scarce_only and item.supply_liquidity.get("status") != "scarce":
            continue
        if in_binder_filter is not None and bool(item.in_binder) != in_binder_filter:
            continue
        if finish_filter and (item.finish or "nonfoil").lower() != finish_filter:
            continue
        if color_filter:
            item_bucket = (item.color_bucket or "").lower()
            item_cid = (item.color_identity or "").lower()
            if color_filter not in (item_bucket, item_cid) and color_filter not in item_cid.split(","):
                continue
        if card_type_filter:
            item_type = (item.primary_card_type or "").lower()
            item_tl = (item.type_line or "").lower()
            if card_type_filter not in item_type and card_type_filter not in item_tl:
                continue

        # Effective price for price bounds filtering
        eff_price = item.median_price if item.median_price is not None else item.lowest_in_stock_price
        if min_price_filter is not None:
            try:
                if eff_price is None or eff_price < float(min_price_filter):
                    continue
            except (ValueError, TypeError):
                pass
        if max_price_filter is not None:
            try:
                if eff_price is None or eff_price > float(max_price_filter):
                    continue
            except (ValueError, TypeError):
                pass

        if filter_names_lower:
            i_name = (item.name or "").lower()
            if not any(card_names_match(i_name, target) for target in filter_names_lower):
                continue

        filtered_items.append(item)

    # Sorting
    def _sort_key(item: WatchlistItem):
        name_val = (item.name or "").lower()
        med_val = item.median_price if item.median_price is not None else -1.0
        mkt_val = item.market_price if item.market_price is not None else -1.0
        low_val = item.lowest_in_stock_price if item.lowest_in_stock_price is not None else 999999.0
        tgt_val = item.target_price if item.target_price is not None else -1.0
        sav_val = item.savings_percent if item.savings_percent is not None else -1.0
        cmc_val = item.cmc if item.cmc is not None else -1.0

        if sort_by == "name_desc":
            return -ord(name_val[0]) if name_val else 0
        elif sort_by == "median_price_desc":
            return -med_val
        elif sort_by == "median_price_asc":
            return med_val if med_val >= 0 else 999999.0
        elif sort_by == "market_price_desc":
            return -mkt_val
        elif sort_by == "market_price_asc":
            return mkt_val if mkt_val >= 0 else 999999.0
        elif sort_by == "lowest_price_asc":
            return low_val
        elif sort_by == "lowest_price_desc":
            return -(item.lowest_in_stock_price or -1.0)
        elif sort_by == "target_price_desc":
            return -tgt_val
        elif sort_by == "target_price_asc":
            return tgt_val if tgt_val >= 0 else 999999.0
        elif sort_by == "savings_pct_desc":
            return -sav_val
        elif sort_by == "cmc_asc":
            return cmc_val if cmc_val >= 0 else 999999.0
        elif sort_by == "cmc_desc":
            return -cmc_val
        return name_val

    if sort_by != "name_asc":
        filtered_items.sort(key=_sort_key)

    serialized = [item.to_dict(include_vendor_details=include_vendor_details) for item in filtered_items]

    # Calculate portfolio summary statistics
    target_prices = [i["target_price"] for i in serialized if i.get("target_price") is not None]
    lowest_prices = [i["lowest_price"] for i in serialized if i.get("lowest_price") is not None]
    market_prices = [i["market_price"] for i in serialized if i.get("market_price") is not None]
    median_prices = [i["median_price"] for i in serialized if i.get("median_price") is not None]
    vendor_median_prices = [i["vendor_median_price"] for i in serialized if i.get("vendor_median_price") is not None]

    total_target = round(sum(target_prices), 2)
    total_lowest = round(sum(lowest_prices), 2)
    total_market = round(sum(market_prices), 2)
    total_median = round(sum(median_prices), 2)
    total_vendor_median = round(sum(vendor_median_prices), 2)

    stat_median_card_price = round(float(statistics.median(median_prices)), 2) if median_prices else None
    stat_avg_card_price = round(float(statistics.mean(median_prices)), 2) if median_prices else None

    tags_breakdown: dict[str, int] = {}
    colors_breakdown: dict[str, int] = {}
    types_breakdown: dict[str, int] = {}

    for i in serialized:
        tag_key = i.get("tag") or "[Untagged]"
        tags_breakdown[tag_key] = tags_breakdown.get(tag_key, 0) + 1

        color_key = i.get("color_bucket") or "Unknown"
        colors_breakdown[color_key] = colors_breakdown.get(color_key, 0) + 1

        type_key = i.get("primary_card_type") or "Other"
        types_breakdown[type_key] = types_breakdown.get(type_key, 0) + 1

    # Optional grouping
    grouped_result: dict[str, list[dict[str, Any]]] | None = None
    if group_by in ("tag", "color", "type", "price_rating", "finish"):
        grouped_result = {}
        for c in serialized[:limit]:
            if group_by == "tag":
                grp_key = c.get("tag") or "Untagged"
            elif group_by == "color":
                grp_key = c.get("color_bucket") or "Colorless"
            elif group_by == "type":
                grp_key = c.get("primary_card_type") or "Other"
            elif group_by == "price_rating":
                grp_key = c.get("price_rating") or "Unknown"
            else:
                grp_key = (c.get("finish") or "nonfoil").capitalize()
            grouped_result.setdefault(grp_key, []).append(c)

    summary = {
        "total_watchlist_count": all_user_items_count,
        "inactive_count": inactive_user_items_count,
        "status_filter": status_filter,
        "total_matching": len(serialized),
        "returned_count": min(len(serialized), limit),
        "deals_count": sum(1 for i in serialized if i.get("is_deal")),
        "mm_in_stock_count": sum(1 for i in serialized if i.get("mm_in_stock")),
        "ck_in_stock_count": sum(1 for i in serialized if i.get("ck_in_stock")),
        "scg_in_stock_count": sum(1 for i in serialized if i.get("scg_in_stock")),
        "csi_in_stock_count": sum(1 for i in serialized if i.get("csi_in_stock")),
        "gsg_in_stock_count": sum(1 for i in serialized if i.get("gsg_in_stock")),
        "tof_in_stock_count": sum(1 for i in serialized if i.get("tof_in_stock")),
        "mp_in_stock_count": sum(1 for i in serialized if i.get("mp_in_stock")),
        "scarce_count": sum(1 for i in serialized if (i.get("supply_liquidity") or {}).get("status") == "scarce"),
        "in_binder_count": sum(1 for i in serialized if i.get("in_binder")),
        "total_target_value_usd": total_target,
        "total_lowest_price_usd": total_lowest,
        "total_market_price_usd": total_market,
        "total_median_price_usd": total_median,
        "total_vendor_median_price_usd": total_vendor_median,
        "median_card_price_usd": stat_median_card_price,
        "average_card_price_usd": stat_avg_card_price,
        "tags_breakdown": tags_breakdown,
        "color_breakdown": colors_breakdown,
        "type_breakdown": types_breakdown,
    }

    resp = {
        "summary": summary,
        "total_matching": len(serialized),
        "deals_count": summary["deals_count"],
        "returned_count": min(len(serialized), limit),
        "watchlist": serialized[:limit],
    }
    if grouped_result is not None:
        resp["grouped_watchlist"] = grouped_result

    return resp


def _execute_get_active_deals(user: User, args: dict[str, Any]) -> dict[str, Any]:
    category = (args.get("category") or "all").strip().lower()
    result: dict[str, Any] = {}

    if category in ("all", "singles", "watchlist"):
        watchlist_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
        singles_deals = [item.to_dict() for item in watchlist_items if item.is_deal]
        singles_deals.sort(key=lambda x: x.get("savings_percent", 0.0), reverse=True)
        result["singles_deals"] = singles_deals
        result["singles_deals_count"] = len(singles_deals)

    if category in ("all", "microcenter"):
        mc_items = MicrocenterItem.query.filter_by(is_active=True, in_stock=True).all()
        mc_deals = [item.to_dict(include_history=False) for item in mc_items if item.is_deal]
        result["microcenter_deals"] = mc_deals
        result["microcenter_in_stock_count"] = len(mc_items)



    result["last_registry_poll"] = SystemSetting.get_val("last_poll_time")
    return result


def _execute_get_deck_analyses(user: User, args: dict[str, Any]) -> dict[str, Any]:
    deck_id = args.get("deck_id")
    deck_ids = args.get("deck_ids")
    query_str = (args.get("query") or args.get("deck_name") or args.get("commander_name") or "").strip()
    queries = [q.strip() for q in args.get("queries", []) if isinstance(q, str) and q.strip()]
    include_cards = bool(args.get("include_cards", True))

    q = DeckAnalysis.query.filter_by(user_id=user.id)

    # 1. Single deck by ID
    if deck_id is not None and not deck_ids:
        deck = q.options(db.undefer_group("ai_blobs")).filter_by(id=int(deck_id)).first()
        if not deck:
            return {"error": f"No Commander deck found with ID {deck_id}."}
        full_data = deck.to_dict(include_full=True)
        if not include_cards:
            full_data.pop("cards_data", None)
            full_data.pop("raw_decklist", None)
        return {"deck": full_data}

    # 2. Batch deck IDs
    if deck_ids and isinstance(deck_ids, list):
        try:
            int_ids = [int(i) for i in deck_ids]
            decks = q.options(db.undefer_group("ai_blobs")).filter(DeckAnalysis.id.in_(int_ids)).order_by(DeckAnalysis.updated_at.desc()).all()
            full_decks = []
            for d in decks:
                fdata = d.to_dict(include_full=True)
                if not include_cards:
                    fdata.pop("cards_data", None)
                    fdata.pop("raw_decklist", None)
                full_decks.append(fdata)
            return {
                "total_decks": len(full_decks),
                "decks": full_decks,
            }
        except (ValueError, TypeError):
            pass

    # 3. Batch queries
    if queries:
        query_filters = []
        for qterm in queries:
            query_filters.append(
                db.or_(
                    DeckAnalysis.deck_name.ilike(f"%{qterm}%"),
                    DeckAnalysis.commander_name.ilike(f"%{qterm}%"),
                    DeckAnalysis.archetype.ilike(f"%{qterm}%"),
                )
            )
        decks = q.filter(db.or_(*query_filters)).order_by(DeckAnalysis.updated_at.desc()).all()
        summaries = []
        for d in decks:
            summary = d.to_dict(include_full=include_cards)
            analysis = d.get_analysis()
            if analysis:
                summary["strategic_summary"] = analysis.get("strategic_summary") or analysis.get("summary")
                summary["win_conditions"] = analysis.get("win_conditions", [])
                summary["key_weaknesses"] = analysis.get("weaknesses") or analysis.get("key_weaknesses", [])
            summaries.append(summary)
        return {
            "total_decks": len(summaries),
            "decks": summaries,
        }

    if query_str:
        q = q.filter(
            db.or_(
                DeckAnalysis.deck_name.ilike(f"%{query_str}%"),
                DeckAnalysis.commander_name.ilike(f"%{query_str}%"),
                DeckAnalysis.archetype.ilike(f"%{query_str}%"),
            )
        )

    decks = q.order_by(DeckAnalysis.updated_at.desc()).all()
    if len(decks) == 1 and query_str:
        full_data = decks[0].to_dict(include_full=True)
        if not include_cards:
            full_data.pop("cards_data", None)
            full_data.pop("raw_decklist", None)
        return {"deck": full_data}

    summaries = []
    for d in decks:
        summary = d.to_dict(include_full=False)
        analysis = d.get_analysis()
        if analysis:
            summary["strategic_summary"] = analysis.get("strategic_summary") or analysis.get("summary")
            summary["win_conditions"] = analysis.get("win_conditions", [])
            summary["key_weaknesses"] = analysis.get("weaknesses") or analysis.get("key_weaknesses", [])
        summaries.append(summary)

    return {
        "total_decks": len(summaries),
        "decks": summaries,
    }


def _build_deck_cards_response(deck: DeckAnalysis, group_by_type: bool) -> dict[str, Any]:
    cards = deck.get_parsed_cards()
    commander_names = [c.strip() for c in (deck.commander_name or "").split(",") if c.strip()]

    type_categories: dict[str, list[dict[str, Any]]] = {
        "Commander": [],
        "Creatures": [],
        "Instants": [],
        "Sorceries": [],
        "Artifacts": [],
        "Enchantments": [],
        "Planeswalkers": [],
        "Battles": [],
        "Lands": [],
        "Other": [],
    }

    clean_cards_list = []
    text_lines = []

    for c in cards:
        name = c.get("name") or "Unknown"
        qty = int(c.get("quantity", 1) or 1)
        type_line = c.get("type_line") or ""
        t_lower = type_line.lower()

        card_info = {
            "name": name,
            "quantity": qty,
            "type_line": type_line,
            "mana_cost": c.get("mana_cost") or "",
            "cmc": c.get("cmc", 0),
            "price_usd": c.get("price_usd"),
            "set_code": (c.get("set_code") or "").upper(),
            "color_identity": c.get("color_identity") or [],
            "oracle_text": c.get("oracle_text") or "",
        }
        clean_cards_list.append(card_info)
        text_lines.append(f"{qty} {name}")

        if any(name.lower() == cmd.lower() for cmd in commander_names):
            type_categories["Commander"].append(card_info)
        elif "creature" in t_lower:
            type_categories["Creatures"].append(card_info)
        elif "instant" in t_lower:
            type_categories["Instants"].append(card_info)
        elif "sorcery" in t_lower:
            type_categories["Sorceries"].append(card_info)
        elif "artifact" in t_lower:
            type_categories["Artifacts"].append(card_info)
        elif "enchantment" in t_lower:
            type_categories["Enchantments"].append(card_info)
        elif "planeswalker" in t_lower:
            type_categories["Planeswalkers"].append(card_info)
        elif "battle" in t_lower:
            type_categories["Battles"].append(card_info)
        elif "land" in t_lower:
            type_categories["Lands"].append(card_info)
        else:
            type_categories["Other"].append(card_info)

    filtered_categories = {cat: items for cat, items in type_categories.items() if items}
    category_counts = {cat: sum(item["quantity"] for item in items) for cat, items in filtered_categories.items()}

    resp = {
        "deck_id": deck.id,
        "deck_name": deck.deck_name,
        "commander_name": deck.commander_name,
        "total_cards": sum(c.get("quantity", 1) for c in clean_cards_list),
        "total_value_usd": deck.total_value,
        "avg_cmc": deck.avg_cmc,
        "color_identity": deck.get_color_identity_list(),
        "category_counts": category_counts,
        "text_decklist": "\n".join(text_lines),
    }
    if group_by_type:
        resp["cards_by_type"] = filtered_categories
    else:
        resp["cards"] = clean_cards_list
    return resp


def _execute_get_deck_cards(user: User, args: dict[str, Any]) -> dict[str, Any]:
    deck_id = args.get("deck_id")
    deck_ids = args.get("deck_ids")
    query_str = (args.get("query") or args.get("deck_name") or args.get("commander_name") or "").strip()
    queries = [q.strip() for q in args.get("queries", []) if isinstance(q, str) and q.strip()]
    group_by_type = bool(args.get("group_by_type", True))

    q = DeckAnalysis.query.filter_by(user_id=user.id)

    # 1. Batch deck IDs
    if deck_ids and isinstance(deck_ids, list):
        try:
            int_ids = [int(i) for i in deck_ids]
            decks = q.filter(DeckAnalysis.id.in_(int_ids)).order_by(DeckAnalysis.updated_at.desc()).all()
            deck_results = [_build_deck_cards_response(d, group_by_type) for d in decks]
            return {
                "total_decks": len(deck_results),
                "decks": deck_results,
            }
        except (ValueError, TypeError):
            pass

    # 2. Batch queries
    if queries:
        query_filters = []
        for qterm in queries:
            query_filters.append(
                db.or_(
                    DeckAnalysis.deck_name.ilike(f"%{qterm}%"),
                    DeckAnalysis.commander_name.ilike(f"%{qterm}%"),
                )
            )
        decks = q.filter(db.or_(*query_filters)).order_by(DeckAnalysis.updated_at.desc()).all()
        deck_results = [_build_deck_cards_response(d, group_by_type) for d in decks]
        return {
            "total_decks": len(deck_results),
            "decks": deck_results,
        }

    # 3. Single deck
    deck = None
    if deck_id is not None:
        deck = q.filter_by(id=int(deck_id)).first()
    elif query_str:
        deck = q.filter(
            db.or_(
                DeckAnalysis.deck_name.ilike(f"%{query_str}%"),
                DeckAnalysis.commander_name.ilike(f"%{query_str}%"),
            )
        ).order_by(DeckAnalysis.updated_at.desc()).first()
    else:
        deck = q.order_by(DeckAnalysis.updated_at.desc()).first()

    if not deck:
        avail_decks = [
            {"id": d.id, "name": d.deck_name, "commander": d.commander_name}
            for d in q.order_by(DeckAnalysis.deck_name.asc()).all()
        ]
        return {
            "error": f"No Commander deck found matching '{query_str or deck_id}'.",
            "available_decks": avail_decks,
        }

    return _build_deck_cards_response(deck, group_by_type)


def _execute_search_card_prices(user: User, args: dict[str, Any]) -> dict[str, Any]:
    extracted_items = _parse_card_input_list(args)
    set_code = (args.get("set_code") or "").strip()

    # Fallback to legacy single card_name arg if parser found nothing
    if not extracted_items:
        legacy_name = (args.get("card_name") or "").strip()
        if legacy_name:
            extracted_items = [{"raw_query": legacy_name, "clean_name": normalize_card_name(legacy_name), "quantity": 1}]

    if not extracted_items:
        return {"error": "card_name is required (or pass 'cards' array / 'text')."}

    from providers.scryfall import ScryfallProvider
    provider = ScryfallProvider()

    # Pre-fetch user's entire inventory & watchlist for fast matching
    owned_cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
    watched_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()

    # 1. Single-card query: retain full backward-compatible schema
    if len(extracted_items) == 1 and not args.get("cards") and not args.get("card_names"):
        single = extracted_items[0]
        card_name = single["clean_name"]
        matching_owned = [c for c in owned_cards if card_names_match(c.name, card_name)]
        matching_watched = [w for w in watched_items if card_names_match(w.name, card_name)]

        scryfall_data = None
        lowest_printing = None
        try:
            scryfall_data = provider.get_card_named(card_name)
            if not set_code or set_code.upper() == "ANY":
                lowest_printing = provider.get_cheapest_tcgplayer_price(card_name)
        except Exception as exc:
            logger.warning(f"MCP search_card_prices Scryfall lookup error for '{card_name}': {exc}")

        return {
            "queried_card": single["raw_query"],
            "scryfall_card": scryfall_data,
            "lowest_market_printing": lowest_printing,
            "owned_in_inventory": [c.to_dict(include_metadata=False) for c in matching_owned],
            "total_owned_quantity": sum(c.quantity for c in matching_owned),
            "tracked_on_watchlist": [w.to_dict() for w in matching_watched],
        }

    # 2. Multi-card batch query
    names_to_fetch = [item["clean_name"] for item in extracted_items]
    scryfall_map: dict[str, Any] = {}
    try:
        scryfall_map, _ = provider.get_cards_collection(names_to_fetch)
    except Exception as exc:
        logger.warning(f"MCP batch search_card_prices Scryfall error: {exc}")

    results = []
    total_market_val = 0.0

    for item in extracted_items:
        c_clean = item["clean_name"]
        raw_q = item["raw_query"]
        req_qty = item.get("quantity", 1)

        c_meta = scryfall_map.get(c_clean.lower())
        if not c_meta:
            for k in get_card_match_keys(c_clean):
                if k in scryfall_map:
                    c_meta = scryfall_map[k]
                    break
        if not c_meta:
            try:
                c_meta = provider.get_card_named(c_clean)
            except Exception:
                c_meta = None

        prices = c_meta.get("prices", {}) if isinstance(c_meta, dict) else {}
        usd_price = None
        if prices.get("usd"):
            try:
                usd_price = float(prices["usd"])
            except (ValueError, TypeError):
                pass

        usd_foil = None
        if prices.get("usd_foil"):
            try:
                usd_foil = float(prices["usd_foil"])
            except (ValueError, TypeError):
                pass

        if usd_price is not None:
            total_market_val += usd_price * req_qty

        matching_owned = [c for c in owned_cards if card_names_match(c.name, c_clean)]
        matching_watched = [w for w in watched_items if card_names_match(w.name, c_clean)]

        results.append({
            "query": raw_q,
            "card_name": c_clean,
            "matched_name": c_meta.get("name") if isinstance(c_meta, dict) else c_clean,
            "set_code": (c_meta.get("set_code") or set_code or "").upper(),
            "price_usd": usd_price,
            "price_usd_foil": usd_foil,
            "type_line": c_meta.get("type_line") if isinstance(c_meta, dict) else None,
            "mana_cost": c_meta.get("mana_cost") if isinstance(c_meta, dict) else None,
            "cmc": c_meta.get("cmc") if isinstance(c_meta, dict) else None,
            "color_identity": c_meta.get("color_identity") if isinstance(c_meta, dict) else [],
            "image_uri": c_meta.get("image_uri") if isinstance(c_meta, dict) else None,
            "owned_quantity": sum(c.quantity for c in matching_owned),
            "owned_in_inventory": [c.to_dict(include_metadata=False) for c in matching_owned],
            "tracked_on_watchlist": [w.to_dict() for w in matching_watched],
            "is_tracked": len(matching_watched) > 0,
        })

    return {
        "total_queried": len(extracted_items),
        "total_estimated_market_value_usd": round(total_market_val, 2),
        "results": results,
        "cards": results,
    }


def _parse_watchlist_card_entries(args: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Extracts and standardizes requested card items for watchlist monitoring from diverse argument shapes:
    - args["cards"]: list of strings, list of dicts, or semicolon/newline/comma delimited string
    - args["card_names"]: list of strings or delimited string
    - args["card_name"]: single string or semicolon-separated string
    - args["text"]: decklist or multi-line string
    - args["csv_content"]: CSV spreadsheet content
    """
    # Check for CSV content first
    csv_text = args.get("csv_content")
    if not csv_text and isinstance(args.get("text"), str):
        candidate_header = args["text"].splitlines()[0].lower() if args["text"].splitlines() else ""
        if "," in candidate_header and ("name" in candidate_header or "binder" in candidate_header or "scryfall" in candidate_header):
            csv_text = args["text"]

    default_target_price = args.get("target_price")
    if default_target_price is not None:
        try:
            default_target_price = round(float(default_target_price), 2)
        except (ValueError, TypeError):
            default_target_price = None

    default_target_strategy = (args.get("target_strategy") or "none").strip().lower()

    default_set_code = (args.get("set_code") or "").strip().upper()
    if default_set_code in ("", "ANY"):
        default_set_code = None

    default_finish = (args.get("finish") or "nonfoil").strip().lower()
    if default_finish not in ("nonfoil", "foil", "etched"):
        default_finish = "nonfoil"

    default_tag = (args.get("tag") or "").strip() or None

    if csv_text and isinstance(csv_text, str) and csv_text.strip():
        try:
            from inventory_parser import ManaBoxInventoryParser
            parsed_csv = ManaBoxInventoryParser.parse(csv_text)
            extracted_csv = []
            for item in parsed_csv.get("valid_cards", []):
                name = item.get("name", "").strip()
                if name:
                    extracted_csv.append({
                        "raw_name": item.get("raw_name") or name,
                        "clean_name": normalize_card_name(name),
                        "target_price": item.get("purchase_price") or default_target_price,
                        "target_strategy": default_target_strategy,
                        "set_code": (item.get("set_code") or default_set_code or "").upper().strip() or None,
                        "finish": item.get("foil") or default_finish,
                        "tag": default_tag,
                    })
            if extracted_csv:
                return extracted_csv
        except Exception:
            pass

    raw_candidates: list[Any] = []
    for key in ("cards", "card_names"):
        val = args.get(key)
        if val is not None:
            if isinstance(val, list):
                raw_candidates.extend(val)
            elif isinstance(val, str) and val.strip():
                raw_candidates.append(val)

    single_name = args.get("card_name")
    if single_name and isinstance(single_name, str) and single_name.strip():
        raw_candidates.append(single_name)

    text_val = args.get("text")
    if text_val and isinstance(text_val, str) and text_val.strip():
        raw_candidates.append(text_val)

    line_pattern = re.compile(
        r"^(?:(\d+)[xX]?\s+)?([^\r\n()]+?)(?:\s+\(([A-Za-z0-9]+)\)\s*([A-Za-z0-9]+)?)?(?:\s+\*.*?\*)?$"
    )

    extracted_entries: list[dict[str, Any]] = []

    for item in raw_candidates:
        if isinstance(item, dict):
            c_name = (item.get("card_name") or item.get("name") or "").strip()
            if not c_name:
                continue

            t_price = item.get("target_price")
            if t_price is not None:
                try:
                    t_price = round(float(t_price), 2)
                except (ValueError, TypeError):
                    t_price = default_target_price
            else:
                t_price = default_target_price

            t_strat = (item.get("target_strategy") or default_target_strategy or "none").strip().lower()

            s_code = (item.get("set_code") or default_set_code or "").strip().upper()
            if s_code in ("", "ANY"):
                s_code = None

            fin = (item.get("finish") or default_finish).strip().lower()
            if fin not in ("nonfoil", "foil", "etched"):
                fin = "nonfoil"

            tg = (item.get("tag") or default_tag or "").strip() or None

            extracted_entries.append({
                "raw_name": c_name,
                "clean_name": normalize_card_name(c_name),
                "target_price": t_price,
                "target_strategy": t_strat,
                "set_code": s_code,
                "finish": fin,
                "tag": tg,
            })
        elif isinstance(item, str):
            clean_str = item.strip()
            if not clean_str:
                continue

            # Check if semicolon or newline delimited
            if ";" in clean_str or "\n" in clean_str:
                lines = [ln.strip() for ln in clean_str.replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln.strip()]
                for line in lines:
                    parts = [p.strip() for p in line.split(";") if p.strip()]
                    for part in parts:
                        if part.startswith(("//", "#")) or part.lower() in ("deck", "commander", "mainboard", "sideboard"):
                            continue
                        m = line_pattern.match(part)
                        if m:
                            _, cname, scode, _ = m.groups()
                            resolved_set = (scode or default_set_code or "").strip().upper() or None
                            if resolved_set in ("", "ANY"):
                                resolved_set = None
                            c_clean = normalize_card_name(cname or part)
                            if c_clean:
                                extracted_entries.append({
                                    "raw_name": part,
                                    "clean_name": c_clean,
                                    "target_price": default_target_price,
                                    "target_strategy": default_target_strategy,
                                    "set_code": resolved_set,
                                    "finish": default_finish,
                                    "tag": default_tag,
                                })
                        else:
                            c_clean = normalize_card_name(part)
                            if c_clean:
                                extracted_entries.append({
                                    "raw_name": part,
                                    "clean_name": c_clean,
                                    "target_price": default_target_price,
                                    "target_strategy": default_target_strategy,
                                    "set_code": default_set_code,
                                    "finish": default_finish,
                                    "tag": default_tag,
                                })
            else:
                # Single line string: could still be comma-separated if multiple cards were passed in a single string,
                # but preserve legendary names containing commas like 'Omnath, Locus of Creation'
                if len(raw_candidates) == 1 and "," in clean_str:
                    is_legendary_prefix = any(
                        clean_str.lower().startswith(p)
                        for p in (
                            "jace,", "teferi,", "chandra,", "urza,", "karn,",
                            "liliana,", "nissa,", "nicol bolas,", "omnath,", "gisela,"
                        )
                    )
                    comma_parts = [p.strip() for p in clean_str.split(",") if p.strip()]
                    if not is_legendary_prefix and len(comma_parts) > 1:
                        for part in comma_parts:
                            m = line_pattern.match(part)
                            if m:
                                _, cname, scode, _ = m.groups()
                                resolved_set = (scode or default_set_code or "").strip().upper() or None
                                if resolved_set in ("", "ANY"):
                                    resolved_set = None
                                c_clean = normalize_card_name(cname or part)
                                if c_clean:
                                    extracted_entries.append({
                                        "raw_name": part,
                                        "clean_name": c_clean,
                                        "target_price": default_target_price,
                                        "target_strategy": default_target_strategy,
                                        "set_code": resolved_set,
                                        "finish": default_finish,
                                        "tag": default_tag,
                                    })
                            else:
                                c_clean = normalize_card_name(part)
                                if c_clean:
                                    extracted_entries.append({
                                        "raw_name": part,
                                        "clean_name": c_clean,
                                        "target_price": default_target_price,
                                        "target_strategy": default_target_strategy,
                                        "set_code": default_set_code,
                                        "finish": default_finish,
                                        "tag": default_tag,
                                    })
                        continue

                m = line_pattern.match(clean_str)
                if m:
                    _, cname, scode, _ = m.groups()
                    resolved_set = (scode or default_set_code or "").strip().upper() or None
                    if resolved_set in ("", "ANY"):
                        resolved_set = None
                    c_clean = normalize_card_name(cname or clean_str)
                    if c_clean:
                        extracted_entries.append({
                            "raw_name": clean_str,
                            "clean_name": c_clean,
                            "target_price": default_target_price,
                            "target_strategy": default_target_strategy,
                            "set_code": resolved_set,
                            "finish": default_finish,
                            "tag": default_tag,
                        })
                else:
                    c_clean = normalize_card_name(clean_str)
                    if c_clean:
                        extracted_entries.append({
                            "raw_name": clean_str,
                            "clean_name": c_clean,
                            "target_price": default_target_price,
                            "target_strategy": default_target_strategy,
                            "set_code": default_set_code,
                            "finish": default_finish,
                            "tag": default_tag,
                        })

    # Deduplicate entries by (clean_name.lower(), set_code, finish), preserving order and merging updates
    deduped_map: dict[tuple[str, str | None, str], dict[str, Any]] = {}
    for entry in extracted_entries:
        key = (entry["clean_name"].lower(), entry["set_code"], entry["finish"])
        if key in deduped_map:
            existing_ent = deduped_map[key]
            if entry["target_price"] is not None:
                existing_ent["target_price"] = entry["target_price"]
            if entry["tag"] is not None:
                existing_ent["tag"] = entry["tag"]
            if entry["target_strategy"] != "none":
                existing_ent["target_strategy"] = entry["target_strategy"]
        else:
            deduped_map[key] = entry

    return list(deduped_map.values())


def _execute_add_to_watchlist(user: User, args: dict[str, Any]) -> dict[str, Any]:
    entries = _parse_watchlist_card_entries(args)
    if not entries:
        return {"error": "card_name is required (or provide a 'cards' array)."}

    # Scryfall metadata enrichment
    sf_meta: dict[str, dict[str, Any]] = {}
    try:
        from providers.scryfall import ScryfallProvider
        provider = ScryfallProvider()

        if len(entries) == 1:
            clean_q = entries[0]["clean_name"]
            card_info = provider.get_card_named(clean_q)
            if card_info:
                sf_meta[clean_q.lower()] = card_info
        else:
            names_to_fetch = [e["clean_name"] for e in entries]
            found_map, _ = provider.get_cards_collection(names_to_fetch)
            for e in entries:
                clean_q = e["clean_name"]
                c_info = found_map.get(clean_q.lower())
                if not c_info:
                    for k in get_card_match_keys(clean_q):
                        if k in found_map:
                            c_info = found_map[k]
                            break
                if not c_info:
                    try:
                        c_info = provider.get_card_named(clean_q)
                    except Exception:
                        c_info = None
                if c_info:
                    sf_meta[clean_q.lower()] = c_info
    except Exception as exc:
        logger.warning(f"MCP add_to_watchlist Scryfall enrichment warning: {exc}")

    added_items: list[WatchlistItem] = []
    updated_items: list[WatchlistItem] = []
    all_processed_items: list[WatchlistItem] = []

    for entry in entries:
        clean_name = entry["clean_name"]
        set_code = entry["set_code"]
        finish = entry["finish"]
        tag = entry["tag"]
        target_price = entry["target_price"]
        target_strategy = entry["target_strategy"]

        resolved_name = clean_name
        scryfall_id = None
        collector_number = None
        image_uri = None
        tcg_price = None
        tcg_url = None
        type_line = None
        color_identity = None
        colors = None
        mana_cost = None
        cmc = None

        card_info = sf_meta.get(clean_name.lower())
        if card_info:
            resolved_name = card_info.get("name") or clean_name
            scryfall_id = card_info.get("scryfall_id") or card_info.get("id")
            if set_code:
                set_code = (card_info.get("set_code") or set_code).upper()
                collector_number = card_info.get("collector_number")
            image_uri = card_info.get("image_uri")
            type_line = card_info.get("type_line")
            cid = card_info.get("color_identity")
            if cid is not None:
                color_identity = ",".join(cid) if isinstance(cid, (list, tuple)) else str(cid)
            cols = card_info.get("colors")
            if cols is not None:
                colors = ",".join(cols) if isinstance(cols, (list, tuple)) else str(cols)
            mana_cost = card_info.get("mana_cost")
            cmc = card_info.get("cmc")

            prices = card_info.get("prices") or {}
            if finish == "foil":
                tcg_price = prices.get("usd_foil") or card_info.get("usd_foil")
            elif finish == "etched":
                tcg_price = prices.get("usd_etched") or card_info.get("usd_etched")
            else:
                tcg_price = prices.get("usd") or card_info.get("usd")
            tcg_url = card_info.get("tcgplayer_url")

        # Automatic deal target calculation if strategy requested and target_price absent
        if target_price is None and target_strategy in ("good", "good_deal", "good_deal_10", "great", "great_deal", "great_deal_20"):
            if tcg_price is not None:
                try:
                    num = float(tcg_price)
                    if num > 0:
                        discount = 0.80 if "great" in target_strategy else 0.90
                        target_price = round(num * discount, 2)
                except (ValueError, TypeError):
                    pass

        # Look up existing active watchlist entry for user
        if set_code is None:
            existing = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.name.ilike(resolved_name),
                (WatchlistItem.set_code == None) | (WatchlistItem.set_code == "") | (WatchlistItem.set_code == "ANY"),
                WatchlistItem.finish == finish,
            ).first()
        else:
            existing = WatchlistItem.query.filter(
                WatchlistItem.user_id == user.id,
                WatchlistItem.is_active.is_(True),
                WatchlistItem.name.ilike(resolved_name),
                WatchlistItem.set_code == set_code,
                WatchlistItem.finish == finish,
            ).first()

        if existing:
            if target_price is not None:
                existing.target_price = target_price
            if tag is not None:
                existing.tag = tag
            if type_line and not getattr(existing, "type_line", None):
                existing.type_line = type_line
            if color_identity and getattr(existing, "color_identity", None) is None:
                existing.color_identity = color_identity
            if colors and getattr(existing, "colors", None) is None:
                existing.colors = colors
            if mana_cost and not getattr(existing, "mana_cost", None):
                existing.mana_cost = mana_cost
            if cmc is not None and getattr(existing, "cmc", None) is None:
                existing.cmc = cmc
            updated_items.append(existing)
            all_processed_items.append(existing)
        else:
            new_item = WatchlistItem(
                user_id=user.id,
                name=resolved_name,
                scryfall_id=scryfall_id,
                set_code=set_code,
                collector_number=collector_number,
                image_uri=image_uri,
                finish=finish,
                type_line=type_line,
                color_identity=color_identity,
                colors=colors,
                mana_cost=mana_cost,
                cmc=cmc,
                target_price=target_price,
                notify_mm_stock=True,
                notify_ck_stock=True,
                notify_scg_stock=True,
                notify_csi_stock=True,
                notify_gsg_stock=True,
                notify_tof_stock=True,
                notify_mp_stock=True,
                tag=tag,
            )
            db.session.add(new_item)
            db.session.flush()

            if tcg_price is not None:
                try:
                    vp = VendorPrice(
                        watchlist_id=new_item.id,
                        vendor_name="TCGplayer",
                        price=float(tcg_price),
                        condition="NM",
                        in_stock=True,
                        product_url=tcg_url,
                    )
                    db.session.add(vp)
                except Exception:
                    pass

            added_items.append(new_item)
            all_processed_items.append(new_item)

    db.session.commit()

    # Single-card backward compatibility response
    if len(entries) == 1:
        if added_items:
            item = added_items[0]
            return {
                "status": "created",
                "message": f"Added '{item.name}' to your Chimera watchlist.",
                "item": item.to_dict(),
                "total_requested": 1,
                "added_count": 1,
                "updated_count": 0,
                "added_items": [item.to_dict()],
                "updated_items": [],
                "items": [item.to_dict()],
            }
        else:
            item = updated_items[0]
            return {
                "status": "updated_existing",
                "message": f"Updated existing watchlist entry for '{item.name}'.",
                "item": item.to_dict(),
                "total_requested": 1,
                "added_count": 0,
                "updated_count": 1,
                "added_items": [],
                "updated_items": [item.to_dict()],
                "items": [item.to_dict()],
            }

    status = "created" if not updated_items else ("updated_existing" if not added_items else "completed")
    return {
        "status": status,
        "message": f"Successfully processed {len(entries)} watchlist targets ({len(added_items)} added, {len(updated_items)} updated).",
        "total_requested": len(entries),
        "added_count": len(added_items),
        "updated_count": len(updated_items),
        "added_items": [i.to_dict() for i in added_items],
        "updated_items": [i.to_dict() for i in updated_items],
        "items": [i.to_dict() for i in all_processed_items],
        "item": all_processed_items[0].to_dict() if all_processed_items else None,
    }


def _parse_optional_bool(val: Any) -> bool | None:
    """Parses boolean or string/numeric boolean flags; returns None if unrecognized."""
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if val == 1:
            return True
        if val == 0:
            return False
        return None
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
    return None


def _extract_watchlist_modification_spec(
    source: dict[str, Any],
    defaults: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """
    Extracts validated tag and field modification instructions from a top-level
    tool argument dict or a per-card dict, falling back to `defaults` for omitted keys.
    """
    spec: dict[str, Any] = {
        "tag_mode": None,
        "tag_value": None,
        "remove_tag_names": [],
        "implied_filter_tags": [],
        "clear_target_price": False,
        "target_price": None,
        "target_strategy": None,
        "is_any_version": None,
        "has_set_code_update": False,
        "set_code": None,
        "has_collector_number_update": False,
        "collector_number": None,
        "finish": None,
        "notify_mm_stock": None,
        "notify_ck_stock": None,
        "notify_scg_stock": None,
        "notify_csi_stock": None,
        "notify_gsg_stock": None,
        "notify_tof_stock": None,
        "notify_mp_stock": None,
    }

    action = (source.get("action") or "").strip().lower()
    has_tag_directive = (
        any(k in source for k in ("clear_tag", "remove_tag", "remove_tags", "add_tag", "new_tag", "to_tag", "tag"))
        or action in ("add_tag", "set_tag", "remove_tag", "clear_tag", "rename_tag")
    )

    if not has_tag_directive and defaults:
        spec["tag_mode"] = defaults["tag_mode"]
        spec["tag_value"] = defaults["tag_value"]
        spec["remove_tag_names"] = list(defaults["remove_tag_names"])
        spec["implied_filter_tags"] = list(defaults["implied_filter_tags"])
    elif has_tag_directive:
        clear_tag_flag = _parse_optional_bool(source.get("clear_tag")) is True
        raw_remove_tag = source.get("remove_tag")
        remove_tag_bool = isinstance(raw_remove_tag, bool) and raw_remove_tag is True
        remove_tag_str = raw_remove_tag.strip() if isinstance(raw_remove_tag, str) else ""

        remove_tags_list: list[str] = []
        raw_remove_tags = source.get("remove_tags")
        if isinstance(raw_remove_tags, list):
            for rt in raw_remove_tags:
                if isinstance(rt, str) and rt.strip():
                    cleaned_rt = rt.strip()
                    if cleaned_rt.lower() not in {x.lower() for x in remove_tags_list}:
                        remove_tags_list.append(cleaned_rt)
        elif isinstance(raw_remove_tags, str) and raw_remove_tags.strip():
            for part in raw_remove_tags.split(";"):
                cleaned_rt = part.strip()
                if cleaned_rt and cleaned_rt.lower() not in {x.lower() for x in remove_tags_list}:
                    remove_tags_list.append(cleaned_rt)

        add_tag_str = ""
        for k in ("add_tag", "new_tag", "to_tag"):
            val = source.get(k)
            if isinstance(val, str) and val.strip():
                add_tag_str = val.strip()
                break

        has_tag_key = "tag" in source
        raw_tag_val = source.get("tag")
        tag_str = raw_tag_val.strip() if isinstance(raw_tag_val, str) else ""

        replacement_tag = add_tag_str or (tag_str if action != "remove_tag" else "")
        if (remove_tag_str or remove_tags_list) and replacement_tag:
            if len(replacement_tag) > 100:
                return spec, "Tag must be 100 characters or fewer."
            spec["tag_mode"] = "set"
            spec["tag_value"] = replacement_tag
            implied = []
            for t in ([remove_tag_str] if remove_tag_str else []) + remove_tags_list:
                if t and t.lower() not in {x.lower() for x in implied}:
                    implied.append(t)
            spec["implied_filter_tags"] = implied
        elif (
            clear_tag_flag
            or remove_tag_bool
            or action == "clear_tag"
            or (action == "remove_tag" and not remove_tag_str and not remove_tags_list and not tag_str)
            or (has_tag_key and (raw_tag_val is None or tag_str == "") and not add_tag_str and not remove_tag_str and not remove_tags_list)
        ):
            spec["tag_mode"] = "clear"
        elif remove_tag_str or remove_tags_list or (action == "remove_tag" and tag_str):
            names: list[str] = []
            for cand in ([remove_tag_str] if remove_tag_str else []) + remove_tags_list + ([tag_str] if action == "remove_tag" and tag_str else []):
                if cand and cand.lower() not in {n.lower() for n in names}:
                    names.append(cand)
            spec["tag_mode"] = "remove_specific"
            spec["remove_tag_names"] = names
        else:
            new_tag = add_tag_str or tag_str
            if new_tag:
                if len(new_tag) > 100:
                    return spec, "Tag must be 100 characters or fewer."
                spec["tag_mode"] = "set"
                spec["tag_value"] = new_tag
            elif action in ("add_tag", "set_tag", "rename_tag"):
                return spec, "A tag name ('tag' or 'add_tag') is required for this action."

    # Target price / strategy
    if _parse_optional_bool(source.get("clear_target_price")) is True:
        spec["clear_target_price"] = True
    elif "target_price" in source:
        tp_raw = source.get("target_price")
        if tp_raw is None or (isinstance(tp_raw, str) and tp_raw.strip() == ""):
            spec["clear_target_price"] = True
        else:
            try:
                tp_val = round(float(tp_raw), 2)
            except (ValueError, TypeError):
                return spec, f"Invalid target_price: '{tp_raw}'."
            if tp_val < 0:
                return spec, "target_price must be non-negative."
            spec["target_price"] = tp_val
    elif defaults:
        spec["clear_target_price"] = defaults["clear_target_price"]
        spec["target_price"] = defaults["target_price"]

    if "target_strategy" in source:
        ts = (source.get("target_strategy") or "").strip().lower()
        if ts in ("good", "good_deal", "good_deal_10", "great", "great_deal", "great_deal_20"):
            spec["target_strategy"] = ts
        elif ts not in ("", "none"):
            return spec, f"Invalid target_strategy: '{ts}'."
    elif defaults:
        spec["target_strategy"] = defaults["target_strategy"]

    # Printing scope & finish
    if "is_any_version" in source:
        parsed_any = _parse_optional_bool(source.get("is_any_version"))
        if parsed_any is not None:
            spec["is_any_version"] = parsed_any
    elif defaults:
        spec["is_any_version"] = defaults["is_any_version"]

    if "set_code" in source:
        sc = (source.get("set_code") or "").strip().upper()
        spec["has_set_code_update"] = True
        spec["set_code"] = None if sc in ("", "ANY") else sc
    elif defaults and defaults["has_set_code_update"]:
        spec["has_set_code_update"] = True
        spec["set_code"] = defaults["set_code"]

    if "collector_number" in source:
        cn = str(source.get("collector_number") or "").strip()
        spec["has_collector_number_update"] = True
        spec["collector_number"] = cn or None
    elif defaults and defaults["has_collector_number_update"]:
        spec["has_collector_number_update"] = True
        spec["collector_number"] = defaults["collector_number"]

    if "finish" in source:
        fin = (source.get("finish") or "").strip().lower()
        if fin:
            if fin not in ("any", "nonfoil", "foil", "etched"):
                return spec, f"Invalid finish: '{fin}'. Must be 'any', 'nonfoil', 'foil', or 'etched'."
            spec["finish"] = fin
    elif defaults:
        spec["finish"] = defaults["finish"]

    # Stock notification toggles
    for nk in ("notify_mm_stock", "notify_ck_stock", "notify_scg_stock", "notify_csi_stock", "notify_gsg_stock", "notify_tof_stock", "notify_mp_stock"):
        if nk in source:
            bval = _parse_optional_bool(source.get(nk))
            if bval is not None:
                spec[nk] = bval
        elif defaults:
            spec[nk] = defaults[nk]

    return spec, None


def _spec_has_any_change(spec: dict[str, Any]) -> bool:
    return bool(
        spec["tag_mode"] is not None
        or spec["clear_target_price"]
        or spec["target_price"] is not None
        or spec["target_strategy"] is not None
        or spec["is_any_version"] is not None
        or spec["has_set_code_update"]
        or spec["has_collector_number_update"]
        or spec["finish"] is not None
        or spec["notify_mm_stock"] is not None
        or spec["notify_ck_stock"] is not None
        or spec["notify_scg_stock"] is not None
        or spec["notify_csi_stock"] is not None
        or spec["notify_gsg_stock"] is not None
        or spec["notify_tof_stock"] is not None
        or spec["notify_mp_stock"] is not None
    )


def _execute_modify_watchlist(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """
    Modifies existing WatchlistItem records for `user` (tags, target_price, scope, finish, alerts)
    without creating new watchlist items.
    """
    default_spec, err = _extract_watchlist_modification_spec(args)
    if err:
        return {"error": err}

    action = (args.get("action") or "").strip().lower()
    filter_tag = (
        args.get("filter_tag")
        or args.get("current_tag")
        or args.get("from_tag")
        or args.get("match_tag")
        or ""
    )
    filter_tag = filter_tag.strip() if isinstance(filter_tag, str) else ""
    if not filter_tag and default_spec["implied_filter_tags"]:
        filter_tag = default_spec["implied_filter_tags"][0]

    if action == "rename_tag" and not filter_tag:
        return {"error": "rename_tag requires 'filter_tag' (or 'from_tag') to specify the existing tag to rename."}

    untagged_only = _parse_optional_bool(args.get("untagged_only")) is True
    filter_set_code = (args.get("filter_set_code") or "").strip().upper()
    filter_finish = (args.get("filter_finish") or "").strip().lower()

    # Extract explicit ID selectors
    requested_ids: list[int] = []
    for id_list_key in ("card_ids", "item_ids", "watchlist_ids"):
        raw_list = args.get(id_list_key)
        if isinstance(raw_list, list):
            for cid in raw_list:
                try:
                    cid_int = int(cid)
                    if cid_int not in requested_ids:
                        requested_ids.append(cid_int)
                except (ValueError, TypeError):
                    pass

    for single_id_key in ("card_id", "item_id", "id", "watchlist_id"):
        if args.get(single_id_key) is not None:
            try:
                cid_int = int(args[single_id_key])
                if cid_int not in requested_ids:
                    requested_ids.append(cid_int)
            except (ValueError, TypeError):
                pass

    # Extract per-card dict entries from args['cards'] vs string card selectors
    dict_entries: list[dict[str, Any]] = []
    string_args: dict[str, Any] = {}
    raw_cards = args.get("cards")
    if isinstance(raw_cards, list):
        str_cards = []
        for entry in raw_cards:
            if isinstance(entry, dict):
                entry_spec, entry_err = _extract_watchlist_modification_spec(entry, defaults=default_spec)
                if entry_err:
                    return {"error": entry_err}
                dict_entries.append({
                    "raw": entry,
                    "spec": entry_spec,
                })
            elif isinstance(entry, str) and entry.strip():
                str_cards.append(entry)
        if str_cards:
            string_args["cards"] = str_cards
    elif isinstance(raw_cards, str) and raw_cards.strip():
        string_args["cards"] = raw_cards

    for key in ("card_names", "card_name", "text"):
        val = args.get(key)
        if val is not None:
            string_args[key] = val

    # Support semicolon-delimited strings in card_name / cards / card_names
    string_card_entries: list[dict[str, Any]] = []
    if string_args:
        expanded_strings: list[str] = []
        for key in ("cards", "card_names", "card_name"):
            val = string_args.get(key)
            if isinstance(val, list):
                for s in val:
                    if isinstance(s, str) and ";" in s:
                        expanded_strings.extend([p.strip() for p in s.split(";") if p.strip()])
                    elif isinstance(s, str) and s.strip():
                        expanded_strings.append(s.strip())
            elif isinstance(val, str) and ";" in val and "\n" not in val:
                expanded_strings.extend([p.strip() for p in val.split(";") if p.strip()])
            elif isinstance(val, str) and val.strip():
                expanded_strings.append(val.strip())

        parse_input = {}
        if expanded_strings:
            parse_input["cards"] = expanded_strings
        if string_args.get("text"):
            parse_input["text"] = string_args["text"]

        if parse_input:
            string_card_entries = _parse_card_input_list(parse_input)

    has_explicit_selector = bool(
        requested_ids or dict_entries or string_card_entries or filter_tag or untagged_only
    )
    select_by_remove_tags = False
    if not has_explicit_selector:
        if default_spec["tag_mode"] == "remove_specific" and default_spec["remove_tag_names"]:
            select_by_remove_tags = True
        else:
            return {
                "error": (
                    "Specify which watchlist items to modify using 'card_ids', 'cards', 'card_name', "
                    "'text', 'filter_tag', 'untagged_only', or pass 'remove_tag' with a tag name."
                )
            }

    if not _spec_has_any_change(default_spec) and not any(_spec_has_any_change(d["spec"]) for d in dict_entries):
        return {
            "error": (
                "No modifications specified. Provide at least one field to update "
                "(e.g. 'tag', 'add_tag', 'remove_tag', 'clear_tag', 'target_price', "
                "'set_code', 'finish', or stock alert toggles)."
            )
        }

    user_targets = (
        WatchlistItem.query.filter_by(user_id=user.id, is_active=True)
        .order_by(WatchlistItem.id.asc())
        .all()
    )
    targets_by_id = {t.id: t for t in user_targets}

    def _item_matches_filters(
        item: WatchlistItem,
        f_tag: str = filter_tag,
        f_untagged: bool = untagged_only,
        f_set: str = filter_set_code,
        f_finish: str = filter_finish,
    ) -> bool:
        if f_untagged:
            if item.tag and item.tag.strip():
                return False
        elif f_tag:
            if (item.tag or "").strip().lower() != f_tag.lower():
                return False
        if f_set:
            if f_set == "ANY":
                if not item.is_any_version:
                    return False
            elif (item.set_code or "").upper() != f_set:
                return False
        if f_finish and f_finish != "any":
            if (item.finish or "nonfoil").lower() != f_finish:
                return False
        return True

    targets_to_modify: dict[int, tuple[WatchlistItem, dict[str, Any]]] = {}
    not_found: list[Any] = []

    # 1. Explicit IDs
    for cid in requested_ids:
        target = targets_by_id.get(cid)
        if target:
            targets_to_modify[target.id] = (target, default_spec)
        else:
            not_found.append(cid)

    # 2. Per-card dict objects
    for d_entry in dict_entries:
        raw = d_entry["raw"]
        d_spec = d_entry["spec"]
        raw_id = raw.get("id") or raw.get("card_id") or raw.get("watchlist_id")
        if raw_id is not None:
            try:
                cid = int(raw_id)
                target = targets_by_id.get(cid)
                if target:
                    targets_to_modify[target.id] = (target, d_spec)
                else:
                    not_found.append(cid)
            except (ValueError, TypeError):
                not_found.append(raw_id)
            continue

        c_name = (raw.get("card_name") or raw.get("name") or "").strip()
        if not c_name:
            continue
        clean_name = normalize_card_name(c_name)
        d_f_set = (raw.get("filter_set_code") or filter_set_code or "").strip().upper()
        d_f_fin = (raw.get("filter_finish") or filter_finish or "").strip().lower()
        d_f_tag = (raw.get("filter_tag") or filter_tag or "").strip()

        matched_for_dict = [
            t for t in user_targets
            if card_names_match(t.name, clean_name)
            and _item_matches_filters(t, f_tag=d_f_tag, f_untagged=untagged_only, f_set=d_f_set, f_finish=d_f_fin)
        ]
        if matched_for_dict:
            for t in matched_for_dict:
                targets_to_modify[t.id] = (t, d_spec)
        else:
            not_found.append(c_name)

    # 3. String card names
    for s_entry in string_card_entries:
        clean_name = s_entry["clean_name"]
        alias_name = s_entry.get("alias_name") or ""
        raw_label = s_entry.get("raw_query") or clean_name
        s_set = (s_entry.get("set_code") or filter_set_code or "").strip().upper()

        matched_for_str = [
            t for t in user_targets
            if (
                card_names_match(t.name, clean_name)
                or (alias_name and card_names_match(t.name, alias_name))
            )
            and _item_matches_filters(t, f_tag=filter_tag, f_untagged=untagged_only, f_set=s_set, f_finish=filter_finish)
        ]
        if matched_for_str:
            for t in matched_for_str:
                if t.id not in targets_to_modify:
                    targets_to_modify[t.id] = (t, default_spec)
        else:
            not_found.append(raw_label)

    # 4. Filter-based or global tag-removal selection when no explicit IDs/names given
    if not requested_ids and not dict_entries and not string_card_entries:
        if select_by_remove_tags:
            remove_lower = {t.lower() for t in default_spec["remove_tag_names"]}
            for t in user_targets:
                current_tag = (t.tag or "").strip().lower()
                if current_tag and current_tag in remove_lower and _item_matches_filters(
                    t, f_tag="", f_untagged=False, f_set=filter_set_code, f_finish=filter_finish
                ):
                    targets_to_modify[t.id] = (t, default_spec)
        elif filter_tag or untagged_only:
            for t in user_targets:
                if _item_matches_filters(t):
                    targets_to_modify[t.id] = (t, default_spec)

    modified_records: list[dict[str, Any]] = []
    unchanged_items: list[WatchlistItem] = []
    touched_items: list[WatchlistItem] = []

    for item, spec in targets_to_modify.values():
        changes: dict[str, dict[str, Any]] = {}

        # Apply tag changes
        old_tag = item.tag
        tag_mode = spec["tag_mode"]
        if tag_mode == "set":
            new_tag = spec["tag_value"]
            if (old_tag or None) != new_tag:
                changes["tag"] = {"from": old_tag, "to": new_tag}
                item.tag = new_tag
        elif tag_mode == "clear":
            if old_tag is not None:
                changes["tag"] = {"from": old_tag, "to": None}
                item.tag = None
        elif tag_mode == "remove_specific":
            if old_tag and old_tag.strip().lower() in {n.lower() for n in spec["remove_tag_names"]}:
                changes["tag"] = {"from": old_tag, "to": None}
                item.tag = None

        # Apply target_price / target_strategy
        if spec["clear_target_price"]:
            if item.target_price is not None:
                changes["target_price"] = {"from": item.target_price, "to": None}
                item.target_price = None
        elif spec["target_price"] is not None:
            if item.target_price != spec["target_price"]:
                changes["target_price"] = {"from": item.target_price, "to": spec["target_price"]}
                item.target_price = spec["target_price"]
        elif spec["target_strategy"] is not None:
            base_price = item.market_price or item.median_price
            if base_price and base_price > 0:
                discount = 0.80 if "great" in spec["target_strategy"] else 0.90
                new_tp = round(float(base_price) * discount, 2)
                if item.target_price != new_tp:
                    changes["target_price"] = {"from": item.target_price, "to": new_tp}
                    item.target_price = new_tp

        # Apply scope / set_code / collector_number
        if spec["is_any_version"] is True:
            if item.set_code is not None:
                changes["set_code"] = {"from": item.set_code, "to": None}
                item.set_code = None
            if item.collector_number is not None:
                changes["collector_number"] = {"from": item.collector_number, "to": None}
                item.collector_number = None
        else:
            if spec["has_set_code_update"]:
                new_sc = spec["set_code"]
                if item.set_code != new_sc:
                    changes["set_code"] = {"from": item.set_code, "to": new_sc}
                    item.set_code = new_sc
                if new_sc is None and item.collector_number is not None:
                    changes["collector_number"] = {"from": item.collector_number, "to": None}
                    item.collector_number = None
            if spec["has_collector_number_update"] and not (spec["has_set_code_update"] and spec["set_code"] is None):
                new_cn = spec["collector_number"]
                if item.collector_number != new_cn:
                    changes["collector_number"] = {"from": item.collector_number, "to": new_cn}
                    item.collector_number = new_cn

        # Apply finish
        if spec["finish"] is not None and (item.finish or "nonfoil") != spec["finish"]:
            changes["finish"] = {"from": item.finish, "to": spec["finish"]}
            item.finish = spec["finish"]

        # Apply vendor stock notification flags
        for nk in ("notify_mm_stock", "notify_ck_stock", "notify_scg_stock", "notify_csi_stock", "notify_gsg_stock", "notify_tof_stock", "notify_mp_stock"):
            if spec[nk] is not None and bool(getattr(item, nk)) != spec[nk]:
                changes[nk] = {"from": bool(getattr(item, nk)), "to": spec[nk]}
                setattr(item, nk, spec[nk])

        touched_items.append(item)
        if changes:
            modified_records.append({"item": item, "changes": changes})
        else:
            unchanged_items.append(item)

    db.session.commit()

    if touched_items:
        _batch_enrich_watchlist_binder_status(user.id, touched_items)

    active_tags = sorted({
        t.tag.strip()
        for t in WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
        if t.tag and t.tag.strip()
    })

    if not touched_items:
        msg = "No matching watchlist items found to modify."
    elif modified_records:
        msg = f"Modified {len(modified_records)} watchlist item(s)" + (f" ({len(unchanged_items)} unchanged)" if unchanged_items else "") + "."
    else:
        msg = f"Matched {len(unchanged_items)} watchlist item(s), but no values changed."

    resp: dict[str, Any] = {
        "success": True,
        "matched_count": len(touched_items),
        "modified_count": len(modified_records),
        "unchanged_count": len(unchanged_items),
        "not_found_count": len(not_found),
        "not_found": not_found,
        "changes": [
            {"id": r["item"].id, "name": r["item"].name, "changes": r["changes"]}
            for r in modified_records
        ],
        "modified_items": [r["item"].to_dict() for r in modified_records],
        "unchanged_items": [i.to_dict() for i in unchanged_items],
        "active_tags": active_tags,
        "message": msg,
    }
    if len(touched_items) == 1:
        resp["item"] = touched_items[0].to_dict()

    return resp


def _evaluate_single_card_deck_fit(card_name: str, raw_query: str, user: User, decks: list[DeckAnalysis], owned_cards: list[UserInventoryCard], add_analyses: list[CardAddAnalysis]) -> dict[str, Any]:
    card_lower = card_name.lower()
    matching_owned = [c for c in owned_cards if card_names_match(c.name, card_name)]

    deck_matches = []
    in_any_deck = False

    for d in decks:
        parsed_cards = d.get_parsed_cards()
        in_deck_card = next(
            (c for c in parsed_cards if card_names_match(c.get("name") or "", card_name)),
            None,
        )
        if in_deck_card:
            in_any_deck = True

        analysis = d.get_analysis()
        card_rating = None
        for r in analysis.get("card_ratings", []):
            if card_names_match(r.get("name") or r.get("card_name") or "", card_name):
                card_rating = r
                break

        upgrades = d.get_upgrades()
        upgrade_mention = None
        if isinstance(upgrades, dict):
            for tier_key, tier_val in upgrades.items():
                if isinstance(tier_val, list):
                    for u in tier_val:
                        if isinstance(u, dict):
                            add_name = (u.get("add") or u.get("card_name") or u.get("name") or "").strip()
                            cut_name = (u.get("cut") or u.get("replace") or "").strip()
                            if card_names_match(add_name, card_name) or card_names_match(cut_name, card_name):
                                upgrade_mention = {"tier": tier_key, "entry": u}
                                break

        deck_matches.append({
            "deck_id": d.id,
            "deck_name": d.deck_name,
            "commander_name": d.commander_name,
            "color_identity": d.get_color_identity_list(),
            "archetype": d.archetype,
            "power_level": d.power_level,
            "already_in_deck": bool(in_deck_card),
            "quantity_in_deck": in_deck_card.get("quantity", 1) if in_deck_card else 0,
            "ai_rating_in_deck": card_rating,
            "upgrade_recommendation": upgrade_mention,
        })

    prior_evaluations = []
    for ca in add_analyses:
        for c in ca.get_cards():
            if card_names_match(c.get("name") or "", card_name):
                prior_evaluations.append({
                    "analysis_id": ca.id,
                    "title": ca.title,
                    "created_at": ca.created_at.isoformat() if ca.created_at else None,
                    "analysis": ca.get_analysis(),
                })
                break

    return {
        "query": raw_query,
        "card_name": card_name,
        "owned_copies": sum(c.quantity for c in matching_owned),
        "in_any_deck": in_any_deck,
        "inventory_entries": [c.to_dict(include_metadata=False) for c in matching_owned],
        "decks_evaluated": len(deck_matches),
        "deck_fit_breakdown": deck_matches,
        "prior_card_add_evaluations": prior_evaluations,
    }


def _execute_check_card_deck_fit(user: User, args: dict[str, Any]) -> dict[str, Any]:
    extracted_items = _parse_card_input_list(args)
    if not extracted_items:
        legacy_name = (args.get("card_name") or "").strip()
        if legacy_name:
            extracted_items = [{"raw_query": legacy_name, "clean_name": normalize_card_name(legacy_name), "quantity": 1}]

    if not extracted_items:
        return {"error": "card_name is required (or pass 'cards' array / 'text')."}

    # Load decks and inventory once
    deck_id = args.get("deck_id")
    query_str = (args.get("query") or "").strip()

    q = DeckAnalysis.query.filter_by(user_id=user.id)
    if deck_id is not None:
        q = q.filter_by(id=int(deck_id))
    elif query_str:
        q = q.filter(
            db.or_(
                DeckAnalysis.deck_name.ilike(f"%{query_str}%"),
                DeckAnalysis.commander_name.ilike(f"%{query_str}%"),
            )
        )
    decks = q.order_by(DeckAnalysis.updated_at.desc()).all()
    owned_cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
    add_analyses = CardAddAnalysis.query.filter_by(user_id=user.id).order_by(CardAddAnalysis.created_at.desc()).limit(20).all()

    # 1. Single card query without batch wrapper
    if len(extracted_items) == 1 and not args.get("cards") and not args.get("card_names"):
        first = extracted_items[0]
        res = _evaluate_single_card_deck_fit(first["clean_name"], first["raw_query"], user, decks, owned_cards, add_analyses)
        return res

    # 2. Batch cards query
    results = []
    for item in extracted_items:
        c_res = _evaluate_single_card_deck_fit(item["clean_name"], item["raw_query"], user, decks, owned_cards, add_analyses)
        results.append(c_res)

    return {
        "total_cards_evaluated": len(results),
        "decks_count": len(decks),
        "cards": results,
        "results": results,
    }


def _execute_upload_inventory(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """
    Bulk uploads / imports cards into user's collection inventory (UserInventoryCard).
    Accepts:
    - gdrive_url: Google Drive CSV share link
    - csv_content: ManaBox CSV string
    - text: Decklist text or TCGplayer purchase order text
    - cards: List of card dicts or card name strings
    - mode: 'merge' (default) or 'replace'
    """
    mode = (args.get("mode") or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        mode = "merge"

    default_binder = (args.get("binder_name") or "").strip()
    default_condition = (args.get("condition") or "Near Mint").strip()
    default_foil = (args.get("foil") or "normal").strip().lower()
    if default_foil not in ("normal", "foil", "etched"):
        default_foil = "normal"

    from inventory_parser import ManaBoxInventoryParser, InventoryParseError
    from inventory_manager import InventoryManager

    csv_content = ""
    gdrive_url = (args.get("gdrive_url") or "").strip()

    if gdrive_url:
        try:
            csv_content = ManaBoxInventoryParser.download_gdrive_csv(gdrive_url)
            user.inventory_gdrive_url = gdrive_url
            db.session.commit()
        except InventoryParseError as e:
            return {"error": f"Google Drive download error: {str(e)}"}
        except Exception as e:
            logger.error(f"MCP upload_inventory GDrive error: {e}", exc_info=True)
            return {"error": f"Failed to download Google Drive CSV: {str(e)}"}
    elif args.get("csv_content"):
        csv_content = str(args["csv_content"]).strip()

    parsed_cards: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    if csv_content:
        try:
            parsed = ManaBoxInventoryParser.parse(csv_content)
            parsed_cards = parsed.get("valid_cards", [])
            errors = parsed.get("errors", [])
        except InventoryParseError as e:
            return {"error": f"CSV parse error: {str(e)}"}
        except Exception as e:
            return {"error": f"Failed to parse CSV: {str(e)}"}
    else:
        # Check text or cards array via _parse_card_input_list
        raw_items = _parse_card_input_list(args)
        if not raw_items:
            return {"error": "No cards, decklist text, CSV content, or Google Drive URL provided to upload."}

        for item in raw_items:
            c_name = item.get("clean_name") or normalize_card_name(item.get("raw_query") or "")
            if not c_name:
                continue
            parsed_cards.append({
                "name": c_name,
                "raw_name": item.get("raw_query") or c_name,
                "set_code": (item.get("set_code") or "").upper().strip(),
                "set_name": item.get("set_name") or "",
                "collector_number": str(item.get("collector_number") or "").strip(),
                "scryfall_id": item.get("scryfall_id"),
                "quantity": max(1, int(item.get("quantity", 1) or 1)),
                "foil": item.get("foil") or default_foil,
                "condition": item.get("condition") or default_condition,
                "language": item.get("language") or "en",
                "purchase_price": item.get("purchase_price"),
                "binder_name": item.get("binder_name") or default_binder,
            })

    if not parsed_cards:
        return {"error": "No valid cards could be parsed from input.", "errors": errors}

    inv_mgr = InventoryManager()
    import_result = inv_mgr.import_inventory(
        user_id=user.id,
        parsed_cards=parsed_cards,
        mode=mode,
    )

    # Automatically remove matching WatchlistItem rows when importing a TCGplayer order manifest
    watchlist_removed_names: list[str] = []
    text_arg = args.get("text")
    is_tcg_order_text = False
    if isinstance(text_arg, str) and text_arg.strip():
        try:
            from tcgplayer_parser import TCGPlayerPurchaseParser, extract_parenthetical_alias
            is_tcg_order_text = TCGPlayerPurchaseParser.is_likely_tcgplayer_manifest(text_arg)
        except Exception:
            is_tcg_order_text = False

    if is_tcg_order_text:
        from tcgplayer_parser import extract_parenthetical_alias
        user_targets = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
        if user_targets:
            candidate_names = []
            for pc in parsed_cards:
                if pc.get("name"):
                    candidate_names.append(pc["name"])
                alias = extract_parenthetical_alias(pc.get("raw_name") or "")
                if alias:
                    candidate_names.append(alias)
            for target in user_targets:
                if any(card_names_match(cand, target.name) for cand in candidate_names):
                    watchlist_removed_names.append(target.name)
                    target.inactivate(reason="purchased")
            if watchlist_removed_names:
                db.session.commit()

    msg = f"Successfully imported {len(parsed_cards)} cards into inventory ({mode} mode)."
    if watchlist_removed_names:
        msg += f" Removed {len(watchlist_removed_names)} matching card(s) from watchlist."

    return {
        "success": True,
        "mode": mode,
        "cards_parsed_count": len(parsed_cards),
        "added_count": import_result.get("added_count", 0),
        "updated_count": import_result.get("updated_count", 0),
        "total_cards_quantity": import_result.get("total_cards", 0),
        "unique_cards_count": import_result.get("unique_cards", 0),
        "total_collection_value_usd": import_result.get("total_value", 0.0),
        "watchlist_removed_count": len(watchlist_removed_names),
        "watchlist_removed_names": watchlist_removed_names,
        "errors": errors,
        "message": msg,
    }


def _execute_upload_decks(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """
    Bulk uploads or imports Commander decks into user's Deck Vault.
    Accepts:
    - urls: list of deck URLs (ManaBox, Moxfield, Archidekt, Scryfall, MTGGoldfish)
    - url: single deck URL
    - decks: list of deck objects ({deck_name, commander, url, text, csv_content, cards, is_pauper})
    - text / csv_content: decklist text or CSV
    - deck_name, commander_name, is_pauper: metadata for single deck import
    """
    from deck_parser import DeckParser, DeckParseError
    from deck_analyzer import DeckAnalyzer
    from providers.scryfall import ScryfallProvider

    raw_urls: list[str] = []
    if args.get("urls") and isinstance(args["urls"], list):
        raw_urls.extend([str(u).strip() for u in args["urls"] if str(u).strip()])
    if args.get("url") and isinstance(args["url"], str) and args["url"].strip():
        raw_urls.append(args["url"].strip())

    deck_objects = args.get("decks") if isinstance(args.get("decks"), list) else []

    scryfall = ScryfallProvider()
    analyzer = DeckAnalyzer(scryfall_provider=scryfall)

    imported_decks: list[DeckAnalysis] = []
    failed_items: list[dict[str, Any]] = []

    # 1. Process URL imports
    for url in raw_urls:
        try:
            parsed = DeckParser.parse(url, source_type="auto")
            card_names = [c["name"] for c in parsed.get("cards", [])]
            scryfall_map, _ = scryfall.get_cards_collection(card_names)

            enriched_cards = []
            for c in parsed.get("cards", []):
                cname = normalize_card_name(c["name"])
                meta = scryfall_map.get(cname.lower(), {})
                if not meta:
                    for k in get_card_match_keys(cname):
                        if k in scryfall_map:
                            meta = scryfall_map[k]
                            break

                img_uri = meta.get("image_uri") or meta.get("small_image_uri") or c.get("image_uri")
                art_crop = meta.get("art_crop_uri") or img_uri
                price_usd = meta.get("prices", {}).get("usd") or c.get("price_usd")
                card_cmc = meta.get("cmc") if meta.get("cmc") is not None else (c.get("cmc") if c.get("cmc") is not None else 0)

                enriched_cards.append({
                    "name": cname,
                    "quantity": c.get("quantity", 1),
                    "section": c.get("section", "mainboard"),
                    "set_code": c.get("set_code") or meta.get("set_code", ""),
                    "collector_number": c.get("collector_number") or meta.get("collector_number", ""),
                    "image_uri": img_uri,
                    "small_image_uri": meta.get("small_image_uri") or img_uri,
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
                })

            cmdr_art = parsed.get("commander_art")
            if not cmdr_art:
                for cmd_name in parsed.get("commander", []):
                    clean_cmd = normalize_card_name(cmd_name)
                    cmd_meta = scryfall_map.get(clean_cmd.lower(), {})
                    if cmd_meta.get("art_crop_uri") or cmd_meta.get("image_uri"):
                        cmdr_art = cmd_meta.get("art_crop_uri") or cmd_meta.get("image_uri")
                        break

            is_pauper_flag = bool(parsed.get("is_pauper") or parsed.get("deck_format") == "pauper_commander")
            analyzed = analyzer.analyze({
                "deck_name": parsed.get("deck_name") or "Commander Deck",
                "commander": parsed.get("commander", []),
                "commander_art": cmdr_art,
                "cards": enriched_cards,
                "source_type": parsed.get("source_type", "url"),
                "raw_text": parsed.get("raw_text", ""),
                "is_pauper": is_pauper_flag,
                "deck_format": "pauper_commander" if is_pauper_flag else "commander",
            })

            stats = analyzed.get("stats", {})
            cmdr_name = ", ".join(analyzed.get("commander", [])) or "Commander"
            color_id_str = ",".join(stats.get("color_identity", []))

            entry = DeckAnalysis(
                user_id=user.id,
                deck_name=analyzed.get("deck_name", "Commander Deck"),
                commander_name=cmdr_name,
                commander_art=cmdr_art,
                source_url=url,
                source_type=parsed.get("source_type", "url"),
                raw_decklist=parsed.get("raw_text", ""),
                cards_data=json.dumps(analyzed.get("cards", [])),
                stats_json=json.dumps(stats),
                total_cards=analyzed.get("total_cards", 100),
                total_value=stats.get("total_value"),
                avg_cmc=stats.get("avg_cmc"),
                color_identity=color_id_str,
                is_pauper=is_pauper_flag,
                deck_format="pauper_commander" if is_pauper_flag else "commander",
            )
            db.session.add(entry)
            imported_decks.append(entry)
        except Exception as e:
            logger.warning(f"MCP upload_decks error for URL {url}: {e}")
            failed_items.append({"source": url, "error": str(e)})

    # 2. Process deck objects or raw text/csv
    if deck_objects:
        candidate_decks = deck_objects
    elif args.get("text") or args.get("csv_content"):
        candidate_decks = [{
            "deck_name": args.get("deck_name") or "Commander Deck",
            "commander_name": args.get("commander_name"),
            "text": args.get("text"),
            "csv_content": args.get("csv_content"),
            "is_pauper": args.get("is_pauper"),
        }]
    else:
        candidate_decks = []

    for dobj in candidate_decks:
        try:
            d_source = dobj.get("text") or dobj.get("csv_content") or dobj.get("url") or ""
            d_cards = dobj.get("cards")
            is_pauper_val = dobj.get("is_pauper")

            if d_source:
                parsed = DeckParser.parse(d_source, source_type="auto", is_pauper=is_pauper_val)
            elif d_cards and isinstance(d_cards, list):
                parsed = {
                    "deck_name": dobj.get("deck_name") or "Commander Deck",
                    "commander": [dobj["commander_name"]] if dobj.get("commander_name") else [],
                    "cards": [{"name": (c.get("name") if isinstance(c, dict) else str(c)), "quantity": (c.get("quantity", 1) if isinstance(c, dict) else 1)} for c in d_cards],
                    "total_cards": sum((c.get("quantity", 1) if isinstance(c, dict) else 1) for c in d_cards),
                    "source_type": "object",
                    "raw_text": "",
                    "is_pauper": bool(is_pauper_val),
                }
            else:
                continue

            if dobj.get("deck_name"):
                parsed["deck_name"] = dobj["deck_name"]
            if dobj.get("commander_name"):
                parsed["commander"] = [dobj["commander_name"]]

            card_names = [c["name"] for c in parsed.get("cards", [])]
            scryfall_map, _ = scryfall.get_cards_collection(card_names)

            enriched_cards = []
            for c in parsed.get("cards", []):
                cname = normalize_card_name(c["name"])
                meta = scryfall_map.get(cname.lower(), {})
                if not meta:
                    for k in get_card_match_keys(cname):
                        if k in scryfall_map:
                            meta = scryfall_map[k]
                            break

                img_uri = meta.get("image_uri") or meta.get("small_image_uri") or c.get("image_uri")
                art_crop = meta.get("art_crop_uri") or img_uri
                price_usd = meta.get("prices", {}).get("usd") or c.get("price_usd")
                card_cmc = meta.get("cmc") if meta.get("cmc") is not None else (c.get("cmc") if c.get("cmc") is not None else 0)

                enriched_cards.append({
                    "name": cname,
                    "quantity": c.get("quantity", 1),
                    "section": c.get("section", "mainboard"),
                    "set_code": c.get("set_code") or meta.get("set_code", ""),
                    "collector_number": c.get("collector_number") or meta.get("collector_number", ""),
                    "image_uri": img_uri,
                    "small_image_uri": meta.get("small_image_uri") or img_uri,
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
                })

            cmdr_art = parsed.get("commander_art")
            if not cmdr_art:
                for cmd_name in parsed.get("commander", []):
                    clean_cmd = normalize_card_name(cmd_name)
                    cmd_meta = scryfall_map.get(clean_cmd.lower(), {})
                    if cmd_meta.get("art_crop_uri") or cmd_meta.get("image_uri"):
                        cmdr_art = cmd_meta.get("art_crop_uri") or cmd_meta.get("image_uri")
                        break

            is_pauper_flag = bool(parsed.get("is_pauper") or parsed.get("deck_format") == "pauper_commander")
            analyzed = analyzer.analyze({
                "deck_name": parsed.get("deck_name") or "Commander Deck",
                "commander": parsed.get("commander", []),
                "commander_art": cmdr_art,
                "cards": enriched_cards,
                "source_type": parsed.get("source_type", "text"),
                "raw_text": parsed.get("raw_text", ""),
                "is_pauper": is_pauper_flag,
                "deck_format": "pauper_commander" if is_pauper_flag else "commander",
            })

            stats = analyzed.get("stats", {})
            cmdr_name = ", ".join(analyzed.get("commander", [])) or "Commander"
            color_id_str = ",".join(stats.get("color_identity", []))

            entry = DeckAnalysis(
                user_id=user.id,
                deck_name=analyzed.get("deck_name", "Commander Deck"),
                commander_name=cmdr_name,
                commander_art=cmdr_art,
                source_url=dobj.get("url"),
                source_type=parsed.get("source_type", "text"),
                raw_decklist=parsed.get("raw_text", ""),
                cards_data=json.dumps(analyzed.get("cards", [])),
                stats_json=json.dumps(stats),
                total_cards=analyzed.get("total_cards", 100),
                total_value=stats.get("total_value"),
                avg_cmc=stats.get("avg_cmc"),
                color_identity=color_id_str,
                is_pauper=is_pauper_flag,
                deck_format="pauper_commander" if is_pauper_flag else "commander",
            )
            db.session.add(entry)
            imported_decks.append(entry)
        except Exception as e:
            logger.warning(f"MCP upload_decks error for object {dobj}: {e}")
            failed_items.append({"source": dobj.get("deck_name") or str(dobj)[:50], "error": str(e)})

    if imported_decks:
        db.session.commit()

    if not imported_decks and failed_items:
        return {
            "error": "Failed to import any Commander decks.",
            "failed_count": len(failed_items),
            "failed": failed_items,
        }

    return {
        "success": True,
        "imported_count": len(imported_decks),
        "failed_count": len(failed_items),
        "decks": [d.to_dict(include_full=False) for d in imported_decks],
        "failed": failed_items,
        "message": f"Successfully imported {len(imported_decks)} Commander deck(s) into your Vault.",
    }


def _execute_reconcile_watchlist(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """
    Bulk removes or reconciles cards from user's watchlist that were acquired/purchased.
    Optionally ingests them into UserInventoryCard if add_to_inventory=True.
    """
    card_ids = args.get("card_ids") if isinstance(args.get("card_ids"), list) else []
    add_to_inventory = bool(args.get("add_to_inventory", False))
    binder_name = (args.get("binder_name") or "Acquired").strip() or "Acquired"
    condition = (args.get("condition") or "Near Mint").strip() or "Near Mint"

    user_targets = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
    if not user_targets:
        return {
            "total_requested": 0,
            "removed_count": 0,
            "inventory_added_count": 0,
            "removed_items": [],
            "message": "Watchlist is currently empty; no items to reconcile.",
        }

    matched_targets: dict[int, WatchlistItem] = {}
    purchased_entries: list[dict[str, Any]] = []

    # 1. Direct card_ids
    if card_ids:
        for cid in card_ids:
            try:
                target = next((t for t in user_targets if t.id == int(cid)), None)
                if target:
                    matched_targets[target.id] = target
                    purchased_entries.append({
                        "name": target.name,
                        "set_code": target.set_code,
                        "collector_number": target.collector_number,
                        "foil": target.finish or "nonfoil",
                        "quantity": 1,
                    })
            except (ValueError, TypeError):
                pass

    # 2. Text / cards input
    extracted_items = _parse_card_input_list(args)
    for item in extracted_items:
        clean_name = item["clean_name"]
        alias_name = item.get("alias_name") or ""
        purchased_entries.append(item)
        for target in user_targets:
            if card_names_match(target.name, clean_name) or (alias_name and card_names_match(target.name, alias_name)):
                matched_targets[target.id] = target

    if not matched_targets and not extracted_items and not card_ids:
        return {"error": "No purchase text, card names, or card_ids provided to reconcile."}

    removed_items_serialized = [t.to_dict() for t in matched_targets.values()]

    # Soft-inactivate watchlist rows (preserving prior configuration and VendorPrice history)
    if matched_targets:
        rec_reason = "acquired" if add_to_inventory else "reconciled"
        for t in matched_targets.values():
            t.inactivate(reason=rec_reason)

    # Ingest into inventory if requested
    inventory_added_count = 0
    if add_to_inventory and purchased_entries:
        from inventory_manager import InventoryManager
        inv_cards = []
        for p in purchased_entries:
            cname = p.get("clean_name") or p.get("raw_query") or p.get("name")
            if not cname:
                continue
            inv_cards.append({
                "name": cname,
                "raw_name": p.get("raw_query") or cname,
                "set_code": p.get("set_code") or "",
                "collector_number": p.get("collector_number") or "",
                "quantity": p.get("quantity", 1),
                "foil": p.get("foil") or "normal",
                "condition": p.get("condition") or condition,
                "binder_name": p.get("binder_name") or binder_name,
            })
        if inv_cards:
            inv_mgr = InventoryManager()
            inv_mgr.import_inventory(user_id=user.id, parsed_cards=inv_cards, mode="merge")
            inventory_added_count = len(inv_cards)

    db.session.commit()

    return {
        "success": True,
        "removed_count": len(matched_targets),
        "removed_items": removed_items_serialized,
        "inventory_added_count": inventory_added_count,
        "message": f"Successfully de-registered {len(matched_targets)} watchlist card(s)." + (f" Ingested {inventory_added_count} item(s) into inventory under '{binder_name}'." if add_to_inventory else ""),
    }


def _execute_manage_tcgplayer_orders(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """Lists tracked TCGplayer orders, imports pasted order text, fetches Gmail order emails, or marks an order complete."""
    from models import TCGPlayerOrder, SystemSetting, utc_now
    from inventory_manager import InventoryManager
    from tcgplayer_parser import (
        TCGPlayerPurchaseParser,
        TCGPlayerEmailFetcher,
        extract_parenthetical_alias,
        compute_package_fingerprint,
        extract_parent_order_number,
    )

    def _auto_remove_watchlist_matches(items_dicts: list[dict[str, Any]]) -> list[str]:
        if not items_dicts:
            return []
        user_targets = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
        if not user_targets:
            return []
        removed_names: list[str] = []
        to_delete: dict[int, WatchlistItem] = {}
        for p in items_dicts:
            c_name = (p.get("card_name") or p.get("name") or "").strip()
            alias_name = extract_parenthetical_alias(p.get("raw_name") or c_name)
            for target in user_targets:
                if (c_name and card_names_match(c_name, target.name)) or (alias_name and card_names_match(alias_name, target.name)):
                    to_delete[target.id] = target
        for target in to_delete.values():
            removed_names.append(target.name)
            target.inactivate(reason="purchased")
        return removed_names

    action = (args.get("action") or "list").strip().lower()
    if action == "import":
        raw_text = (args.get("text") or "").strip()
        if not raw_text:
            return {"error": "Provide 'text' containing a TCGplayer order manifest to import."}
        package_groups = TCGPlayerPurchaseParser.parse_into_packages(raw_text)
        items_dicts = [it.to_dict() for grp in package_groups for it in grp.get("items", [])]
        if not items_dicts:
            return {"error": "No valid TCGplayer card purchases could be parsed from the provided text."}

        inv_mode = (args.get("inventory_mode") or "ordered").strip().lower()
        if inv_mode not in ("ordered", "completed"):
            inv_mode = "ordered"
        dest_binder = (args.get("binder_name") or "Acquired").strip() or "Acquired"
        eff_binder = "Ordered" if inv_mode == "ordered" else dest_binder
        order_status = "ordered" if inv_mode == "ordered" else "completed"
        add_inv = bool(args.get("add_to_inventory", True))

        removed_names = _auto_remove_watchlist_matches(items_dicts)

        created_orders: list[dict[str, Any]] = []
        inv_added = 0
        if add_inv:
            inv_mgr = InventoryManager()
            inv_added = inv_mgr.add_ordered_cards_to_binder(
                user_id=user.id,
                purchased_items=items_dicts,
                binder_name=eff_binder,
            )

        base_ord = f"ORD-{utc_now().strftime('%Y%m%d-%H%M%S')}"
        for idx, grp in enumerate(package_groups, start=1):
            o_items = [it.to_dict() for it in grp.get("items", [])]
            if not o_items:
                continue
            o_num = grp.get("order_number") or (f"{base_ord}-P{idx}" if len(package_groups) > 1 else base_ord)
            p_num = grp.get("parent_order_number") or extract_parent_order_number(o_num)
            fp = grp.get("package_fingerprint") or compute_package_fingerprint(o_items)
            s_name = grp.get("seller") or "TCGplayer Marketplace"
            o_date = grp.get("order_date") or utc_now().strftime("%b %d, %Y")
            total_qty = sum(max(1, int(x.get("quantity") or 1)) for x in o_items)
            existing_ord = TCGPlayerOrder.query.filter_by(
                user_id=user.id,
                order_number=o_num,
                seller_summary=s_name,
            ).first()
            if not existing_ord and fp:
                existing_ord = TCGPlayerOrder.query.filter_by(
                    user_id=user.id,
                    package_fingerprint=fp,
                ).first()
            if existing_ord:
                if not existing_ord.package_fingerprint and fp:
                    existing_ord.package_fingerprint = fp
                if not existing_ord.parent_order_number and p_num:
                    existing_ord.parent_order_number = p_num
                if existing_ord.status != "completed" and order_status == "completed":
                    existing_ord.status = "completed"
                    existing_ord.completed_at = utc_now()
                created_orders.append(existing_ord.to_dict())
            else:
                new_ord = TCGPlayerOrder(
                    user_id=user.id,
                    order_number=o_num,
                    parent_order_number=p_num,
                    package_fingerprint=fp,
                    order_date_str=o_date,
                    seller_summary=s_name,
                    source="mcp_import",
                    status=order_status,
                    target_binder_name=dest_binder,
                    total_quantity=total_qty,
                    unique_cards_count=len(o_items),
                    items_json=json.dumps(o_items),
                    completed_at=utc_now() if order_status == "completed" else None,
                )
                db.session.add(new_ord)
                db.session.flush()
                created_orders.append(new_ord.to_dict())

        db.session.commit()
        return {
            "success": True,
            "orders": created_orders,
            "packages_count": len(created_orders),
            "inventory_added_count": inv_added,
            "binder_name": eff_binder,
            "watchlist_removed_count": len(removed_names),
            "watchlist_removed_names": removed_names,
            "message": f"Imported {len(created_orders)} order package(s) and removed {len(removed_names)} matching card(s) from watchlist.",
        }

    if action == "fetch_gmail":
        email_addr = (SystemSetting.get_val(f"gmail_imap_email_{user.id}") or SystemSetting.get_val("gmail_imap_email") or user.email or "").strip()
        app_pw = (SystemSetting.get_val(f"gmail_imap_app_password_{user.id}") or SystemSetting.get_val("gmail_imap_app_password") or "").strip()
        if not email_addr or not app_pw:
            return {"error": "Gmail IMAP credentials are not configured in Settings."}
        days_back = int(args.get("days_back") or 7)
        fetcher = TCGPlayerEmailFetcher(email_address=email_addr, app_password=app_pw)
        fetch_res = fetcher.fetch_recent_orders(days_back=days_back)
        all_items = fetch_res.get("items") or []
        removed_names = _auto_remove_watchlist_matches(all_items)
        if removed_names:
            db.session.commit()
        return {
            "success": True,
            "orders_found": fetch_res.get("orders_found", 0),
            "total_cards_quantity": fetch_res.get("total_cards_quantity", 0),
            "orders": fetch_res.get("orders", []),
            "watchlist_removed_count": len(removed_names),
            "watchlist_removed_names": removed_names,
            "message": f"Fetched {fetch_res.get('orders_found', 0)} Gmail order(s) and removed {len(removed_names)} matching card(s) from watchlist.",
        }

    if action == "complete":
        order_id = args.get("order_id")
        order_number = (args.get("order_number") or "").strip()
        dest_binder = (args.get("binder_name") or "Acquired").strip() or "Acquired"

        order = None
        if order_id is not None:
            order = db.session.get(TCGPlayerOrder, int(order_id))
            if order and order.user_id != user.id:
                order = None
        elif order_number:
            order = TCGPlayerOrder.query.filter_by(user_id=user.id, order_number=order_number).first()

        if not order:
            return {"error": "Tracked TCGplayer order not found."}

        if order.status == "completed":
            return {"success": True, "message": f"Order {order.order_number} is already complete.", "order": order.to_dict()}

        inv_mgr = InventoryManager()
        move_stats = inv_mgr.complete_order_cards_in_binder(
            user_id=user.id,
            order_items=order.get_items(),
            destination_binder=dest_binder,
        )
        order.status = "completed"
        order.target_binder_name = dest_binder
        order.completed_at = utc_now()
        db.session.commit()
        return {
            "success": True,
            "message": f"Completed order {order.order_number} and moved {move_stats['total_quantity_moved']} card(s) from 'Ordered' to '{dest_binder}'.",
            "order": order.to_dict(),
            **move_stats,
        }

    orders = (
        TCGPlayerOrder.query.filter_by(user_id=user.id)
        .order_by(TCGPlayerOrder.created_at.desc())
        .limit(50)
        .all()
    )
    serialized = [o.to_dict() for o in orders]
    return {
        "success": True,
        "orders": serialized,
        "active_orders_count": sum(1 for o in serialized if o.get("is_in_transit", o["status"] in ("ordered", "shipped", "partial"))),
        "completed_orders_count": sum(1 for o in serialized if o["status"] == "completed"),
    }


def _execute_scan_sealed_retailers(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """Scans the user's sealed watchlist items across TCGplayer, Card Kingdom, and Shop app."""
    from deal_engine import DealEngine

    query_str = (args.get("query") or "").strip().lower()
    include_unverified = bool(args.get("include_unverified", False))
    live = bool(args.get("live", True))

    all_items = WatchlistItem.query.filter_by(user_id=user.id, is_active=True).all()
    sealed_items = [i for i in all_items if i.is_sealed]
    if query_str:
        sealed_items = [i for i in sealed_items if query_str in (i.name or "").lower()]

    if not sealed_items:
        return {
            "success": True,
            "count": 0,
            "deals_found": 0,
            "items": [],
            "message": "No matching sealed watchlist items found.",
        }

    engine = DealEngine() if live else None
    rows: list[dict[str, Any]] = []

    for item in sealed_items:
        if live and engine is not None:
            try:
                engine.poll_sealed_item(item, notify=False, fast_mode=True)
            except Exception as err:
                logger.warning(f"MCP scan_sealed_retailers error polling '{item.name}': {err}")

        tcg_vp = item.get_vendor_price("TCGplayer")
        ck_vp = item.get_vendor_price("Card Kingdom")
        scg_vp = item.get_vendor_price("Star City Games")
        csi_vp = item.get_vendor_price("CoolStuffInc")
        gsg_vp = item.get_vendor_price("Get Some Game")
        mp_vp = item.get_vendor_price("ManaPool")
        trusted_shop_vp = next(
            (v for v in item.vendor_prices if v.vendor_name.startswith("Shop · ")),
            None,
        )
        unverified_shop_vp = next(
            (v for v in item.vendor_prices if v.vendor_name.startswith("Shop (unverified) · ")),
            None,
        )

        best = item.best_vendor
        row: dict[str, Any] = {
            "id": item.id,
            "name": item.name,
            "target_price": item.target_price,
            "market_price": item.market_price,
            "is_deal": item.is_deal,
            "lowest_trusted_price": item.lowest_in_stock_price,
            "best_vendor": best.vendor_name if best else None,
            "best_url": best.product_url if best else None,
            "savings_amount": item.savings_amount,
            "savings_percent": item.savings_percent,
            "tcgplayer": tcg_vp.to_dict() if tcg_vp else None,
            "card_kingdom": ck_vp.to_dict() if ck_vp else None,
            "star_city_games": scg_vp.to_dict() if scg_vp else None,
            "coolstuffinc": csi_vp.to_dict() if csi_vp else None,
            "get_some_game": gsg_vp.to_dict() if gsg_vp else None,
            "manapool": mp_vp.to_dict() if mp_vp else None,
            "shop_trusted": trusted_shop_vp.to_dict() if trusted_shop_vp else None,
        }
        if include_unverified:
            row["shop_unverified"] = unverified_shop_vp.to_dict() if unverified_shop_vp else None
        rows.append(row)

    # Rank active deals first (highest savings %), then closest to target / lowest vs market
    def _sort_key(r: dict[str, Any]):
        if r["is_deal"]:
            return (0, -(r["savings_percent"] or 0.0), r["lowest_trusted_price"] or 999999.0)
        low = r["lowest_trusted_price"]
        tgt = r["target_price"]
        if low is not None and tgt and tgt > 0:
            return (1, (low - tgt) / tgt, low)
        return (2, 9999.0, low if low is not None else 999999.0)

    rows.sort(key=_sort_key)
    deals_found = sum(1 for r in rows if r["is_deal"])

    return {
        "success": True,
        "count": len(rows),
        "deals_found": deals_found,
        "include_unverified": include_unverified,
        "live": live,
        "items": rows,
    }


def _get_tcg_seller_scanner():
    from flask import current_app, has_app_context
    from providers.tcgplayer_seller_scan import TCGplayerSellerScanner

    if has_app_context():
        scanner = getattr(current_app, "tcgplayer_seller_scanner", None)
        if scanner is not None:
            return scanner
    return TCGplayerSellerScanner()


def _execute_scan_tcgplayer_seller(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """Scans a TCGplayer seller store by URL/key/saved name or lists saved favorite sellers."""
    from flask import current_app, has_app_context
    from providers.tcgplayer_seller_scan import SellerNotFoundError, build_user_scout_context

    raw_seller = str(args.get("seller") or args.get("seller_key") or args.get("url") or "").strip()
    if not raw_seller:
        saved = (
            SavedTcgSeller.query.filter_by(user_id=user.id)
            .order_by(SavedTcgSeller.last_scanned_at.desc(), SavedTcgSeller.created_at.desc())
            .all()
        )
        return {
            "success": True,
            "saved_sellers": [s.to_dict() for s in saved],
            "count": len(saved),
            "message": "Pass 'seller' (TCGplayer store URL, 8-char sellerKey, or saved seller name) to scan a store.",
        }

    def _f(val: Any, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(val)))
        except (ValueError, TypeError):
            return default

    def _i(val: Any, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(val)))
        except (ValueError, TypeError):
            return default

    limit_per_bucket = _i(args.get("limit_per_bucket", 25), 25, 1, 100)
    save_seller = bool(args.get("save_seller", False))
    note = args.get("note")

    is_testing = bool(has_app_context() and current_app.config.get("TESTING", False))
    options = {
        "min_discount_pct": _f(args.get("min_discount_pct", 10.0), 10.0, 0.0, 80.0),
        "min_market": _f(args.get("min_market", 1.0), 1.0, 0.0, 500.0),
        "include_sealed": bool(args.get("include_sealed", False)),
        "include_value": bool(args.get("include_value", False)),
        "include_deck_upgrades": bool(args.get("include_deck_upgrades", True)),
        "include_watchlist": bool(args.get("include_watchlist", True)),
        "include_commander_staples": bool(args.get("include_commander_staples", True)),
        "creature_type": str(args.get("creature_type") or "").strip()[:40],
        "exclude_owned": bool(args.get("exclude_owned", True)),
        "exclude_owned_all": bool(args.get("exclude_owned_all", False)),
        "allow_mp": bool(args.get("allow_mp", False)),
        "english_only": bool(args.get("english_only", True)),
        "force_refresh": bool(args.get("force_refresh", False)),
        "use_cache": not is_testing,
        "max_products": _i(args.get("max_products", 10000), 10000, 50, 25000),
    }

    ctx = build_user_scout_context(user.id)
    scanner = _get_tcg_seller_scanner()

    try:
        result = scanner.scan_seller_value(
            raw_seller,
            watchlist_items=ctx["watchlist_items"],
            owned_map=ctx["owned_map"],
            deck_upgrades=ctx["deck_upgrades"],
            saved_sellers=ctx["saved_sellers"],
            decks_missing_upgrades=ctx["decks_missing_upgrades"],
            options=options,
        )
    except SellerNotFoundError as exc:
        return {"error": str(exc)}

    s_meta = result["seller"]
    s_key = s_meta["sellerKey"]
    saved_row = SavedTcgSeller.query.filter_by(user_id=user.id, seller_key=s_key).first()
    if saved_row is None and save_seller:
        saved_row = SavedTcgSeller(user_id=user.id, seller_key=s_key)
        db.session.add(saved_row)
    if saved_row is not None:
        saved_row.seller_name = s_meta.get("sellerName") or saved_row.seller_name
        saved_row.store_url = s_meta.get("storeUrl") or saved_row.store_url
        if save_seller and note is not None and str(note).strip():
            saved_row.note = str(note).strip()[:255]
        saved_row.seller_rating = s_meta.get("sellerRating")
        saved_row.seller_sales = s_meta.get("sellerSales")
        saved_row.is_direct = bool(s_meta.get("directSeller"))
        saved_row.is_gold = bool(s_meta.get("goldSeller"))
        saved_row.is_certified_shop = bool(s_meta.get("certifiedShop"))
        saved_row.last_scanned_at = utc_now()
        saved_row.last_summary_json = json.dumps(result["summary"])
        db.session.commit()

    return {
        "success": True,
        "seller": s_meta,
        "isSaved": saved_row is not None,
        "summary": result["summary"],
        "cartSummary": result["cartSummary"],
        "storeStats": result["storeStats"],
        "limitPerBucket": limit_per_bucket,
        "watchlistHits": result["watchlistHits"][:limit_per_bucket],
        "deckUpgrades": result["deckUpgrades"][:limit_per_bucket],
        "commanderStaples": result["commanderStaples"][:limit_per_bucket],
        "creatureTypePicks": result["creatureTypePicks"][:limit_per_bucket],
        "valuePicks": result["valuePicks"][:limit_per_bucket],
        "sealedPicks": result["sealedPicks"][:limit_per_bucket],
    }


def _execute_find_tcgplayer_combined_carts(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """Finds TCGplayer sellers carrying both wanted sealed products and watchlist singles."""
    from providers.tcgplayer_seller_scan import build_user_scout_context

    def _i(val: Any, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(val)))
        except (ValueError, TypeError):
            return default

    def _f(val: Any, default: float, lo: float, hi: float) -> float:
        try:
            return max(lo, min(hi, float(val)))
        except (ValueError, TypeError):
            return default

    tolerance = str(args.get("price_tolerance_mode", "decent_10")).strip().lower()
    if tolerance not in ("decent_10", "market_0", "great_minus_10", "target_only", "flex_20"):
        tolerance = "decent_10"

    options = {
        "min_sealed": _i(args.get("min_sealed", 1), 1, 1, 10),
        "min_singles": _i(args.get("min_singles", 1), 1, 1, 20),
        "price_tolerance_mode": tolerance,
        "sealed_min_discount_pct": _f(args.get("sealed_min_discount_pct", 0.0), 0.0, 0.0, 80.0),
        "tag_filter": str(args.get("tag_filter", "all") or "all").strip(),
        "allow_mp": bool(args.get("allow_mp", False)),
        "english_only": bool(args.get("english_only", True)),
        "exclude_owned": bool(args.get("exclude_owned", False)),
        "max_sellers": _i(args.get("max_sellers", 20), 20, 1, 40),
    }

    ctx = build_user_scout_context(user.id)
    scanner = _get_tcg_seller_scanner()
    return scanner.find_combined_carts(
        watchlist_items=ctx["watchlist_items"],
        options=options,
    )


def _execute_optimize_tag_buyout(user: User, args: dict[str, Any]) -> dict[str, Any]:
    """Finds the lowest-landed-cost way to buy out all active singles under a Watchlist tag."""
    from providers.tcgplayer_seller_scan import build_user_scout_context
    from tag_buyout_optimizer import TagBuyoutOptimizer

    tag = str(args.get("tag", "") or "").strip()
    if not tag:
        return {"success": False, "error": "Parameter 'tag' is required."}

    tolerance = str(args.get("price_tolerance_mode", "smart_50") or "smart_50").strip().lower()
    if tolerance not in ("smart_50", "no_cap", "flex_20", "decent_10", "market_0"):
        tolerance = "smart_50"

    consolidation_mode = str(args.get("consolidation_mode", "balanced") or "balanced").strip().lower()
    if consolidation_mode not in ("balanced", "tight", "fewest", "cheapest"):
        consolidation_mode = "balanced"

    max_packages = None
    if args.get("max_packages") is not None:
        try:
            mp = int(args["max_packages"])
            if 1 <= mp <= 15:
                max_packages = mp
        except (TypeError, ValueError):
            pass

    ctx = build_user_scout_context(user.id)
    saved_keys = [s.seller_key for s in ctx.get("saved_sellers", []) if getattr(s, "seller_key", None)]
    scanner = _get_tcg_seller_scanner()
    optimizer = TagBuyoutOptimizer(lot_provider=scanner.lot_provider)

    overrides = args.get("shipping_overrides")
    if not isinstance(overrides, dict):
        overrides = None

    return optimizer.optimize(
        watchlist_items=ctx["watchlist_items"],
        tag=tag,
        dedicated_stores=overrides,
        include_dedicated_sites=bool(args.get("include_dedicated_sites", True)),
        include_tcgplayer=bool(args.get("include_tcgplayer", True)),
        include_tcg_direct=bool(args.get("include_tcg_direct", True)),
        live_refresh_dedicated=bool(args.get("live_refresh_dedicated", False)),
        exclude_owned=bool(args.get("exclude_owned", False)),
        allow_mp=bool(args.get("allow_mp", False)),
        english_only=bool(args.get("english_only", True)),
        price_tolerance_mode=tolerance,
        consolidation_mode=consolidation_mode,
        max_packages=max_packages,
        saved_seller_keys=saved_keys,
    )


TOOL_HANDLERS = {
    "get_inventory_summary": _execute_get_inventory_summary,
    "check_inventory_cards": _execute_check_inventory_cards,
    "check_cards_in_inventory": _execute_check_inventory_cards,
    "batch_check_inventory": _execute_check_inventory_cards,
    "search_inventory": _execute_search_inventory,
    "get_watchlist": _execute_get_watchlist,
    "search_watchlist": _execute_get_watchlist,
    "query_watchlist": _execute_get_watchlist,
    "list_watchlist": _execute_get_watchlist,
    "get_watchlist_summary": _execute_get_watchlist,
    "get_active_deals": _execute_get_active_deals,
    "get_deck_analyses": _execute_get_deck_analyses,
    "get_deck_cards": _execute_get_deck_cards,
    "search_card_prices": _execute_search_card_prices,
    "bulk_search_card_prices": _execute_search_card_prices,
    "add_to_watchlist": _execute_add_to_watchlist,
    "add_cards_to_watchlist": _execute_add_to_watchlist,
    "bulk_add_to_watchlist": _execute_add_to_watchlist,
    "modify_watchlist": _execute_modify_watchlist,
    "update_watchlist": _execute_modify_watchlist,
    "edit_watchlist": _execute_modify_watchlist,
    "tag_watchlist": _execute_modify_watchlist,
    "update_watchlist_tags": _execute_modify_watchlist,
    "modify_watchlist_tags": _execute_modify_watchlist,
    "check_card_deck_fit": _execute_check_card_deck_fit,
    "bulk_check_card_deck_fit": _execute_check_card_deck_fit,
    "upload_inventory": _execute_upload_inventory,
    "add_to_inventory": _execute_upload_inventory,
    "bulk_upload_inventory": _execute_upload_inventory,
    "import_inventory": _execute_upload_inventory,
    "upload_decks": _execute_upload_decks,
    "import_decks": _execute_upload_decks,
    "bulk_import_decks": _execute_upload_decks,
    "save_deck": _execute_upload_decks,
    "reconcile_watchlist": _execute_reconcile_watchlist,
    "remove_from_watchlist": _execute_reconcile_watchlist,
    "bulk_remove_watchlist": _execute_reconcile_watchlist,
    "reconcile_purchases": _execute_reconcile_watchlist,
    "manage_tcgplayer_orders": _execute_manage_tcgplayer_orders,
    "get_tcgplayer_orders": _execute_manage_tcgplayer_orders,
    "complete_tcgplayer_order": _execute_manage_tcgplayer_orders,
    "scan_sealed_retailers": _execute_scan_sealed_retailers,
    "scan_tcgplayer_seller": _execute_scan_tcgplayer_seller,
    "scout_tcgplayer_seller": _execute_scan_tcgplayer_seller,
    "scan_seller_value": _execute_scan_tcgplayer_seller,
    "find_tcgplayer_combined_carts": _execute_find_tcgplayer_combined_carts,
    "combined_tcgplayer_carts": _execute_find_tcgplayer_combined_carts,
    "find_combined_carts": _execute_find_tcgplayer_combined_carts,
    "optimize_tag_buyout": _execute_optimize_tag_buyout,
    "buyout_tag": _execute_optimize_tag_buyout,
    "plan_tag_buyout": _execute_optimize_tag_buyout,
    "optimize_watchlist_tag": _execute_optimize_tag_buyout,
}


def execute_mcp_tool(user: User, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Executes a named Chimera MCP tool for the given User and returns an MCP CallToolResult dict.
    """
    handler = TOOL_HANDLERS.get(tool_name)
    if not handler:
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"error": f"Unknown tool: '{tool_name}'"}),
                }
            ],
            "isError": True,
        }

    try:
        result_payload = handler(user, arguments or {})
        is_error = bool(isinstance(result_payload, dict) and "error" in result_payload and len(result_payload) == 1)
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(result_payload, indent=2, default=str),
                }
            ],
            "isError": is_error,
        }
    except Exception as exc:
        logger.error(f"Error executing MCP tool '{tool_name}': {exc}", exc_info=True)
        try:
            db.session.rollback()
        except Exception:
            pass
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"error": f"Tool execution error: {str(exc)}"}),
                }
            ],
            "isError": True,
        }


def handle_mcp_jsonrpc_message(
    message: dict[str, Any],
    user: User,
) -> dict[str, Any] | None:
    """
    Processes a single JSON-RPC 2.0 MCP message and returns a JSON-RPC 2.0 response dict
    (or None if the message is a JSON-RPC notification without an 'id').
    """
    if not isinstance(message, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object."},
        }

    method = message.get("method")
    msg_id = message.get("id")
    params = message.get("params") or {}
    is_notification = "id" not in message

    # Notifications (e.g. notifications/initialized, notifications/cancelled) produce no response
    if is_notification or (isinstance(method, str) and method.startswith("notifications/")):
        return None

    if method == "initialize":
        requested_version = params.get("protocolVersion")
        negotiated_version = (
            requested_version
            if requested_version in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": negotiated_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {
                    "name": MCP_SERVER_NAME,
                    "version": MCP_SERVER_VERSION,
                },
                "instructions": (
                    "Chimera MTG Market Surveillance & Collection Intelligence MCP Server. "
                    "Use these tools to quickly check single or batch card inventory ownership with check_inventory_cards, "
                    "search card details with search_inventory, inspect collection totals with get_inventory_summary, "
                    "check watched single-card prices and active retail deals across TCGplayer, "
                    "Mighty Meeple, eBay, MicroCenter, and Best Buy, inspect Commander deck "
                    "analyses and upgrade recommendations, or add and modify watchlist cards and tags."
                ),
            },
        }

    if method == "ping":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {},
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "tools": MCP_TOOLS,
            },
        }

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        if not tool_name:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Missing required parameter: 'name'."},
            }
        tool_result = execute_mcp_tool(user, tool_name, arguments)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": tool_result,
        }

    if method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"resources": []},
        }

    if method == "prompts/list":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "prompts": [
                    {
                        "name": "chimera_daily_briefing",
                        "description": "Summarize active MTG deals, watchlist alerts, and collection highlights.",
                        "arguments": [],
                    }
                ]
            },
        }

    if method == "prompts/get":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "description": "Chimera MTG Daily Briefing Prompt",
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                "Please check my active MTG deals using get_active_deals and summarize "
                                "my collection status using get_inventory_summary."
                            ),
                        },
                    }
                ],
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {
            "code": -32601,
            "message": f"Method not found: '{method}'",
        },
    }


def handle_mcp_payload(payload: Any, user: User) -> tuple[Any, int]:
    """
    Handles either a single JSON-RPC 2.0 request object or a batch list of objects.
    Returns (response_body_or_None, http_status_code).
    """
    if isinstance(payload, list):
        if not payload:
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: empty batch."},
            }, 400
        responses = []
        for item in payload:
            resp = handle_mcp_jsonrpc_message(item, user)
            if resp is not None:
                responses.append(resp)
        if not responses:
            return None, 202
        return responses, 200

    resp = handle_mcp_jsonrpc_message(payload, user)
    if resp is None:
        return None, 202
    return resp, 200


def run_stdio_server():
    """
    Runs the Chimera MCP Server over standard input/output (stdio) for local CLI / Antigravity usage.
    """
    from app import create_app

    flask_app = create_app()
    with flask_app.app_context():
        admin_email = flask_app.config.get("ADMIN_EMAIL", "")
        user = None
        if admin_email:
            user = User.query.filter(db.func.lower(User.email) == admin_email.lower()).first()
        if not user:
            user = User.query.filter_by(is_admin=True).order_by(User.id.asc()).first()
        if not user:
            user = User.query.order_by(User.id.asc()).first()
        if not user:
            user = User(email=admin_email or "admin@chimera.local", name="Chimera Admin", is_admin=True, is_active=True)
            user.ensure_api_token()
            db.session.add(user)
            db.session.commit()

        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
                sys.stdout.write(json.dumps(err_resp) + "\n")
                sys.stdout.flush()
                continue

            resp_body, _ = handle_mcp_payload(msg, user)
            if resp_body is not None:
                sys.stdout.write(json.dumps(resp_body) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        run_stdio_server()
    else:
        print("Chimera MCP Server module. Run with `--stdio` for stdio mode or access `/mcp` via Flask/Cloud Run.")
