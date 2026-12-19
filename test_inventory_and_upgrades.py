"""
Comprehensive Test Suite for ManaBox Inventory CSV Ingestion & Dual-Tier Deck Upgrade Engine.
"""

import json
import unittest
from unittest.mock import MagicMock, patch
from app import create_app
from models import db, User, AllowedEmail, DeckAnalysis, UserInventoryCard
from inventory_parser import ManaBoxInventoryParser, InventoryParseError
from inventory_manager import InventoryManager
from deck_upgrade_engine import DualTierUpgradeEngine, COMMANDER_BANNED_CARDS, CURATED_UPGRADES
from providers.scryfall import ScryfallProvider
from card_classifier import MTGCardClassifier
from gdrive_picker import DriveClient, DrivePickerError, SHEET_MIME, MAX_DOWNLOAD_BYTES


class InventoryAndUpgradeTestSuite(unittest.TestCase):
    """Tests for ManaBox parser, collection manager, allocation tracking, and dual-tier upgrade engine."""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "jpmclaug@gmail.com",
        })
        cls.client = cls.app.test_client()

        with cls.app.app_context():
            db.create_all()

    def login_as(self, email="vault_tester@chimera.local", is_admin=False):
        """Authenticates client as test user."""
        with self.app.app_context():
            allowed = AllowedEmail.get_by_email(email)
            if not allowed:
                allowed = AllowedEmail(email=email, is_admin=is_admin, notes="Test User", added_by="TestSuite")
                db.session.add(allowed)
                db.session.commit()
            user = User.query.filter_by(email=email).first()
            if not user:
                user = User(email=email, name="VaultTester", is_admin=is_admin, is_active=True)
                db.session.add(user)
                db.session.commit()

            with self.client.session_transaction() as sess:
                sess["user_id"] = user.id
                sess["user_email"] = user.email
                sess["is_admin"] = user.is_admin
            return user

    def setUp(self):
        with self.app.app_context():
            UserInventoryCard.query.delete()
            DeckAnalysis.query.delete()
            db.session.commit()

    # ----------------------------------------------------------------------
    # 1. ManaBox Parser & Normalization Tests
    # ----------------------------------------------------------------------

    def test_parser_standard_manabox_csv(self):
        """Tests parsing clean ManaBox CSV export with all standard headers."""
        csv_text = (
            "Binder Name,Name,Set code,Set name,Collector number,Foil,Rarity,Quantity,Scryfall ID,Purchase price,Condition,Language\n"
            "Commander Binder,Sol Ring,C21,Commander 2021,263,normal,uncommon,2,test-id-1,1.50,Near Mint,en\n"
            "Commander Binder,Arcane Signet,ELD,Throne of Eldraine,331,foil,common,1,test-id-2,2.00,Near Mint,en\n"
            "Traders,Swords to Plowshares,EMA,Eternal Masters,32,normal,rare,3,test-id-3,2.50,Lightly Played,en\n"
        )
        res = ManaBoxInventoryParser.parse(csv_text)
        self.assertEqual(len(res["valid_cards"]), 3)
        self.assertEqual(len(res["errors"]), 0)
        self.assertEqual(res["total_quantity"], 6)
        self.assertEqual(res["unique_names"], 3)

        first = res["valid_cards"][0]
        self.assertEqual(first["name"], "Sol Ring")
        self.assertEqual(first["set_code"], "C21")
        self.assertEqual(first["collector_number"], "263")
        self.assertEqual(first["quantity"], 2)
        self.assertEqual(first["foil"], "normal")
        self.assertEqual(first["purchase_price"], 1.50)

        second = res["valid_cards"][1]
        self.assertEqual(second["name"], "Arcane Signet")
        self.assertEqual(second["foil"], "foil")

    def test_parser_dfc_name_normalization(self):
        """Tests double-faced cards (DFCs) with various slash conventions normalize to ' // '."""
        csv_text = (
            "Name,Quantity,Set code\n"
            "Delver of Secrets/Insectile Aberration,1,ISD\n"
            "Bala Ged Recovery // Bala Ged Sanctuary,2,ZNR\n"
            "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki *F*,1,NEO\n"
        )
        res = ManaBoxInventoryParser.parse(csv_text)
        self.assertEqual(len(res["valid_cards"]), 3)
        self.assertEqual(res["valid_cards"][0]["name"], "Delver of Secrets // Insectile Aberration")
        self.assertEqual(res["valid_cards"][1]["name"], "Bala Ged Recovery // Bala Ged Sanctuary")
        self.assertEqual(res["valid_cards"][2]["name"], "Fable of the Mirror-Breaker // Reflection of Kiki-Jiki")

    def test_parser_malformed_rows_error_reporting(self):
        """Tests that malformed rows generate actionable error details with 1-indexed row numbers."""
        csv_text = (
            "Name,Quantity,Set code\n"
            "Sol Ring,1,C21\n"
            ",2,EMA\n"  # Row 3: Missing card name
            "Demonic Tutor,-1,UMA\n"  # Row 4: Negative quantity
            "Counterspell,abc,MH2\n"  # Row 5: Non-numeric quantity
            "Cyclonic Rift,1,RTR\n"
        )
        res = ManaBoxInventoryParser.parse(csv_text)
        self.assertEqual(len(res["valid_cards"]), 2)  # Sol Ring and Cyclonic Rift
        self.assertEqual(len(res["errors"]), 3)

        err_rows = [e["row"] for e in res["errors"]]
        self.assertEqual(err_rows, [3, 4, 5])
        self.assertIn("Card name is empty", res["errors"][0]["error"])
        self.assertIn("Quantity must be greater than zero", res["errors"][1]["error"])
        self.assertIn("Non-numeric quantity", res["errors"][2]["error"])

    def test_parser_missing_required_header(self):
        """Tests that missing 'Name' header raises InventoryParseError with actionable feedback."""
        csv_text = "Edition,Collector Number,Quantity\nMH2,123,1\n"
        with self.assertRaises(InventoryParseError) as ctx:
            ManaBoxInventoryParser.parse(csv_text)
        self.assertIn("Missing required 'Name' column", str(ctx.exception))

    # ----------------------------------------------------------------------
    # 2. Inventory Manager & Allocation Telemetry Tests
    # ----------------------------------------------------------------------

    def test_inventory_manager_replace_and_merge_modes(self):
        """Tests importing cards in 'replace' vs 'merge' mode."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({
            "sol ring": {
                "id": "mock-sol-id", "name": "Sol Ring", "mana_cost": "{1}", "cmc": 1.0,
                "type_line": "Artifact", "oracle_text": "{T}: Add {C}{C}.", "colors": [],
                "color_identity": [], "prices": {"usd": "1.75", "usd_foil": "4.50"},
                "image_uri": "https://example.com/sol_ring.jpg"
            },
            "arcane signet": {
                "id": "mock-arcane-id", "name": "Arcane Signet", "mana_cost": "{2}", "cmc": 2.0,
                "type_line": "Artifact", "oracle_text": "{T}: Add one mana of any color in your commander's color identity.",
                "colors": [], "color_identity": [], "prices": {"usd": "1.00"},
                "image_uri": "https://example.com/arcane_signet.jpg"
            }
        }, [])

        manager = InventoryManager(scryfall_provider=mock_scryfall)

        # Batch 1 in Replace Mode
        batch1 = [
            {"name": "Sol Ring", "set_code": "C21", "collector_number": "263", "foil": "normal", "quantity": 1},
            {"name": "Arcane Signet", "set_code": "ELD", "collector_number": "331", "foil": "normal", "quantity": 2},
        ]
        with self.app.app_context():
            res1 = manager.import_inventory(user.id, batch1, mode="replace")
            self.assertEqual(res1["total_cards"], 3)
            self.assertEqual(res1["unique_cards"], 2)

            # Check Scryfall enrichment
            sol_db = UserInventoryCard.query.filter_by(user_id=user.id, name="Sol Ring").first()
            self.assertIsNotNone(sol_db)
            self.assertEqual(sol_db.scryfall_id, "mock-sol-id")
            self.assertEqual(sol_db.price_usd, 1.75)

            # Batch 2 in Merge Mode: Add another Sol Ring (same printing) + 1 new card
            batch2 = [
                {"name": "Sol Ring", "set_code": "C21", "collector_number": "263", "foil": "normal", "quantity": 2},
            ]
            res2 = manager.import_inventory(user.id, batch2, mode="merge")
            self.assertEqual(res2["total_cards"], 5)  # 1 Sol Ring + 2 Arcane Signet + 2 Sol Ring = 5

            sol_updated = UserInventoryCard.query.filter_by(user_id=user.id, name="Sol Ring").first()
            self.assertEqual(sol_updated.quantity, 3)

    def test_cross_deck_allocation_tracking(self):
        """Tests that cards allocated across saved decks are correctly tracked with available copies."""
        user = self.login_as()
        manager = InventoryManager()

        with self.app.app_context():
            # Add 2 physical copies of Cyclonic Rift to inventory
            c1 = UserInventoryCard(
                user_id=user.id, name="Cyclonic Rift", set_code="RTR", quantity=2,
                foil="normal", color_identity="U", price_usd=35.0
            )
            # Add 1 physical copy of Demonic Tutor
            c2 = UserInventoryCard(
                user_id=user.id, name="Demonic Tutor", set_code="UMA", quantity=1,
                foil="normal", color_identity="B", price_usd=40.0
            )
            db.session.add_all([c1, c2])

            # Create Deck A containing 1 Cyclonic Rift and 1 Demonic Tutor
            deck_a = DeckAnalysis(
                user_id=user.id,
                deck_name="Dimir Control",
                commander_name="Talion, the Kindly Lord",
                cards_data=json.dumps([
                    {"name": "Cyclonic Rift", "quantity": 1},
                    {"name": "Demonic Tutor", "quantity": 1},
                ]),
                total_cards=2
            )
            db.session.add(deck_a)
            db.session.commit()

            # Inspect allocation for a new deck (current_deck_id=None)
            allocations = manager.get_user_card_allocations(user.id)
            self.assertEqual(allocations["cyclonic rift"]["total_allocated"], 1)
            self.assertEqual(allocations["demonic tutor"]["total_allocated"], 1)

            summary = manager.get_inventory_summary(user.id)
            cards_map = {c["name"]: c for c in summary["cards"]}

            # Cyclonic Rift: owned 2, allocated 1 -> available 1 (NOT already allocated elsewhere)
            self.assertEqual(cards_map["Cyclonic Rift"]["available_copies"], 1)
            self.assertFalse(cards_map["Cyclonic Rift"]["already_allocated_elsewhere"])

            # Demonic Tutor: owned 1, allocated 1 -> available 0 (already allocated elsewhere)
            self.assertEqual(cards_map["Demonic Tutor"]["available_copies"], 0)
            self.assertTrue(cards_map["Demonic Tutor"]["already_allocated_elsewhere"])

    def test_paginated_inventory_endpoint_and_search(self):
        """Tests /api/inventory/cards pagination, search query, finish filter, and sorting."""
        user = self.login_as()
        manager = InventoryManager()

        with self.app.app_context():
            # Create 15 distinct cards
            cards = [
                {"name": f"Card Alpha {i:02d}", "quantity": i, "foil": "foil" if i % 2 == 0 else "normal", "purchase_price": float(i)}
                for i in range(1, 16)
            ]
            cards.append({"name": "Sol Ring", "quantity": 2, "foil": "normal", "purchase_price": 2.50, "binder_name": "Commander Binder"})
            manager.import_inventory(user.id, cards, mode="replace")

            # 1. Test pagination page 1 (per_page=5)
            resp = self.client.get("/api/inventory/cards?page=1&per_page=5")
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["success"])
            self.assertEqual(data["total_count"], 16)
            self.assertEqual(len(data["cards"]), 5)
            self.assertEqual(data["total_pages"], 4)
            self.assertEqual(data["page"], 1)

            # 2. Test search query
            resp_search = self.client.get("/api/inventory/cards?q=Sol Ring")
            self.assertEqual(resp_search.status_code, 200)
            data_search = resp_search.get_json()
            self.assertEqual(data_search["total_count"], 1)
            self.assertEqual(data_search["cards"][0]["name"], "Sol Ring")

            # 3. Test filter by foil
            resp_foil = self.client.get("/api/inventory/cards?foil=foil")
            data_foil = resp_foil.get_json()
            for c in data_foil["cards"]:
                self.assertIn(c["foil"], ["foil", "etched"])

            # 4. Test fast telemetry
            telem = manager.get_collection_telemetry(user.id)
            self.assertEqual(telem["unique_cards"], 16)
            self.assertGreater(telem["total_cards"], 16)
            self.assertGreater(telem["total_value"], 0.0)

    # ----------------------------------------------------------------------
    # 3. Dual-Tier Upgrade Engine Tests
    # ----------------------------------------------------------------------

    def test_upgrade_engine_isolates_owned_swaps_and_respects_color_identity(self):
        """Tests that owned cards generate zero-cost swaps and never violate color identity or legality."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            # Inventory contains:
            # - Swords to Plowshares (White - NOT legal in a Simic deck)
            # - Cyclonic Rift (Blue - Legal in Simic)
            # - Arcane Signet (Colorless - Legal in Simic)
            # - Black Lotus (BANNED in Commander)
            inv_cards = [
                UserInventoryCard(user_id=user.id, name="Swords to Plowshares", color_identity="W", quantity=1),
                UserInventoryCard(user_id=user.id, name="Cyclonic Rift", color_identity="U", quantity=1),
                UserInventoryCard(user_id=user.id, name="Arcane Signet", color_identity="", quantity=1),
                UserInventoryCard(user_id=user.id, name="Black Lotus", color_identity="", quantity=1),
            ]
            db.session.add_all(inv_cards)
            db.session.commit()

            # Simic Commander Deck (Colors: G, U)
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Simic Ramp",
                commander_name="Arixmethes, Slumbering Isle",
                color_identity="G,U",
                cards_data=json.dumps([
                    {"name": "Cancel", "quantity": 1, "cmc": 3, "type_line": "Instant"},
                    {"name": "Manalith", "quantity": 1, "cmc": 3, "type_line": "Artifact"},
                ]),
                total_cards=2
            )
            db.session.add(deck)
            db.session.commit()

            allocations = {}
            results = engine.generate_upgrades(deck, inv_cards, allocations)

            owned_names = [u["card_in"] for u in results["owned_swaps"]]

            # 1. Cyclonic Rift and Arcane Signet should be suggested
            self.assertIn("Cyclonic Rift", owned_names)
            self.assertIn("Arcane Signet", owned_names)

            # 2. Swords to Plowshares (White) must NOT be suggested in a Green/Blue deck
            self.assertNotIn("Swords to Plowshares", owned_names)

            # 3. Black Lotus is banned and must NEVER be suggested
            self.assertNotIn("Black Lotus", owned_names)
            for item in results["all_shopping_cards"]:
                self.assertNotIn(item["name"].lower(), COMMANDER_BANNED_CARDS)

    def test_upgrade_engine_budget_brackets_and_wishlist_export(self):
        """Tests that shopping list organizes cards into < $3, $3-$15, and > $15 brackets and exports."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({
            "counterspell": {"prices": {"usd": "1.50"}},
            "beast within": {"prices": {"usd": "2.00"}},
            "heroic intervention": {"prices": {"usd": "8.50"}},
            "rhystic study": {"prices": {"usd": "38.00"}},
        }, [])

        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        deck = DeckAnalysis(
            deck_name="Simic Test",
            commander_name="Arixmethes, Slumbering Isle",
            color_identity="G,U",
            cards_data=json.dumps([{"name": "Forest", "quantity": 1}]),
            total_cards=1
        )

        results = engine.generate_upgrades(deck, user_inventory=[], allocations={})
        brackets = results["shopping_list"]

        # Verify budget brackets exist
        self.assertIn("budget", brackets)
        self.assertIn("moderate", brackets)
        self.assertIn("high_impact", brackets)

        # Test ManaBox CSV Wishlist Export
        sample_acquisitions = [
            {"name": "Rhystic Study"},
            {"name": "Heroic Intervention"},
        ]
        csv_export = DualTierUpgradeEngine.generate_manabox_wishlist_export(sample_acquisitions, format_type="csv")
        self.assertIn("Name,Quantity,Foil,Condition,Language,Binder Name", csv_export)
        self.assertIn("Rhystic Study,1,normal,Near Mint,en,Wishlist", csv_export)

        text_export = DualTierUpgradeEngine.generate_manabox_wishlist_export(sample_acquisitions, format_type="text")
        self.assertIn("1 Rhystic Study", text_export)
        self.assertIn("1 Heroic Intervention", text_export)

    # ----------------------------------------------------------------------
    # 4. API Endpoints & Apply-Swap Tests
    # ----------------------------------------------------------------------

    def test_api_inventory_upload_and_error_handling(self):
        """Tests /api/inventory/upload with valid and malformed rows."""
        self.login_as()

        valid_csv = (
            "Name,Quantity,Set code,Foil\n"
            "Sol Ring,1,C21,normal\n"
            "Arcane Signet,2,ELD,foil\n"
        )
        resp = self.client.post("/api/inventory/upload", data={"csv_content": valid_csv, "mode": "replace"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added_count"], 2)
        self.assertEqual(data["errors_count"], 0)

        # Upload malformed CSV
        bad_csv = (
            "Name,Quantity,Set code\n"
            ",1,MH2\n"  # missing name
            "Demonic Tutor,not_a_number,UMA\n"  # invalid quantity
        )
        resp_bad = self.client.post("/api/inventory/upload", data={"csv_content": bad_csv, "mode": "replace"})
        self.assertEqual(resp_bad.status_code, 400)
        err_data = resp_bad.get_json()
        self.assertIn("errors", err_data)
        self.assertEqual(len(err_data["errors"]), 2)

    def test_api_deck_apply_swap(self):
        """Tests that /api/deck/<id>/apply-swap slots in owned card, removes cut card, and recalculates stats."""
        user = self.login_as()

        with self.app.app_context():
            # Add Arcane Signet to user's binder
            card = UserInventoryCard(
                user_id=user.id,
                name="Arcane Signet",
                set_code="ELD",
                collector_number="331",
                quantity=1,
                cmc=2.0,
                mana_cost="{2}",
                type_line="Artifact",
                price_usd=1.50
            )
            db.session.add(card)

            # Saved deck containing Commander's Sphere (to be cut)
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Artifact Deck",
                commander_name="Urza, Lord High Artificer",
                cards_data=json.dumps([
                    {"name": "Commander's Sphere", "quantity": 1, "cmc": 3.0, "type_line": "Artifact"},
                    {"name": "Island", "quantity": 99, "cmc": 0.0, "type_line": "Basic Land — Island"},
                ]),
                total_cards=100
            )
            db.session.add(deck)
            db.session.commit()
            deck_id = deck.id

        # Execute Apply Swap
        resp = self.client.post(
            f"/api/deck/{deck_id}/apply-swap",
            json={"card_out": "Commander's Sphere", "card_in": "Arcane Signet"}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])

        # Verify database state
        with self.app.app_context():
            updated_deck = db.session.get(DeckAnalysis, deck_id)
            updated_card_names = [c["name"] for c in updated_deck.get_parsed_cards()]
            self.assertIn("Arcane Signet", updated_card_names)
            self.assertNotIn("Commander's Sphere", updated_card_names)
            self.assertEqual(updated_deck.total_cards, 100)

    def test_dfc_bidirectional_swap_and_upgrade_matching(self):
        """Tests that double-faced cards (DFCs) match bidirectionally in upgrades and apply-swap."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            # Inventory has full DFC name: Bala Ged Recovery // Bala Ged Sanctuary
            inv_card = UserInventoryCard(
                user_id=user.id,
                name="Bala Ged Recovery // Bala Ged Sanctuary",
                color_identity="G",
                quantity=1,
                cmc=3.0,
                type_line="Sorcery // Land"
            )
            db.session.add(inv_card)

            # Deck has front face: "Bala Ged Recovery"
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Mono Green",
                commander_name="Titania, Protector of Argoth",
                color_identity="G",
                cards_data=json.dumps([
                    {"name": "Bala Ged Recovery", "quantity": 1, "cmc": 3.0, "type_line": "Sorcery"},
                    {"name": "Forest", "quantity": 99, "cmc": 0.0, "type_line": "Basic Land"}
                ]),
                total_cards=100
            )
            db.session.add(deck)
            db.session.commit()
            deck_id = deck.id

            # Engine should recognize Bala Ged Recovery is already in deck, not suggest it as unowned or duplicate
            res = engine.generate_upgrades(deck, [inv_card], allocations={})
            owned_ins = [u["card_in"] for u in res["owned_swaps"]]
            self.assertNotIn("Bala Ged Recovery // Bala Ged Sanctuary", owned_ins)

        # Now test Apply Swap cutting front face "Bala Ged Recovery" and slotting "Sol Ring"
        with self.app.app_context():
            sol = UserInventoryCard(user_id=user.id, name="Sol Ring", quantity=1, cmc=1.0, type_line="Artifact")
            db.session.add(sol)
            db.session.commit()

        resp = self.client.post(
            f"/api/deck/{deck_id}/apply-swap",
            json={"card_out": "Bala Ged Recovery // Bala Ged Sanctuary", "card_in": "Sol Ring"}
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            updated = db.session.get(DeckAnalysis, deck_id)
            names = [c["name"] for c in updated.get_parsed_cards()]
            self.assertIn("Sol Ring", names)
            self.assertNotIn("Bala Ged Recovery", names)

    def test_colorless_commander_color_identity_enforcement(self):
        """Tests that a colorless commander never receives colored upgrades in binder or shopping list."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            inv_cards = [
                UserInventoryCard(user_id=user.id, name="Counterspell", color_identity="U", quantity=1),
                UserInventoryCard(user_id=user.id, name="Sol Ring", color_identity="", quantity=1),
            ]
            db.session.add_all(inv_cards)

            # Colorless deck (Kozilek, Butcher of Truth)
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Eldrazi Titans",
                commander_name="Kozilek, Butcher of Truth",
                color_identity="",
                cards_data=json.dumps([
                    {"name": "Wastes", "quantity": 100, "cmc": 0.0, "type_line": "Basic Land — Wastes"}
                ]),
                total_cards=100
            )
            db.session.add(deck)
            db.session.commit()

            res = engine.generate_upgrades(deck, inv_cards, allocations={})
            owned_ins = [u["card_in"] for u in res["owned_swaps"]]
            self.assertIn("Sol Ring", owned_ins)
            self.assertNotIn("Counterspell", owned_ins)

            # Shopping list should also be strictly colorless
            for shop_item in res["all_shopping_cards"]:
                for staple in CURATED_UPGRADES:
                    if staple["name"].lower() == shop_item["name"].lower():
                        self.assertEqual(len(staple.get("colors", [])), 0, f"{staple['name']} has colors in a colorless deck!")

    def test_partial_success_upload_with_skipped_rows(self):
        """Tests uploading CSV with valid cards and skipped malformed rows returns 200 with diagnostics."""
        self.login_as()
        mixed_csv = (
            "Name,Quantity,Set code\n"
            "Sol Ring,1,C21\n"
            ",2,EMA\n"  # row 3: missing name
            "Arcane Signet,1,ELD\n"
        )
        resp = self.client.post("/api/inventory/upload", data={"csv_content": mixed_csv, "mode": "replace"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added_count"], 2)
        self.assertEqual(data["errors_count"], 1)
        self.assertEqual(data["errors"][0]["row"], 3)
        self.assertIn("Card name is empty", data["errors"][0]["error"])

    def test_gdrive_file_id_extraction(self):
        """Tests Google Drive file ID extraction across all standard link formats."""
        expected_id = "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms"

        test_urls = [
            f"https://drive.google.com/file/d/{expected_id}/view?usp=sharing",
            f"https://drive.google.com/open?id={expected_id}",
            f"https://docs.google.com/spreadsheets/d/{expected_id}/edit#gid=0",
            f"https://drive.google.com/uc?id={expected_id}&export=download",
            expected_id,  # Raw ID
        ]

        for url in test_urls:
            extracted = ManaBoxInventoryParser.extract_gdrive_file_id(url)
            self.assertEqual(extracted, expected_id, f"Failed extracting ID from {url}")

        self.assertIsNone(ManaBoxInventoryParser.extract_gdrive_file_id(""))
        self.assertIsNone(ManaBoxInventoryParser.extract_gdrive_file_id("invalid-short-id"))

    @patch("requests.Session")
    def test_download_gdrive_csv(self, mock_session_cls):
        """Tests download_gdrive_csv with mock HTTP responses."""
        mock_session = MagicMock()
        mock_session_cls.return_value = mock_session

        sample_csv = "Name,Quantity,Set code\nSol Ring,1,C21\n"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = sample_csv
        mock_resp.content = sample_csv.encode("utf-8")
        mock_resp.cookies = {}
        mock_session.get.return_value = mock_resp

        gdrive_url = "https://drive.google.com/file/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/view"
        content = ManaBoxInventoryParser.download_gdrive_csv(gdrive_url)
        self.assertIn("Sol Ring", content)

        # Test error handling when Google returns an HTML access denied / login page
        html_resp = MagicMock()
        html_resp.status_code = 200
        html_resp.text = "<!DOCTYPE html><html><title>Google Drive - Access Denied</title></html>"
        html_resp.content = html_resp.text.encode("utf-8")
        html_resp.cookies = {}
        mock_session.get.return_value = html_resp

        with self.assertRaises(InventoryParseError) as ctx:
            ManaBoxInventoryParser.download_gdrive_csv(gdrive_url)
        self.assertIn("Anyone with the link can view", str(ctx.exception))

    @patch("inventory_parser.ManaBoxInventoryParser.download_gdrive_csv")
    def test_api_inventory_gdrive_upload_and_persistence(self, mock_download):
        """Tests uploading via Google Drive link saves gdrive_url to user profile and imports cards."""
        user = self.login_as()
        mock_download.return_value = "Name,Quantity,Set code\nCyclonic Rift,1,RTR\nRhystic Study,1,PR"

        gdrive_url = "https://drive.google.com/file/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/view?usp=sharing"
        resp = self.client.post(
            "/api/inventory/upload",
            json={"gdrive_url": gdrive_url, "mode": "replace"}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added_count"], 2)

        # Verify Google Drive URL is persisted to the user record
        with self.app.app_context():
            db_user = db.session.get(User, user.id)
            self.assertEqual(db_user.inventory_gdrive_url, gdrive_url)

    @patch("inventory_parser.ManaBoxInventoryParser.download_gdrive_csv")
    def test_api_inventory_sync_gdrive_endpoint(self, mock_download):
        """Tests /api/inventory/sync-gdrive uses saved Google Drive link to re-sync."""
        user = self.login_as()
        gdrive_url = "https://drive.google.com/file/d/saved-id-12345678901234567890/view"

        with self.app.app_context():
            db_user = db.session.get(User, user.id)
            db_user.inventory_gdrive_url = gdrive_url
            db.session.commit()

        mock_download.return_value = "Name,Quantity,Set code\nSmothering Tithe,1,RNA\n"

        resp = self.client.post("/api/inventory/sync-gdrive", json={"mode": "replace"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added_count"], 1)

        with self.app.app_context():
            cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0].name, "Smothering Tithe")

    def test_inventory_view_renders_upload_modal(self):
        """Tests that /inventory renders uploadModal with Drive Picker or not-configured notice."""
        self.login_as()

        # 1. Unconfigured state
        with patch.dict(self.app.config, {
            "GOOGLE_PICKER_CLIENT_ID": "",
            "GOOGLE_PICKER_API_KEY": "",
            "GOOGLE_PICKER_APP_ID": "",
        }):
            resp = self.client.get("/inventory")
            self.assertEqual(resp.status_code, 200)
            html_text = resp.get_data(as_text=True)

            self.assertIn('<div id="uploadModal"', html_text)
            self.assertIn('id="driveNotConfiguredNotice"', html_text)
            self.assertIn('id="btnStartUpload"', html_text)
            self.assertIn('id="dropZone"', html_text)
            self.assertIn('max-h-[90dvh]', html_text)
            self.assertIn('flex-col', html_text)
            self.assertIn('overflow-y-auto', html_text)
            self.assertIn('id="csvFileInput" class="visually-hidden-file-input"', html_text)
            self.assertIn("onclick=\"this.value = ''\"", html_text)
            self.assertIn('<label for="csvFileInput" id="btnLocalFilePick"', html_text)
            self.assertNotIn('accept=".csv', html_text)
            self.assertNotIn('id="gdriveUrlInput"', html_text)
            self.assertNotIn('<!-- ====================================================================<div id="uploadModal"', html_text)

        # 2. Configured state
        with patch.dict(self.app.config, {
            "GOOGLE_PICKER_CLIENT_ID": "test-client-id.apps.googleusercontent.com",
            "GOOGLE_PICKER_API_KEY": "test-api-key",
            "GOOGLE_PICKER_APP_ID": "1234567890",
        }):
            resp = self.client.get("/inventory")
            self.assertEqual(resp.status_code, 200)
            html_text = resp.get_data(as_text=True)

            self.assertIn('id="btnDrivePicker"', html_text)
            self.assertIn('id="driveShareLinkInput"', html_text)
            self.assertIn('id="savedDriveSyncCard"', html_text)
            self.assertIn('https://accounts.google.com/gsi/client', html_text)
            self.assertIn('https://apis.google.com/js/api.js', html_text)
            self.assertNotIn('id="gdriveUrlInput"', html_text)

        # 3. Server-side Google OAuth configured state (Brave-proof in-app Drive browser)
        with patch.dict(self.app.config, {
            "GOOGLE_CLIENT_ID": "login-client-id.apps.googleusercontent.com",
            "GOOGLE_CLIENT_SECRET": "login-client-secret",
            "GOOGLE_PICKER_CLIENT_ID": "test-client-id.apps.googleusercontent.com",
            "GOOGLE_PICKER_API_KEY": "test-api-key",
            "GOOGLE_PICKER_APP_ID": "1234567890",
        }):
            resp = self.client.get("/inventory")
            self.assertEqual(resp.status_code, 200)
            html_text = resp.get_data(as_text=True)
            self.assertIn('id="btnBrowseDriveInApp"', html_text)
            self.assertIn('id="inAppDriveBrowser"', html_text)
            self.assertIn('id="driveShareLinkInput"', html_text)
            self.assertIn('id="btnDrivePicker"', html_text)

    @patch("gdrive_picker.DriveClient.download_csv_text")
    @patch("gdrive_picker.DriveClient.get_metadata")
    @patch("gdrive_picker.DriveClient.verify_token")
    def test_api_inventory_import_drive_success(self, mock_verify, mock_meta, mock_download):
        """Tests /api/inventory/import-drive imports cards and persists file_id/file_name without storing token."""
        user = self.login_as()
        mock_meta.return_value = {"id": "drive-file-123", "name": "ManaBox_Collection.csv", "mimeType": "text/csv"}
        mock_download.return_value = "Name,Quantity,Set code\nRhystic Study,1,PCY\n"

        with patch.dict(self.app.config, {"GOOGLE_PICKER_CLIENT_ID": "picker-client-id"}):
            resp = self.client.post(
                "/api/inventory/import-drive",
                json={
                    "file_id": "drive-file-123",
                    "file_name": "ManaBox_Collection.csv",
                    "access_token": "ya29.secret-token-never-saved",
                    "mode": "replace",
                },
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added_count"], 1)
        self.assertEqual(data["gdrive_file_id"], "drive-file-123")
        self.assertEqual(data["gdrive_file_name"], "ManaBox_Collection.csv")
        mock_verify.assert_called_once_with("ya29.secret-token-never-saved", "picker-client-id")

        with self.app.app_context():
            db_user = db.session.get(User, user.id)
            self.assertEqual(db_user.inventory_gdrive_file_id, "drive-file-123")
            self.assertEqual(db_user.inventory_gdrive_file_name, "ManaBox_Collection.csv")
            cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0].name, "Rhystic Study")

    @patch("gdrive_picker.DriveClient.verify_token")
    def test_api_inventory_import_drive_token_error(self, mock_verify):
        """Tests /api/inventory/import-drive returns 401 when token verification fails."""
        self.login_as()
        mock_verify.side_effect = DrivePickerError("Google access token audience mismatch.")

        with patch.dict(self.app.config, {"GOOGLE_PICKER_CLIENT_ID": "picker-client-id"}):
            resp = self.client.post(
                "/api/inventory/import-drive",
                json={"file_id": "drive-file-123", "access_token": "bad-token"},
            )

        self.assertEqual(resp.status_code, 401)
        self.assertIn("audience mismatch", resp.get_json()["error"])

    def test_api_inventory_import_drive_reuse_last_no_saved_file(self):
        """Tests reuse_last=True returns 400 when user has no saved Drive file_id."""
        user = self.login_as()
        with self.app.app_context():
            db_user = db.session.get(User, user.id)
            db_user.inventory_gdrive_file_id = None
            db_user.inventory_gdrive_file_name = None
            db.session.commit()

        with patch.dict(self.app.config, {"GOOGLE_PICKER_CLIENT_ID": "picker-client-id"}):
            resp = self.client.post(
                "/api/inventory/import-drive",
                json={"reuse_last": True, "access_token": "ya29.tok"},
            )

        self.assertEqual(resp.status_code, 400)
        self.assertIn("No Google Drive file selected", resp.get_json()["error"])

    @patch("gdrive_picker.DriveClient.download_csv_text")
    @patch("gdrive_picker.DriveClient.get_metadata")
    @patch("gdrive_picker.DriveClient.verify_token")
    def test_api_inventory_import_drive_reuse_last_success(self, mock_verify, mock_meta, mock_download):
        """Tests reuse_last=True uses the saved inventory_gdrive_file_id."""
        user = self.login_as()
        with self.app.app_context():
            db_user = db.session.get(User, user.id)
            db_user.inventory_gdrive_file_id = "saved-drive-id-999"
            db_user.inventory_gdrive_file_name = "Saved.csv"
            db.session.commit()

        mock_meta.return_value = {"id": "saved-drive-id-999", "name": "Saved.csv", "mimeType": "text/csv"}
        mock_download.return_value = "Name,Quantity,Set code\nCyclonic Rift,1,RTR\n"

        with patch.dict(self.app.config, {"GOOGLE_PICKER_CLIENT_ID": "picker-client-id"}):
            resp = self.client.post(
                "/api/inventory/import-drive",
                json={"reuse_last": True, "access_token": "ya29.tok", "mode": "replace"},
            )

        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added_count"], 1)
        mock_meta.assert_called_once_with("saved-drive-id-999", "ya29.tok")

    def test_api_inventory_import_drive_unconfigured(self):
        """Tests /api/inventory/import-drive returns 503 when picker client ID is not configured."""
        self.login_as()
        with patch.dict(self.app.config, {"GOOGLE_PICKER_CLIENT_ID": ""}):
            resp = self.client.post(
                "/api/inventory/import-drive",
                json={"file_id": "drive-file-123", "access_token": "ya29.tok"},
            )
        self.assertEqual(resp.status_code, 503)

    def test_api_inventory_upload_mobile_edge_cases(self):
        """Tests Android/mobile upload edge cases: empty filename, UTF-16 BOM, sep=;/semicolon, binary, .gsheet."""
        import io
        user = self.login_as()

        # 1. Empty filename + application/octet-stream (Android SAF Drive quirk)
        resp_empty_name = self.client.post(
            "/api/inventory/upload",
            data={
                "mode": "replace",
                "file": (io.BytesIO(b"Name,Quantity,Set code\nSol Ring,1,CMM\n"), "", "application/octet-stream"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp_empty_name.status_code, 200)
        self.assertEqual(resp_empty_name.get_json()["added_count"], 1)

        # 2. UTF-16 BOM CSV
        utf16_bytes = "Name,Quantity,Set code\nArcane Signet,2,ELD\n".encode("utf-16")
        resp_utf16 = self.client.post(
            "/api/inventory/upload",
            data={
                "mode": "replace",
                "file": (io.BytesIO(utf16_bytes), "binder_export", "text/plain"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp_utf16.status_code, 200)
        self.assertEqual(resp_utf16.get_json()["added_count"], 1)

        # 3. Semicolon-delimited with sep=; directive
        semi_bytes = b"sep=;\nName;Quantity;Set code\nCommand Tower;1;CMR\n"
        resp_semi = self.client.post(
            "/api/inventory/upload",
            data={
                "mode": "replace",
                "file": (io.BytesIO(semi_bytes), "ManaBox.csv", "text/csv"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp_semi.status_code, 200)
        self.assertEqual(resp_semi.get_json()["added_count"], 1)

        # 4. Binary file with NUL bytes rejected cleanly
        resp_bin = self.client.post(
            "/api/inventory/upload",
            data={
                "mode": "replace",
                "file": (io.BytesIO(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"), "photo.png", "image/png"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp_bin.status_code, 400)
        self.assertIn("binary", resp_bin.get_json()["error"].lower())

        # 5. Google Sheet .gsheet JSON stub rejected with actionable message
        gsheet_stub = b'{"doc_id":"1AbCdEfGhIjKlMnOp","email":"user@example.com"}'
        resp_gsheet = self.client.post(
            "/api/inventory/upload",
            data={
                "mode": "replace",
                "file": (io.BytesIO(gsheet_stub), "Collection.gsheet", "application/json"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(resp_gsheet.status_code, 400)
        self.assertIn("Google Sheet shortcut", resp_gsheet.get_json()["error"])

        with self.app.app_context():
            cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0].name, "Command Tower")

    def test_pwa_share_target_manifest_and_sw(self):
        """Tests PWA manifest share_target, Service Worker cache bump/share handler, and fallback route."""
        self.login_as()

        resp_manifest = self.client.get("/static/manifest.json")
        self.assertEqual(resp_manifest.status_code, 200)
        manifest = resp_manifest.get_json()
        self.assertIn("share_target", manifest)
        self.assertEqual(manifest["share_target"]["action"], "/inventory/share-target")
        self.assertEqual(manifest["share_target"]["method"], "POST")

        resp_sw = self.client.get("/sw.js")
        self.assertEqual(resp_sw.status_code, 200)
        sw_text = resp_sw.data.decode("utf-8")
        self.assertIn("chimaera-static-v10", sw_text)
        self.assertIn("/inventory/share-target", sw_text)
        self.assertIn('if (req.mode === "navigate") return;', sw_text)

        resp_fallback = self.client.get("/inventory/share-target", follow_redirects=False)
        self.assertEqual(resp_fallback.status_code, 302)
        self.assertTrue(resp_fallback.headers["Location"].endswith("/inventory"))

    @patch("gdrive_picker.DriveClient.download_csv_text")
    @patch("gdrive_picker.DriveClient.get_metadata")
    @patch("gdrive_picker.DriveClient.list_csv_files")
    @patch("app.requests.post")
    def test_server_side_google_drive_oauth_and_file_browser(
        self, mock_post, mock_list, mock_meta, mock_download
    ):
        """Tests /auth/google-drive, /auth/google/callback (drive_browse), /api/inventory/drive-files, and session import."""
        import time as _time
        user = self.login_as()

        with patch.dict(self.app.config, {
            "GOOGLE_CLIENT_ID": "login-client-id.apps.googleusercontent.com",
            "GOOGLE_CLIENT_SECRET": "login-client-secret",
            "GOOGLE_PICKER_CLIENT_ID": "",
        }):
            # 1. /auth/google-drive initiates OAuth with drive.readonly scope reusing /auth/google/callback
            resp_auth = self.client.get("/auth/google-drive", follow_redirects=False)
            self.assertEqual(resp_auth.status_code, 302)
            loc = resp_auth.headers["Location"]
            self.assertIn("accounts.google.com/o/oauth2/v2/auth", loc)
            self.assertIn("drive.readonly", loc)
            self.assertIn("%2Fauth%2Fgoogle%2Fcallback", loc)

            # Extract state from session
            with self.client.session_transaction() as sess:
                state = sess["oauth_state"]
                self.assertEqual(sess["oauth_purpose"], "drive_browse")

            # 2. /auth/google/callback stores token in session and redirects to /inventory?drive_browse=1
            mock_token_resp = MagicMock()
            mock_token_resp.status_code = 200
            mock_token_resp.json.return_value = {"access_token": "ya29.session-drive-token", "expires_in": 3600}
            mock_post.return_value = mock_token_resp

            resp_cb = self.client.get(f"/auth/google/callback?code=auth-code-123&state={state}", follow_redirects=False)
            self.assertEqual(resp_cb.status_code, 302)
            self.assertIn("/inventory?drive_browse=1", resp_cb.headers["Location"])

            # 3. /api/inventory/drive-files lists files when connected
            mock_list.return_value = [
                {"id": "file-1", "name": "ManaBox_CollectionX.csv", "mimeType": "text/csv", "size": "12345"}
            ]
            resp_list = self.client.get("/api/inventory/drive-files")
            self.assertEqual(resp_list.status_code, 200)
            list_data = resp_list.get_json()
            self.assertTrue(list_data["connected"])
            self.assertFalse(list_data["needs_auth"])
            self.assertEqual(list_data["files"][0]["name"], "ManaBox_CollectionX.csv")
            mock_list.assert_called_once_with("ya29.session-drive-token", query="", show_all=False)

            # 4. 403 accessNotConfigured surfaces actionable message
            mock_list.side_effect = DrivePickerError(
                "Google Drive API is not enabled on your Chimaera Google Cloud project yet.", status_code=403
            )
            resp_403 = self.client.get("/api/inventory/drive-files")
            self.assertEqual(resp_403.status_code, 403)
            self.assertIn("Google Drive API is not enabled", resp_403.get_json()["error"])

            # 5. /api/inventory/import-drive with use_session_token=True imports cards without GOOGLE_PICKER_CLIENT_ID
            mock_meta.return_value = {"id": "file-1", "name": "ManaBox_CollectionX.csv", "mimeType": "text/csv"}
            mock_download.return_value = "Name,Quantity,Set code\nDockside Extortionist,1,2X2\n"
            resp_imp = self.client.post(
                "/api/inventory/import-drive",
                json={"file_id": "file-1", "file_name": "ManaBox_CollectionX.csv", "use_session_token": True, "mode": "replace"},
            )
            self.assertEqual(resp_imp.status_code, 200)
            imp_data = resp_imp.get_json()
            self.assertTrue(imp_data["success"])
            self.assertEqual(imp_data["added_count"], 1)

            # 6. Disconnected / expired session returns needs_auth=True
            with self.client.session_transaction() as sess:
                sess["gdrive_oauth_expires_at"] = _time.time() - 10
            resp_disc = self.client.get("/api/inventory/drive-files")
            self.assertEqual(resp_disc.status_code, 200)
            self.assertTrue(resp_disc.get_json()["needs_auth"])

        with self.app.app_context():
            cards = UserInventoryCard.query.filter_by(user_id=user.id).all()
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0].name, "Dockside Extortionist")

    def test_api_deck_add_card(self):
        """Tests tactical direct card addition to a deck via POST /api/deck/<id>/add-card."""
        user = self.login_as()
        with self.app.app_context():
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Test Deck",
                commander_name="Urza, Lord High Artificer",
                cards_data=json.dumps([
                    {"name": "Island", "quantity": 99, "cmc": 0.0, "type_line": "Basic Land"}
                ]),
                total_cards=99
            )
            db.session.add(deck)
            db.session.commit()
            deck_id = deck.id

        resp = self.client.post(
            f"/api/deck/{deck_id}/add-card",
            json={"card_name": "Sol Ring"}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["deck"]["total_cards"], 100)

        with self.app.app_context():
            saved = db.session.get(DeckAnalysis, deck_id)
            card_names = [c["name"] for c in saved.get_parsed_cards()]
            self.assertIn("Sol Ring", card_names)

    def test_api_deck_apply_swap_resilient_missing_cut(self):
        """Tests that apply-swap succeeds gracefully even if proposed card_out was already cut."""
        user = self.login_as()
        with self.app.app_context():
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Full Commander Deck",
                commander_name="Urza, Lord High Artificer",
                cards_data=json.dumps([
                    {"name": "Island", "quantity": 99, "cmc": 0.0, "type_line": "Basic Land"},
                    {"name": "Weak Artifact", "quantity": 1, "cmc": 5.0, "type_line": "Artifact"}
                ]),
                total_cards=100
            )
            db.session.add(deck)
            db.session.commit()
            deck_id = deck.id

        # Propose cutting "Nonexistent Card" which was already removed
        resp = self.client.post(
            f"/api/deck/{deck_id}/apply-swap",
            json={"card_out": "Nonexistent Card", "card_in": "Arcane Signet"}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])

        with self.app.app_context():
            saved = db.session.get(DeckAnalysis, deck_id)
            card_names = [c["name"] for c in saved.get_parsed_cards()]
            self.assertIn("Arcane Signet", card_names)
            self.assertEqual(saved.total_cards, 100)

    def test_api_deck_upgrades_endpoint(self):
        """Tests GET /api/deck/<deck_id>/upgrades endpoint return payload."""
        user = self.login_as()
        with self.app.app_context():
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Mono Blue Control",
                commander_name="Urza, Lord High Artificer",
                cards_data=json.dumps([
                    {"name": "Island", "quantity": 99, "cmc": 0.0, "type_line": "Basic Land"},
                    {"name": "Cancel", "quantity": 1, "cmc": 3.0, "type_line": "Instant"}
                ]),
                total_cards=100
            )
            inv_card = UserInventoryCard(
                user_id=user.id,
                name="Counterspell",
                quantity=1,
                type_line="Instant",
                mana_cost="{U}{U}",
                cmc=2.0,
                color_identity="U",
                price_usd=1.50
            )
            db.session.add_all([deck, inv_card])
            db.session.commit()
            deck_id = deck.id

        resp = self.client.get(f"/api/deck/{deck_id}/upgrades")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertIn("owned_swaps", data)
        self.assertIn("shopping_list", data)
        self.assertIn("owned_count", data)
        self.assertIn("shopping_count", data)

    def test_api_deck_sync_endpoint(self):
        """Tests POST /api/deck/<deck_id>/sync refreshes deck telemetry."""
        user = self.login_as()
        with self.app.app_context():
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Sync Test Deck",
                commander_name="Sol Ring Enthusiast",
                cards_data=json.dumps([
                    {"name": "Sol Ring", "quantity": 1, "cmc": 1.0, "type_line": "Artifact"}
                ]),
                total_cards=1
            )
            db.session.add(deck)
            db.session.commit()
            deck_id = deck.id

        resp = self.client.post(f"/api/deck/{deck_id}/sync")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertIn("deck", data)
        self.assertIn("land_drop_probabilities", data["deck"]["stats"])

    def test_deck_status_property(self):
        """Tests DeckAnalysis status property across ready, stats_only, and draft states."""
        with self.app.app_context():
            d1 = DeckAnalysis(
                deck_name="Draft Deck",
                cards_data="[]",
                stats_json="{}",
                analysis_json=None
            )
            d2 = DeckAnalysis(
                deck_name="Stats Ready Deck",
                cards_data="[]",
                stats_json=json.dumps({"land_drop_probabilities": {"T1": 0.5}, "pip_breakdown": {}, "mana_sinks": {}}),
                analysis_json=None
            )
            d3 = DeckAnalysis(
                deck_name="Fully Analyzed Deck",
                cards_data="[]",
                stats_json=json.dumps({"land_drop_probabilities": {"T1": 0.5}}),
                analysis_json=json.dumps({"card_ratings": [{"name": "Sol Ring"}]})
            )
            self.assertEqual(d1.status, "draft")
            self.assertEqual(d2.status, "stats_only")
            self.assertEqual(d3.status, "ready")

    # ----------------------------------------------------------------------
    # 5. Strict Color Identity Enforcement & Strategic Binder Buff Tests
    # ----------------------------------------------------------------------

    def test_mono_green_color_identity_enforcement(self):
        """
        Verifies that a Mono-Green Commander deck (e.g. Fynn, the Fangbearer):
        1. Completely rejects multi-color cards (e.g. Assassin's Trophy B/G, Growth Spiral G/U)
        2. Completely rejects off-color cards (e.g. Swords to Plowshares, Cyclonic Rift, Demonic Tutor)
        3. Surfaces high-buff green and colorless binder cards (e.g. The Great Henge, Beast Within, Sol Ring)
        4. Completely excludes off-color cards from the shopping list / wishlist
        """
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({
            "assassin's trophy": {"name": "Assassin's Trophy", "color_identity": ["B", "G"], "colors": ["B", "G"], "cmc": 2, "type_line": "Instant"},
            "growth spiral": {"name": "Growth Spiral", "color_identity": ["G", "U"], "colors": ["G", "U"], "cmc": 2, "type_line": "Instant"},
            "the great henge": {"name": "The Great Henge", "color_identity": ["G"], "colors": ["G"], "cmc": 9, "type_line": "Legendary Artifact"},
            "rhystic study": {"name": "Rhystic Study", "color_identity": ["U"], "colors": ["U"], "cmc": 3, "type_line": "Enchantment"},
        }, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            inv_cards = [
                # Multi-color cards (Contain Green, but ALSO Black or Blue - ILLEGAL in mono-green)
                UserInventoryCard(user_id=user.id, name="Assassin's Trophy", color_identity="B,G", quantity=1, price_usd=4.50),
                UserInventoryCard(user_id=user.id, name="Growth Spiral", color_identity="G,U", quantity=1, price_usd=0.50),

                # Pure off-color cards (ILLEGAL in mono-green)
                UserInventoryCard(user_id=user.id, name="Swords to Plowshares", color_identity="W", quantity=1, price_usd=2.00),
                UserInventoryCard(user_id=user.id, name="Cyclonic Rift", color_identity="U", quantity=1, price_usd=35.00),
                UserInventoryCard(user_id=user.id, name="Demonic Tutor", color_identity="B", quantity=1, price_usd=40.00),
                UserInventoryCard(user_id=user.id, name="Lightning Bolt", color_identity="R", quantity=1, price_usd=1.00),

                # Legal high-buff green and colorless cards (LEGAL in mono-green)
                UserInventoryCard(
                    user_id=user.id,
                    name="The Great Henge",
                    color_identity="G",
                    quantity=1,
                    price_usd=60.00,
                    mana_cost="{7}{G}{G}",
                    cmc=9.0,
                    type_line="Legendary Artifact",
                    oracle_text="{T}: Add {G}{G}. Whenever a non-token creature enters the battlefield under your control, put a +1/+1 counter on it and draw a card."
                ),
                UserInventoryCard(
                    user_id=user.id,
                    name="Beast Within",
                    color_identity="G",
                    quantity=1,
                    price_usd=2.50,
                    mana_cost="{2}{G}",
                    cmc=3.0,
                    type_line="Instant",
                    oracle_text="Destroy target permanent. Its controller creates a 3/3 green Beast creature token."
                ),
                UserInventoryCard(
                    user_id=user.id,
                    name="Sol Ring",
                    color_identity="",
                    quantity=1,
                    price_usd=1.50,
                    mana_cost="{1}",
                    cmc=1.0,
                    type_line="Artifact",
                    oracle_text="{T}: Add {C}{C}."
                ),
            ]
            db.session.add_all(inv_cards)
            db.session.commit()

            # Mono-Green Fynn, the Fangbearer Deck
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Fynn Poison",
                commander_name="Fynn, the Fangbearer",
                color_identity="G",
                cards_data=json.dumps([
                    {"name": "Fynn, the Fangbearer", "section": "commander", "color_identity": ["G"], "type_line": "Legendary Creature — Human Warrior"},
                    {"name": "Moss Diamond", "quantity": 1, "cmc": 2, "type_line": "Artifact", "color_identity": ["G"]},
                    {"name": "Naturalize", "quantity": 1, "cmc": 2, "type_line": "Instant", "color_identity": ["G"]},
                    {"name": "Forest", "quantity": 97, "cmc": 0, "type_line": "Basic Land — Forest", "color_identity": ["G"]},
                ]),
                total_cards=100
            )
            db.session.add(deck)
            db.session.commit()

            # Pass AI analysis that attempted to suggest off-color cards (e.g. Assassin's Trophy, Rhystic Study)
            ai_analysis = {
                "upgrades": [
                    {"card_in": "Assassin's Trophy", "card_out": "Naturalize", "color_identity": ["B", "G"], "category": "Removal"},
                    {"card_in": "Rhystic Study", "card_out": "Moss Diamond", "color_identity": ["U"], "category": "Card Advantage"},
                    {"card_in": "The Great Henge", "card_out": "Moss Diamond", "color_identity": ["G"], "category": "Engine"},
                ]
            }

            # Pass EDHREC priority pool that might include off-color or multi-color suggestions
            edhrec_data = {
                "card_synergies": {
                    "beast within": {"name": "Beast Within", "synergy": 0.45, "synergy_percent": 45.0, "inclusion_percent": 80.0},
                    "growth spiral": {"name": "Growth Spiral", "synergy": 0.35, "synergy_percent": 35.0, "inclusion_percent": 60.0},
                },
                "high_synergy_cards": [
                    {"name": "Beast Within", "synergy": 0.45},
                    {"name": "Growth Spiral", "synergy": 0.35},
                ],
                "top_cards": [],
                "top_salt_map": {},
                "combos": [],
            }

            results = engine.generate_upgrades(
                deck=deck,
                user_inventory=inv_cards,
                allocations={},
                ai_analysis=ai_analysis,
                edhrec_data=edhrec_data,
            )

            owned_names = [u["card_in"] for u in results["owned_swaps"]]
            shopping_names = [s["name"] for s in results["all_shopping_cards"]]

            # 1. Verify Green and Colorless cards are recommended from inventory
            self.assertIn("The Great Henge", owned_names)
            self.assertIn("Beast Within", owned_names)
            self.assertIn("Sol Ring", owned_names)

            # 2. Verify Multi-color cards (B/G Assassin's Trophy, G/U Growth Spiral) are NEVER in owned_swaps
            self.assertNotIn("Assassin's Trophy", owned_names)
            self.assertNotIn("Growth Spiral", owned_names)

            # 3. Verify Off-color cards are NEVER in owned_swaps
            self.assertNotIn("Swords to Plowshares", owned_names)
            self.assertNotIn("Cyclonic Rift", owned_names)
            self.assertNotIn("Demonic Tutor", owned_names)
            self.assertNotIn("Lightning Bolt", owned_names)

            # 4. Verify Shopping List strictly excludes off-color and multi-color cards
            self.assertNotIn("Assassin's Trophy", shopping_names)
            self.assertNotIn("Growth Spiral", shopping_names)
            self.assertNotIn("Rhystic Study", shopping_names)
            for item in results["all_shopping_cards"]:
                self.assertNotIn(item["name"], ["Swords to Plowshares", "Cyclonic Rift", "Demonic Tutor"])

            # 5. Verify resolved deck color identity
            self.assertEqual(results["deck_color_identity"], ["G"])

    def test_binder_scanning_for_strategic_buffs_and_deficits(self):
        """
        Tests that the upgrade engine deeply analyzes deck deficits (e.g. low card draw)
        and scans the entire binder to recommend high-buff synergistic cards.
        """
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            # Deck has 0 card draw cards (severe draw deficit), 10 creature cards
            cards = [
                {"name": "Fynn, the Fangbearer", "section": "commander", "color_identity": ["G"], "type_line": "Legendary Creature — Human Warrior", "oracle_text": "Whenever a creature you control with deathtouch deals combat damage to a player, that player gets two poison counters."},
            ]
            for i in range(15):
                cards.append({
                    "name": f"Deathtouch Creature {i}",
                    "quantity": 1,
                    "cmc": 1.0,
                    "type_line": "Creature — Snake",
                    "color_identity": ["G"],
                    "oracle_text": "Deathtouch",
                })
            for i in range(84):
                cards.append({
                    "name": f"Forest",
                    "quantity": 1,
                    "cmc": 0.0,
                    "type_line": "Basic Land — Forest",
                    "color_identity": ["G"],
                })

            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Fynn Deathtouch",
                commander_name="Fynn, the Fangbearer",
                color_identity="G",
                cards_data=json.dumps(cards),
                total_cards=100
            )
            db.session.add(deck)

            # User's binder has Toski (combat damage card draw engine) and Bow of Nylea (deathtouch synergy)
            toski = UserInventoryCard(
                user_id=user.id,
                name="Toski, Bearer of Secrets",
                color_identity="G",
                quantity=1,
                price_usd=12.00,
                mana_cost="{3}{G}",
                cmc=4.0,
                type_line="Legendary Creature — Squirrel",
                oracle_text="Toski, Bearer of Secrets can't be countered. Indestructible. Toski attacks each combat if able. Whenever a creature you control deals combat damage to a player, draw a card."
            )
            db.session.add(toski)
            db.session.commit()

            results = engine.generate_upgrades(
                deck=deck,
                user_inventory=[toski],
                allocations={},
            )

            owned_names = [u["card_in"] for u in results["owned_swaps"]]
            self.assertIn("Toski, Bearer of Secrets", owned_names)

            toski_swap = next(u for u in results["owned_swaps"] if u["card_in"] == "Toski, Bearer of Secrets")
            # Strategic score should be high due to filling the card draw deficit
            self.assertGreater(toski_swap.get("strategic_score", 0), 20.0)
            self.assertIn("Card Advantage Engine", toski_swap.get("category", ""))

    def test_allocated_binder_cards_sort_after_available_copies(self):
        """Verifies that cards already allocated to other decks are deprioritized below unallocated binder cards."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            card_avail = UserInventoryCard(
                user_id=user.id,
                name="Beast Within",
                color_identity="G",
                quantity=1,
                price_usd=2.50,
                mana_cost="{2}{G}",
                cmc=3.0,
                type_line="Instant"
            )
            card_alloc = UserInventoryCard(
                user_id=user.id,
                name="Heroic Intervention",
                color_identity="G",
                quantity=1,
                price_usd=10.00,
                mana_cost="{1}{G}",
                cmc=2.0,
                type_line="Instant"
            )

            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Green Stompy",
                commander_name="Ghalta, Primal Hunger",
                color_identity="G",
                cards_data=json.dumps([
                    {"name": "Forest", "quantity": 99, "type_line": "Basic Land — Forest", "color_identity": ["G"]},
                    {"name": "Ghalta, Primal Hunger", "section": "commander", "color_identity": ["G"], "type_line": "Legendary Creature"},
                ]),
                total_cards=100
            )

            # Heroic Intervention is allocated to another deck
            allocations = {
                "heroic intervention": {
                    "total_allocated": 1,
                    "other_allocated": 1,
                    "decks": [{"deck_id": 999, "deck_name": "Other Deck", "is_current": False}],
                }
            }

            results = engine.generate_upgrades(
                deck=deck,
                user_inventory=[card_avail, card_alloc],
                allocations=allocations,
            )

            swaps = results["owned_swaps"]
            self.assertEqual(len(swaps), 2)
            # Available card (Beast Within) must come before allocated card (Heroic Intervention)
            self.assertEqual(swaps[0]["card_in"], "Beast Within")
            self.assertFalse(swaps[0]["already_allocated"])
            self.assertEqual(swaps[1]["card_in"], "Heroic Intervention")
            self.assertTrue(swaps[1]["already_allocated"])

    def test_colorless_mana_cost_legality_without_scryfall(self):
        """Tests that colorless mana costs (e.g. {1}, {2}, {C}) are recognized as color-legal without external API."""
        engine = DualTierUpgradeEngine()
        # In mono-green deck: {1} and {2} should be legal
        self.assertTrue(engine._is_color_legal("Sol Ring", {"G"}, card_cid=None, mana_cost="{1}"))
        self.assertTrue(engine._is_color_legal("Mind Stone", {"G"}, card_cid=None, mana_cost="{2}"))
        # In colorless deck: {1} and {C} should be legal
        self.assertTrue(engine._is_color_legal("Sol Ring", set(), card_cid=None, mana_cost="{1}"))
        self.assertTrue(engine._is_color_legal("Warping Wail", set(), card_cid=None, mana_cost="{1}{C}"))
        # In mono-green deck: {U}{U} should be illegal
        self.assertFalse(engine._is_color_legal("Counterspell", {"G"}, card_cid=None, mana_cost="{U}{U}"))

    def test_shopping_list_independent_cuts(self):
        """Verifies that shopping list items have independent cut matching and include card_out metadata."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            cards = [
                {"name": "Ghalta, Primal Hunger", "section": "commander", "color_identity": ["G"], "type_line": "Legendary Creature", "cmc": 12.0},
                {"name": "Llanowar Elves", "quantity": 1, "cmc": 1.0, "type_line": "Creature — Elf Druid", "color_identity": ["G"], "rating": 6.5},
                {"name": "Naturalize", "quantity": 1, "cmc": 2.0, "type_line": "Instant", "color_identity": ["G"], "rating": 5.0},
                {"name": "Colossal Dreadmaw", "quantity": 1, "cmc": 6.0, "type_line": "Creature — Dinosaur", "color_identity": ["G"], "rating": 4.0},
            ]
            for i in range(96):
                cards.append({"name": f"Forest {i}", "quantity": 1, "cmc": 0.0, "type_line": "Basic Land", "color_identity": ["G"]})

            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Mono Green Stompy",
                commander_name="Ghalta, Primal Hunger",
                color_identity="G",
                cards_data=json.dumps(cards),
                total_cards=100
            )
            db.session.add(deck)
            db.session.commit()

            ai_analysis = {
                "upgrades": [
                    {"card_in": "Beast Within", "category": "Removal", "estimated_impact": "High", "color_identity": ["G"], "card_in_cmc": 3.0},
                    {"card_in": "Sylvan Library", "category": "Card Draw", "estimated_impact": "High", "color_identity": ["G"], "card_in_cmc": 2.0},
                ]
            }

            results = engine.generate_upgrades(
                deck=deck,
                user_inventory=[],
                allocations={},
                ai_analysis=ai_analysis,
            )

            shopping_cards = results["all_shopping_cards"]
            self.assertGreaterEqual(len(shopping_cards), 2)
            # Verify card_out_cmc and card_out_type are populated
            for item in shopping_cards:
                self.assertIsNotNone(item.get("card_out"))
                self.assertIn("card_out_cmc", item)
                self.assertIn("card_out_type", item)

    def test_anti_salt_filters_owned_binder_swaps(self):
        """Verifies that anti_salt=True removes high salt cards from owned_swaps."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            winter_orb = UserInventoryCard(
                user_id=user.id,
                name="Winter Orb",
                color_identity="",
                quantity=1,
                mana_cost="{2}",
                cmc=2.0,
                type_line="Artifact",
                price_usd=15.00
            )
            sol_ring = UserInventoryCard(
                user_id=user.id,
                name="Sol Ring",
                color_identity="",
                quantity=1,
                mana_cost="{1}",
                cmc=1.0,
                type_line="Artifact",
                price_usd=1.50
            )
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Mono Green Stompy",
                commander_name="Ghalta, Primal Hunger",
                color_identity="G",
                cards_data=json.dumps([
                    {"name": "Ghalta, Primal Hunger", "section": "commander", "color_identity": ["G"]},
                    {"name": "Forest", "quantity": 99, "type_line": "Basic Land"}
                ]),
                total_cards=100
            )
            db.session.add_all([winter_orb, sol_ring, deck])
            db.session.commit()

            edhrec_data = {
                "top_salt_map": {
                    "winter orb": 2.45,
                    "sol ring": 0.35,
                }
            }

            # With anti_salt=True and max_salt=1.5
            results = engine.generate_upgrades(
                deck=deck,
                user_inventory=[winter_orb, sol_ring],
                allocations={},
                edhrec_data=edhrec_data,
                anti_salt=True,
                max_salt=1.5,
            )

            owned_names = [u["card_in"] for u in results["owned_swaps"]]
            self.assertIn("Sol Ring", owned_names)
            self.assertNotIn("Winter Orb", owned_names)

    def test_combo_piece_prioritization_in_binder(self):
        """Verifies that an owned card completing a Spellbook combo is tagged as Combo Finisher with +20 score bonus."""
        user = self.login_as()
        mock_scryfall = MagicMock(spec=ScryfallProvider)
        mock_scryfall.get_cards_collection.return_value = ({}, [])
        engine = DualTierUpgradeEngine(scryfall_provider=mock_scryfall)

        with self.app.app_context():
            # Inventory has Peregrine Drake
            drake = UserInventoryCard(
                user_id=user.id,
                name="Peregrine Drake",
                color_identity="U",
                quantity=1,
                mana_cost="{4}{U}",
                cmc=5.0,
                type_line="Creature — Drake",
                price_usd=3.00
            )
            # Deck has Deadeye Navigator
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Mono Blue Blink",
                commander_name="Urza, Lord High Artificer",
                color_identity="U",
                cards_data=json.dumps([
                    {"name": "Urza, Lord High Artificer", "section": "commander", "color_identity": ["U"]},
                    {"name": "Deadeye Navigator", "quantity": 1, "cmc": 6.0, "color_identity": ["U"], "type_line": "Creature — Spirit"},
                    {"name": "Island", "quantity": 98, "cmc": 0.0, "type_line": "Basic Land"},
                ]),
                total_cards=100
            )
            db.session.add_all([drake, deck])
            db.session.commit()

            # Spellbook combo: Deadeye Navigator + Peregrine Drake = Infinite Mana
            edhrec_data = {
                "combos": [
                    {
                        "combo_name": "Deadeye Drake",
                        "card_names": ["Deadeye Navigator", "Peregrine Drake"],
                        "description": "Infinite mana and ETB triggers",
                    }
                ]
            }

            results = engine.generate_upgrades(
                deck=deck,
                user_inventory=[drake],
                allocations={},
                edhrec_data=edhrec_data,
            )

            owned_names = [u["card_in"] for u in results["owned_swaps"]]
            self.assertIn("Peregrine Drake", owned_names)
            drake_swap = next(u for u in results["owned_swaps"] if u["card_in"] == "Peregrine Drake")
            self.assertEqual(drake_swap.get("category"), "Combo Finisher")
            self.assertEqual(drake_swap.get("estimated_impact"), "High")
            self.assertGreaterEqual(drake_swap.get("strategic_score", 0), 35.0)

    def test_classifier_memoization_cache(self):
        """Verifies that MTGCardClassifier caches classification results."""
        classifier = MTGCardClassifier()
        card_data = {
            "name": "Beast Within",
            "type_line": "Instant",
            "oracle_text": "Destroy target permanent. Its controller creates a 3/3 green Beast creature token.",
            "cmc": 3.0,
            "mana_cost": "{2}{G}",
        }
        res1 = classifier.classify(card_data)
        self.assertTrue(res1.get("is_targeted_removal"))

        # Verify cached result
        cache_key = (card_data["name"].lower().strip(), "Instant", card_data["oracle_text"], 3.0, "{2}{G}")
        self.assertIn(cache_key, classifier._classification_cache)
        res2 = classifier.classify(card_data)
        self.assertEqual(res1, res2)

    def test_api_deck_upgrades_caching(self):
        """Verifies that api_deck_upgrades caches results to entry.upgrades_json and returns cached response unless refresh=1."""
        user = self.login_as()
        with self.app.app_context():
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Cache Test Deck",
                commander_name="Urza, Lord High Artificer",
                cards_data=json.dumps([
                    {"name": "Urza, Lord High Artificer", "section": "commander", "color_identity": ["U"]},
                    {"name": "Island", "quantity": 99, "type_line": "Basic Land", "cmc": 0.0},
                ]),
                total_cards=100,
            )
            db.session.add(deck)
            db.session.commit()
            deck_id = deck.id

        # First request without cached data generates and caches
        resp1 = self.client.get(f"/api/deck/{deck_id}/upgrades")
        self.assertEqual(resp1.status_code, 200)
        data1 = resp1.get_json()
        self.assertFalse(data1.get("cached"))

        # Check DB has stored upgrades
        with self.app.app_context():
            saved_deck = db.session.get(DeckAnalysis, deck_id)
            self.assertTrue(saved_deck.has_upgrades)
            self.assertIsNotNone(saved_deck.upgrades_json)

        # Second request without refresh returns cached payload
        resp2 = self.client.get(f"/api/deck/{deck_id}/upgrades")
        self.assertEqual(resp2.status_code, 200)
        data2 = resp2.get_json()
        self.assertTrue(data2.get("cached"))

        # Request with refresh=1 forces regeneration
        resp3 = self.client.get(f"/api/deck/{deck_id}/upgrades?refresh=1")
        self.assertEqual(resp3.status_code, 200)
        data3 = resp3.get_json()
        self.assertFalse(data3.get("cached"))

    def test_cut_recommendation_distribution(self):
        """Verifies that _find_best_cut distributes cut suggestions across multiple cards rather than repeatedly cutting the same card."""
        engine = DualTierUpgradeEngine()
        deck_cards = [
            {"name": "Bad Creature A", "type_line": "Creature", "cmc": 3.0, "section": "mainboard"},
            {"name": "Bad Creature B", "type_line": "Creature", "cmc": 3.0, "section": "mainboard"},
            {"name": "Bad Creature C", "type_line": "Creature", "cmc": 3.0, "section": "mainboard"},
            {"name": "Island", "type_line": "Basic Land", "cmc": 0.0, "section": "mainboard"},
        ]
        used_cuts = {}

        cut_candidates = engine._identify_cut_candidates(deck_cards)
        cut1 = engine._find_best_cut(cut_candidates, "Creature", used_cuts=used_cuts)
        self.assertIsNotNone(cut1)
        used_cuts[cut1["name"].lower()] = used_cuts.get(cut1["name"].lower(), 0) + 1

        cut2 = engine._find_best_cut(cut_candidates, "Creature", used_cuts=used_cuts)
        self.assertIsNotNone(cut2)
        used_cuts[cut2["name"].lower()] = used_cuts.get(cut2["name"].lower(), 0) + 1

        cut3 = engine._find_best_cut(cut_candidates, "Creature", used_cuts=used_cuts)
        self.assertIsNotNone(cut3)

        # All 3 cuts should be distinct cards rather than repeating cut1 3 times
        cuts = [cut1["name"], cut2["name"], cut3["name"]]
        self.assertEqual(len(set(cuts)), 3)
        self.assertIn("Bad Creature A", cuts)
        self.assertIn("Bad Creature B", cuts)
        self.assertIn("Bad Creature C", cuts)


class DriveClientTestSuite(unittest.TestCase):
    """Unit tests for gdrive_picker.DriveClient HTTP calls and error handling."""

    def test_verify_token_success_and_failures(self):
        session = MagicMock()
        client = DriveClient(session=session)

        # Missing token
        with self.assertRaises(DrivePickerError):
            client.verify_token("", "client-1")

        # Non-200 response
        bad_resp = MagicMock(status_code=400)
        session.get.return_value = bad_resp
        with self.assertRaises(DrivePickerError):
            client.verify_token("tok", "client-1")

        # Audience mismatch
        mismatch_resp = MagicMock(status_code=200)
        mismatch_resp.json.return_value = {"aud": "other-client"}
        session.get.return_value = mismatch_resp
        with self.assertRaises(DrivePickerError):
            client.verify_token("tok", "client-1")

        # Success
        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"aud": "client-1"}
        session.get.return_value = ok_resp
        client.verify_token("tok", "client-1")

    def test_get_metadata_error_mapping(self):
        session = MagicMock()
        client = DriveClient(session=session)

        session.get.return_value = MagicMock(status_code=404)
        with self.assertRaises(DrivePickerError) as ctx404:
            client.get_metadata("f1", "tok")
        self.assertIn("not found", str(ctx404.exception).lower())

        session.get.return_value = MagicMock(status_code=403)
        with self.assertRaises(DrivePickerError) as ctx403:
            client.get_metadata("f1", "tok")
        self.assertIn("permission denied", str(ctx403.exception).lower())

        ok_resp = MagicMock(status_code=200)
        ok_resp.json.return_value = {"id": "f1", "name": "deck.csv", "mimeType": "text/csv"}
        session.get.return_value = ok_resp
        self.assertEqual(client.get_metadata("f1", "tok")["name"], "deck.csv")

    def test_download_csv_text_csv_and_sheet_and_size_cap(self):
        session = MagicMock()
        client = DriveClient(session=session)

        # Regular CSV uses ?alt=media
        csv_resp = MagicMock(status_code=200)
        csv_resp.iter_content.return_value = [b"\xef\xbb\xbfName,Quantity\n", b"Sol Ring,1\n"]
        csv_resp.__enter__ = MagicMock(return_value=csv_resp)
        csv_resp.__exit__ = MagicMock(return_value=False)
        session.get.return_value = csv_resp

        text = client.download_csv_text("file-1", "text/csv", "tok")
        self.assertEqual(text, "Name,Quantity\nSol Ring,1\n")
        self.assertEqual(session.get.call_args.kwargs["params"], {"alt": "media"})
        self.assertTrue(session.get.call_args.args[0].endswith("/files/file-1"))

        # Google Sheet uses /export?mimeType=text/csv
        sheet_resp = MagicMock(status_code=200)
        sheet_resp.iter_content.return_value = [b"Name,Quantity\nCommand Tower,1\n"]
        sheet_resp.__enter__ = MagicMock(return_value=sheet_resp)
        sheet_resp.__exit__ = MagicMock(return_value=False)
        session.get.return_value = sheet_resp

        sheet_text = client.download_csv_text("sheet-1", SHEET_MIME, "tok")
        self.assertEqual(sheet_text, "Name,Quantity\nCommand Tower,1\n")
        self.assertEqual(session.get.call_args.kwargs["params"], {"mimeType": "text/csv"})
        self.assertTrue(session.get.call_args.args[0].endswith("/files/sheet-1/export"))

        # Sheet 403 gives 10 MB export hint
        sheet_403 = MagicMock(status_code=403)
        sheet_403.__enter__ = MagicMock(return_value=sheet_403)
        sheet_403.__exit__ = MagicMock(return_value=False)
        session.get.return_value = sheet_403
        with self.assertRaises(DrivePickerError) as ctx_sheet:
            client.download_csv_text("sheet-1", SHEET_MIME, "tok")
        self.assertIn("10 MB", str(ctx_sheet.exception))

        # Size cap enforcement
        big_resp = MagicMock(status_code=200)
        big_resp.iter_content.return_value = [b"x" * (MAX_DOWNLOAD_BYTES + 1)]
        big_resp.__enter__ = MagicMock(return_value=big_resp)
        big_resp.__exit__ = MagicMock(return_value=False)
        session.get.return_value = big_resp
        with self.assertRaises(DrivePickerError) as ctx_big:
            client.download_csv_text("file-1", "text/csv", "tok")
        self.assertIn("maximum allowed size", str(ctx_big.exception).lower())


class InventoryOptimizationTestSuite(unittest.TestCase):
    """Tests for Phase 2 Drive SHA-256 hash-skip, allocation cache invalidation, and SQLite migrations."""

    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "jpmclaug@gmail.com",
        })
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            db.create_all()

    def _login(self, email="opt_tester@chimera.local"):
        with self.app.app_context():
            allowed = AllowedEmail.get_by_email(email)
            if not allowed:
                db.session.add(AllowedEmail(email=email, is_admin=False, notes="Opt Test", added_by="TestSuite"))
                db.session.commit()
            user = User.query.filter_by(email=email).first()
            if not user:
                user = User(email=email, name="OptTester", is_active=True)
                db.session.add(user)
                db.session.commit()
            user.inventory_gdrive_url = None
            user.inventory_gdrive_file_id = None
            user.inventory_gdrive_file_name = None
            user.inventory_gdrive_sha256 = None
            db.session.commit()
            with self.client.session_transaction() as sess:
                sess["user_id"] = user.id
                sess["user_email"] = user.email
                sess["is_admin"] = False
            return user

    def setUp(self):
        with self.app.app_context():
            UserInventoryCard.query.delete()
            DeckAnalysis.query.delete()
            db.session.commit()

    @patch("inventory_parser.ManaBoxInventoryParser.download_gdrive_csv")
    def test_sync_gdrive_hash_skip_force_and_invalidation(self, mock_download):
        """Identical Drive CSV skips DB rewrite; force=True, local upload, delete, and clear invalidate hash."""
        user = self._login()
        gdrive_url = "https://drive.google.com/file/d/hash-skip-test-1234567890123456/view"
        sample_csv = "Name,Quantity,Set code\nSol Ring,2,C21\nRhystic Study,1,PCY\n"
        mock_download.return_value = sample_csv

        # 1. First sync imports all rows and records SHA-256
        r1 = self.client.post("/api/inventory/sync-gdrive", json={"gdrive_url": gdrive_url, "mode": "replace"})
        self.assertEqual(r1.status_code, 200)
        d1 = r1.get_json()
        self.assertTrue(d1["success"])
        self.assertFalse(d1["unchanged"])
        self.assertEqual(d1["added_count"], 2)

        with self.app.app_context():
            db_user = db.session.get(User, user.id)
            self.assertEqual(db_user.inventory_gdrive_sha256, ManaBoxInventoryParser.compute_content_hash(sample_csv))

        # 2. Second sync with identical content skips import
        with patch("inventory_manager.InventoryManager.import_inventory") as mock_import:
            r2 = self.client.post("/api/inventory/sync-gdrive", json={"mode": "replace"})
            self.assertEqual(r2.status_code, 200)
            d2 = r2.get_json()
            self.assertTrue(d2["success"])
            self.assertTrue(d2["unchanged"])
            self.assertEqual(d2["added_count"], 0)
            self.assertEqual(d2["total_cards"], 3)
            mock_import.assert_not_called()

        # 3. force=True bypasses hash-skip and re-imports
        r3 = self.client.post("/api/inventory/sync-gdrive", json={"mode": "replace", "force": True})
        self.assertEqual(r3.status_code, 200)
        d3 = r3.get_json()
        self.assertFalse(d3["unchanged"])
        self.assertEqual(d3["added_count"], 2)

        # 4. Local replace upload clears SHA-256 so next Drive sync re-imports
        r4 = self.client.post("/api/inventory/upload", json={"csv_content": "Name,Quantity\nForest,1\n", "mode": "replace"})
        self.assertEqual(r4.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(db.session.get(User, user.id).inventory_gdrive_sha256)

        r5 = self.client.post("/api/inventory/sync-gdrive", json={"mode": "replace"})
        self.assertEqual(r5.status_code, 200)
        self.assertFalse(r5.get_json()["unchanged"])

        # 5. Deleting a card or clearing inventory clears SHA-256
        with self.app.app_context():
            card = UserInventoryCard.query.filter_by(user_id=user.id).first()
            cid = card.id
        r_del = self.client.delete(f"/api/inventory/card/{cid}")
        self.assertEqual(r_del.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(db.session.get(User, user.id).inventory_gdrive_sha256)

        # Re-sync to repopulate hash, then test /api/inventory/clear
        r6 = self.client.post("/api/inventory/sync-gdrive", json={"mode": "replace"})
        self.assertFalse(r6.get_json()["unchanged"])
        r_clr = self.client.post("/api/inventory/clear")
        self.assertEqual(r_clr.status_code, 200)
        with self.app.app_context():
            self.assertIsNone(db.session.get(User, user.id).inventory_gdrive_sha256)

    @patch("gdrive_picker.DriveClient.download_csv_text")
    @patch("gdrive_picker.DriveClient.get_metadata")
    @patch("gdrive_picker.DriveClient.verify_token")
    def test_import_drive_picker_hash_skip_and_force(self, mock_verify, mock_meta, mock_download):
        """Google Picker /api/inventory/import-drive skips unchanged CSV and respects force=True."""
        self._login()
        mock_meta.return_value = {"id": "picker-id-1", "name": "Vault.csv", "mimeType": "text/csv"}
        mock_download.return_value = "Name,Quantity,Set code\nArcane Signet,1,ELD\n"

        with patch.dict(self.app.config, {"GOOGLE_PICKER_CLIENT_ID": "picker-client-id"}):
            r1 = self.client.post(
                "/api/inventory/import-drive",
                json={"file_id": "picker-id-1", "access_token": "tok", "mode": "replace"},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertFalse(r1.get_json()["unchanged"])
            self.assertEqual(r1.get_json()["added_count"], 1)

            with patch("inventory_manager.InventoryManager.import_inventory") as mock_import:
                r2 = self.client.post(
                    "/api/inventory/import-drive",
                    json={"reuse_last": True, "access_token": "tok", "mode": "replace"},
                )
                self.assertEqual(r2.status_code, 200)
                self.assertTrue(r2.get_json()["unchanged"])
                mock_import.assert_not_called()

            r3 = self.client.post(
                "/api/inventory/import-drive",
                json={"reuse_last": True, "access_token": "tok", "mode": "replace", "force": True},
            )
            self.assertEqual(r3.status_code, 200)
            self.assertFalse(r3.get_json()["unchanged"])
            self.assertEqual(r3.get_json()["added_count"], 1)

    def test_allocation_cache_invalidation_on_deck_change(self):
        """Per-process allocation cache invalidates automatically when deck cards_data/updated_at changes."""
        user = self._login()
        manager = InventoryManager()

        with self.app.app_context():
            deck = DeckAnalysis(
                user_id=user.id,
                deck_name="Cache Deck",
                commander_name="Atraxa",
                cards_data=json.dumps([{"name": "Sol Ring", "quantity": 1}]),
            )
            db.session.add(deck)
            db.session.commit()

            alloc1 = manager.get_user_card_allocations(user.id)
            self.assertIn("sol ring", alloc1)
            self.assertNotIn("arcane signet", alloc1)

            # Second call with same deck fingerprint hits cache
            with patch.object(DeckAnalysis, "get_parsed_cards", side_effect=AssertionError("Should hit cache")):
                alloc_cached = manager.get_user_card_allocations(user.id)
                self.assertIn("sol ring", alloc_cached)

            # Mutate deck cards -> fingerprint changes -> cache invalidates cleanly
            deck.cards_data = json.dumps([
                {"name": "Sol Ring", "quantity": 1},
                {"name": "Arcane Signet", "quantity": 1},
            ])
            db.session.commit()

            alloc2 = manager.get_user_card_allocations(user.id)
            self.assertIn("arcane signet", alloc2)
            self.assertEqual(alloc2["arcane signet"]["total_allocated"], 1)

    def test_sqlite_migration_idempotent_sha256_and_index(self):
        """create_app/_migrate_db_schema idempotently creates inventory_gdrive_sha256 and idx_inventory_user_lname."""
        import tempfile
        import os

        fd, db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            uri = f"sqlite:///{db_path}"
            app1 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": uri, "SQLALCHEMY_ENGINE_OPTIONS": {}})
            # Re-run create_app on same SQLite file to verify idempotency
            app2 = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": uri, "SQLALCHEMY_ENGINE_OPTIONS": {}})
            with app2.app_context():
                user_cols = [r[1] for r in db.session.execute(db.text("PRAGMA table_info(user)")).fetchall()]
                self.assertIn("inventory_gdrive_sha256", user_cols)
                idx_rows = db.session.execute(db.text("PRAGMA index_list(user_inventory_card)")).fetchall()
                idx_names = [r[1] for r in idx_rows]
                self.assertIn("idx_inventory_user_lname", idx_names)
                db.engine.dispose()
            with app1.app_context():
                db.engine.dispose()
        finally:
            try:
                os.remove(db_path)
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()


