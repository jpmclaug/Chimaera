"""
Tests for navigating from Watchlist cards to the Deal Finder (Seller Lot Finder)
with the selected card(s) pre-configured as anchor card(s).
"""

import os
import shutil
import subprocess
import unittest
from app import create_app
from models import db, User, AllowedEmail, WatchlistItem, VendorPrice


class WatchlistDealAnchorTestSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app({
            "TESTING": True,
            "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
            "SQLALCHEMY_ENGINE_OPTIONS": {},
            "DISCORD_WEBHOOK_URL": "",
            "ADMIN_EMAIL": "anchor_admin@chimera.local",
        })
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            db.create_all()

    def setUp(self):
        with self.app.app_context():
            db.session.query(VendorPrice).delete()
            db.session.query(WatchlistItem).delete()
            db.session.query(User).delete()
            db.session.query(AllowedEmail).delete()
            db.session.commit()

    def login_as(self, email="anchor_user@chimera.local", is_admin=False):
        with self.app.app_context():
            allowed = AllowedEmail.get_by_email(email)
            if not allowed:
                allowed = AllowedEmail(email=email, is_admin=is_admin, notes="Test", added_by="TestSuite")
                db.session.add(allowed)
                db.session.commit()
            user = User.query.filter_by(email=email).first()
            if not user:
                user = User(email=email, name="Anchor Tester", is_admin=is_admin, is_active=True)
                db.session.add(user)
                db.session.commit()
            user_id = user.id

        with self.client.session_transaction() as sess:
            sess["user_id"] = user_id
            sess["user_email"] = email
            sess["is_admin"] = is_admin
        return user_id

    def test_watchlist_renders_deal_anchor_link_for_singles_only(self):
        user_id = self.login_as()
        with self.app.app_context():
            single = WatchlistItem(
                user_id=user_id,
                name="Rhystic Study",
                set_code="wot",
                collector_number="25",
                finish="nonfoil",
                target_price=30.0,
            )
            sealed = WatchlistItem(
                user_id=user_id,
                name="Foundations Collector Booster Box",
                set_code="fdn",
                finish="sealed",
                target_price=220.0,
            )
            db.session.add_all([single, sealed])
            db.session.commit()
            single_id = single.id
            sealed_id = sealed.id

        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")

        # Single card gets direct anchor link to Deal Finder Seller Lot Finder
        self.assertIn(f'href="/deals?anchor_id={single_id}#lots"', html)
        self.assertIn(f'id="btn-anchor-grid-{single_id}"', html)
        self.assertIn("Deal Anchor", html)

        # Sealed product does NOT get a Deal Anchor link
        self.assertNotIn(f'href="/deals?anchor_id={sealed_id}#lots"', html)
        self.assertNotIn(f'id="btn-anchor-grid-{sealed_id}"', html)

        # Floating bulk selection bar exposes multi-anchor launch
        self.assertIn('onclick="openDealFinderWithSelectedAnchors()"', html)

    def test_deals_page_renders_anchor_dropdown_and_inpage_anchor_trigger(self):
        user_id = self.login_as()
        with self.app.app_context():
            deal_single = WatchlistItem(
                user_id=user_id,
                name="Cyclonic Rift",
                set_code="rvr",
                collector_number="40",
                finish="nonfoil",
                target_price=35.0,
            )
            deal_sealed = WatchlistItem(
                user_id=user_id,
                name="Bloomburrow Play Booster Box",
                set_code="blb",
                finish="sealed",
                target_price=150.0,
            )
            db.session.add_all([deal_single, deal_sealed])
            db.session.flush()
            db.session.add_all([
                VendorPrice(watchlist_id=deal_single.id, vendor_name="TCGplayer", price=28.0, in_stock=True),
                VendorPrice(watchlist_id=deal_sealed.id, vendor_name="TCGplayer", price=125.0, in_stock=True),
            ])
            db.session.commit()
            single_id = deal_single.id
            sealed_id = deal_sealed.id

        resp = self.client.get(f"/deals?anchor_id={single_id}")
        self.assertEqual(resp.status_code, 200)
        html = resp.data.decode("utf-8")

        # Anchor dropdown includes the single card
        self.assertIn(f'<option value="{single_id}"', html)
        # Priority Deals single card includes in-page jump to Lot Finder with itself as anchor
        self.assertIn(f'onclick="openLotFinderWithAnchors({single_id})"', html)
        # Sealed deal card does not get Lot Anchor button
        self.assertNotIn(f'onclick="openLotFinderWithAnchors({sealed_id})"', html)

    def test_js_sources_wire_watchlist_views_and_url_anchor_handling(self):
        root = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(root, "static", "js", "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        with open(os.path.join(root, "static", "js", "deals_scanners.js"), "r", encoding="utf-8") as f:
            deals_js = f.read()

        # Watchlist Compact, Swipe, and Bulk Selection views wire anchor navigation
        self.assertIn("function openDealFinderWithSelectedAnchors()", app_js)
        self.assertIn('/deals?anchor_id=${item.id}#lots', app_js)
        self.assertIn("openLotFinderWithAnchors(${item.id})", app_js)

        # Deals scanner handles anchor_id / anchor_ids URL params on load
        self.assertIn("function addAnchorCardById(cardId)", deals_js)
        self.assertIn("function openLotFinderWithAnchors(cardIds, options = {})", deals_js)
        self.assertIn("function initLotFinderFromUrl()", deals_js)
        self.assertIn('params.getAll("anchor_id")', deals_js)
        self.assertIn('params.get("anchor_ids")', deals_js)
        self.assertIn('if (initLotFinderFromUrl())', deals_js)

    def test_deals_scanners_url_anchor_initialization_behavior(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")

        root = os.path.dirname(os.path.abspath(__file__))
        deals_js = os.path.join(root, "static", "js", "deals_scanners.js")
        app_js = os.path.join(root, "static", "js", "app.js")

        # 1. Syntax check both modified JS files
        for js_path in (app_js, deals_js):
            res = subprocess.run([node_bin, "--check", js_path], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"Syntax check failed for {js_path}: {res.stderr}")

        # 2. Functional test of initLotFinderFromUrl & openLotFinderWithAnchors
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach(x => set.add(x)),
    remove: (...c) => c.forEach(x => set.delete(x)),
    contains: (c) => set.has(c),
  };
}

function makeEl(id, extra = {}) {
  return {
    id,
    className: "",
    classList: makeClassList(extra.classes || []),
    innerHTML: "",
    textContent: "",
    value: "",
    options: extra.options || [],
    scrolled: false,
    scrollIntoView() { this.scrolled = true; },
    ...extra,
  };
}

function runScenario(search, hash) {
  const els = {
    "deals-single-container": makeEl("deals-single-container"),
    "deals-lot-finder-container": makeEl("deals-lot-finder-container", { classes: ["hidden"] }),
    "btn-deals-sec-single": makeEl("btn-deals-sec-single"),
    "btn-deals-sec-lots": makeEl("btn-deals-sec-lots"),
    "btn-mode-lots": makeEl("btn-mode-lots"),
    "btn-mode-anchor_card": makeEl("btn-mode-anchor_card"),
    "btn-mode-dollar_amount": makeEl("btn-mode-dollar_amount"),
    "lot-anchor-card-box": makeEl("lot-anchor-card-box", { classes: ["hidden"] }),
    "lot-dollar-amount-box": makeEl("lot-dollar-amount-box", { classes: ["hidden"] }),
    "btn-anchor-match-all": makeEl("btn-anchor-match-all"),
    "btn-anchor-match-any": makeEl("btn-anchor-match-any"),
    "lot-anchor-selected-list": makeEl("lot-anchor-selected-list"),
    "lot-status-text": makeEl("lot-status-text"),
    "lot-anchor-card-select": makeEl("lot-anchor-card-select", {
      options: [
        { value: "", dataset: {}, textContent: "-- ADD --" },
        { value: "42", dataset: { name: "Rhystic Study", set: "wot", collectorNumber: "25", finish: "nonfoil", flavor: "" }, textContent: "Rhystic Study" },
        { value: "77", dataset: { name: "Sol Ring", set: "ANY", collectorNumber: "", finish: "any", flavor: "" }, textContent: "Sol Ring" },
      ],
    }),
  };

  let domReadyCb = null;
  const toasts = [];
  let scanCalled = 0;

  const ctx = {
    console,
    URLSearchParams,
    escapeHtml: (s) => String(s ?? ""),
    showToast: (msg, type) => toasts.push({ msg, type }),
    window: { location: { search, hash } },
    history: { replaceState() {} },
    document: {
      getElementById: (id) => els[id] || null,
      addEventListener: (ev, cb) => { if (ev === "DOMContentLoaded") domReadyCb = cb; },
    },
  };
  vm.createContext(ctx);
  vm.runInContext(code, ctx);
  ctx.runTcgplayerLotScan = () => { scanCalled += 1; };

  domReadyCb();

  return {
    lotsVisible: !els["deals-lot-finder-container"].classList.contains("hidden"),
    singleHidden: els["deals-single-container"].classList.contains("hidden"),
    anchorBoxVisible: !els["lot-anchor-card-box"].classList.contains("hidden"),
    mode: vm.runInContext("currentLotFinderMode", ctx),
    anchors: vm.runInContext("selectedAnchorCards", ctx),
    matchMode: vm.runInContext("anchorMatchMode", ctx),
    selectedHtml: els["lot-anchor-selected-list"].innerHTML,
    statusText: els["lot-status-text"].textContent,
    toasts,
    scanCalled,
  };
}

// Scenario 1: Single anchor_id from watchlist
const s1 = runScenario("?anchor_id=42", "#lots");
if (!s1.lotsVisible || !s1.singleHidden || !s1.anchorBoxVisible) throw new Error("S1 containers wrong: " + JSON.stringify(s1));
if (s1.mode !== "anchor_card") throw new Error("S1 mode wrong: " + s1.mode);
if (s1.anchors.length !== 1 || s1.anchors[0].id !== 42 || s1.anchors[0].name !== "Rhystic Study") throw new Error("S1 anchors wrong: " + JSON.stringify(s1.anchors));
if (!s1.selectedHtml.includes("Rhystic Study") || !s1.statusText.includes("Rhystic Study")) throw new Error("S1 UI wrong: " + JSON.stringify(s1));
if (s1.scanCalled !== 0) throw new Error("S1 should not autorun by default");

// Scenario 2: Multiple anchor_ids + anchor_match=any + autorun=1 (no hash required)
const s2 = runScenario("?anchor_ids=42,77&anchor_match=any&autorun=1", "");
if (!s2.lotsVisible || s2.mode !== "anchor_card") throw new Error("S2 mode/section wrong");
if (s2.anchors.length !== 2 || s2.matchMode !== "any") throw new Error("S2 anchors/match wrong: " + JSON.stringify(s2));
if (s2.scanCalled !== 1) throw new Error("S2 should autorun once");

// Scenario 3: Unknown anchor_id warns gracefully
const s3 = runScenario("?anchor_id=99999", "#lots");
if (!s3.lotsVisible || s3.mode !== "anchor_card" || s3.anchors.length !== 0) throw new Error("S3 state wrong");
if (s3.toasts.length !== 1 || s3.toasts[0].type !== "warning") throw new Error("S3 toast wrong: " + JSON.stringify(s3.toasts));

console.log("ALL_JS_SCENARIOS_OK");
"""
        res = subprocess.run([node_bin, "-e", harness, deals_js], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"JS harness failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}")
        self.assertIn("ALL_JS_SCENARIOS_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
