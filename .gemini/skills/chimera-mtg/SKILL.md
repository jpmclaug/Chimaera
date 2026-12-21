---
name: chimera-mtg
description: Query and manage the Chimaera Magic: The Gathering database (card inventory, surveillance watchlist, active retail deals, and Commander deck analyses) via the Chimaera Model Context Protocol (MCP) server locally or on Google Cloud Run.
---

# Chimaera MTG Database & MCP Skill

Use this skill when the user asks questions about their Magic: The Gathering collection inventory, tracked watchlist singles, active price deals (TCGplayer, Mighty Meeple, eBay, MicroCenter, Best Buy), or saved Commander deck analyses in **Chimaera**.

## Available MCP Tools

The Chimaera MCP engine ([chimera_mcp.py](file:///c:/Users/jpmcl/Python%20Development/Chimera/chimera_mcp.py)) exposes 19 tools with full bulk upload and batch input support:

1. `get_inventory_summary(top_n=15)`: Returns total card quantity, unique printings, total USD market value, foil breakdown, binder breakdown, color identity distribution, and top valuable cards.
2. `check_inventory_cards(cards, card_names, card_name, text, csv_content, binder_name, include_details, match_mode)`: Fast batch or single ownership verification across inventory.
3. `search_inventory(query, set_code, foil, condition, binder_name, type_line, color_identity, min_price, limit)`: Searches owned cards in `UserInventoryCard`. Automatically routes bulk card inputs to `check_inventory_cards`.
4. `upload_inventory(cards, card_names, card_name, text, csv_content, gdrive_url, mode="merge", binder_name, condition, foil)`: Bulk uploads or imports cards into collection inventory from lists, decklists, ManaBox CSV, or Google Drive link.
5. `get_watchlist(query, cards, card_names, card_name, text, tag, tags, untagged_only, deals_only, in_stock_only, mm_in_stock_only, ck_in_stock_only, scg_in_stock_only, csi_in_stock_only, in_binder, color, card_type, finish, min_price, max_price, sort_by, group_by, include_vendor_details, limit=500)`: Lists monitored cards on the user's `WatchlistItem` registry with baseline market and statistical vendor median prices, individual vendor quotes (TCGplayer, Card Kingdom, Star City Games, CoolStuffInc, Mighty Meeple, eBay), deal statuses, inventory ownership, portfolio summary metrics, or sort/filter/group by price, tag, color, or type. Up to 1000 items (default 500) to return full watchlists. Aliases: `search_watchlist`, `query_watchlist`, `list_watchlist`, `get_watchlist_summary`.
6. `get_active_deals(category="all")`: Returns active deals across single-card watchlists, MicroCenter Charlotte (`MicrocenterItem`), and Best Buy (`BestBuyItem`).
7. `get_deck_analyses(deck_id, deck_ids, query, queries, include_cards)`: Lists saved Commander decks or retrieves full AI tactical breakdowns, card ratings, stats, and upgrades for single or multiple decks.
8. `get_deck_cards(query, queries, deck_id, deck_ids, group_by_type)`: Returns all cards in one or multiple Commander decks categorized by card type and formatted as clean text decklists.
9. `upload_decks(urls, url, decks, text, csv_content, deck_name, commander_name, is_pauper)`: Bulk imports or saves Commander decks into the Vault from ManaBox/Moxfield/Archidekt/Scryfall URLs, text decklists, or CSV exports.
10. `search_card_prices(cards, card_names, card_name, text, csv_content, set_code)`: Queries live Scryfall pricing for a single card or bulk list of cards, cross-referencing inventory ownership and watchlist status.
11. `add_to_watchlist(cards, card_names, card_name, text, csv_content, target_price, target_strategy, set_code, finish, tag)`: Bulk adds or updates cards on the surveillance watchlist from card arrays, decklists, or CSV.
12. `modify_watchlist(card_ids, card_id, cards, card_names, card_name, text, filter_tag, untagged_only, filter_set_code, filter_finish, action, tag, add_tag, remove_tag, remove_tags, clear_tag, target_price, clear_target_price, target_strategy, set_code, collector_number, is_any_version, finish, notify_mm_stock, notify_ck_stock, notify_scg_stock, notify_csi_stock)`: Modifies existing watchlist cards without creating duplicates—supports adding/setting, renaming, and removing/clearing tags, as well as updating target prices, printing scope, finish, and stock alerts. Aliases: `update_watchlist`, `edit_watchlist`, `tag_watchlist`, `update_watchlist_tags`, `modify_watchlist_tags`.
13. `reconcile_watchlist(text, cards, card_names, card_name, card_ids, add_to_inventory, binder_name, condition)`: Bulk removes acquired cards from watchlist using TCGplayer order text, card lists, or IDs, with optional collection inventory ingestion.
14. `check_card_deck_fit(cards, card_names, card_name, text, csv_content, deck_id, query)`: Evaluates how one or multiple candidate cards fit across the user's saved Commander decks, checking ownership, current inclusion, and upgrade recommendations.
15. `manage_tcgplayer_orders(action, order_id, binder_name)`: Inspects or completes tracked TCGplayer purchase orders.
16. `scan_sealed_retailers(query, include_unverified, live)`: Sweeps watched sealed MTG products across TCGplayer, Card Kingdom, Star City Games, CoolStuffInc, and Shopify Global Catalog.
17. `scan_tcgplayer_seller(seller, min_discount_pct=10.0, min_market=1.0, include_sealed=True, include_value=True, include_deck_upgrades=True, exclude_owned=True, save_seller=False, note, limit_per_bucket=25)`: Scans a TCGplayer seller storefront (URL, 8-char key, or saved seller name) for watchlist hits, Commander deck upgrades, pure below-market singles, and below-market/watched sealed products while excluding owned cards (or lists saved sellers when `seller` is omitted).
18. `find_tcgplayer_combined_carts(min_sealed=1, min_singles=1, price_tolerance_mode="decent_10", sealed_min_discount_pct=0.0, tag_filter="all", max_sellers=20)`: Finds TCGplayer sellers carrying both wanted sealed products and watchlist singles for single-cart consolidated shipping.
19. `optimize_tag_buyout(tag, include_dedicated_sites=True, include_tcgplayer=True, include_tcg_direct=True, shipping_overrides, live_refresh_dedicated=False, exclude_owned=False, allow_mp=False, english_only=True, price_tolerance_mode="smart_50", max_packages)`: Finds the lowest-landed-cost way to buy out all active singles under a Watchlist tag across dedicated MTG retailers (Card Kingdom, Star City Games, CoolStuffInc, Mighty Meeple), multiple TCGplayer sellers, or a hybrid combo.

## Connecting via Google Cloud Run (Gemini Mobile App & Connected Apps)

1. Deploy Chimaera to Google Cloud Run (using the project's `Dockerfile`).
2. Visit `https://<your-cloud-run-service>.run.app/gemini-hub` and copy your **Authenticated MCP URL**:
   ```text
   https://<your-cloud-run-service>.run.app/mcp?token=<YOUR_API_TOKEN>
   ```
3. In `gemini.google.com` -> **Settings** -> **Connected Apps** -> **Custom apps** -> **Add a custom app**, enter the URL and name it `Chimera`.
4. In the **Gemini Mobile App**, mention `@Chimera` in any prompt.

## Local CLI / Stdio Invocation

To run the MCP server locally over stdio:
```bash
python chimera_mcp.py --stdio
```
