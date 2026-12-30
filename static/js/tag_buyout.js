// =========================================================================
// WATCHLIST TAG BUYOUT OPTIMIZER (Client Controls & Plan Renderer)
// =========================================================================
const BUYOUT_PREFS_KEY = "chimaera_tag_buyout_prefs";
let tagBuyoutInitialized = false;
let lastBuyoutData = null;
let activeBuyoutPlanKey = "best_overall";
let activeBuyoutPlanObj = null;

function _buyoutEsc(val) {
    if (typeof escapeHtml === "function") return escapeHtml(val);
    return String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

function getBuyoutDefaultPrefs() {
    return {
        dedicated_stores: {
            "Card Kingdom": { enabled: true, shipping: 4.99, free_threshold: 50.0 },
            "Star City Games": { enabled: true, shipping: 3.99, free_threshold: 75.0 },
            "CoolStuffInc": { enabled: true, shipping: 1.99, free_threshold: 150.0 },
            "Mighty Meeple": { enabled: true, shipping: 4.99, free_threshold: 50.0 },
            "Get Some Game": { enabled: true, shipping: 4.99, free_threshold: 50.0 },
            "Twist of Fate Games": { enabled: true, shipping: 4.99, free_threshold: 200.0 },
            "ManaPool": { enabled: true, shipping: 4.99, free_threshold: 60.0 },
        },
        include_tcg_direct: true,
        tcg_direct_shipping: 5.0,
        tcg_direct_free_threshold: 50.0,
        include_tcgplayer: true,
        tcg_free_ship_threshold: 5.0,
        consolidation_mode: "balanced",
    };
}

function readBuyoutPrefsFromDom() {
    const _num = (id, def) => {
        const raw = document.getElementById(id)?.value;
        const n = parseFloat(raw);
        return Number.isFinite(n) && n >= 0 ? n : def;
    };
    const _chk = (id, def = true) => {
        const el = document.getElementById(id);
        return el ? Boolean(el.checked) : def;
    };
    return {
        dedicated_stores: {
            "Card Kingdom": {
                enabled: _chk("buyout-enable-ck", true),
                shipping: _num("buyout-ship-ck", 4.99),
                free_threshold: _num("buyout-free-ck", 50.0),
            },
            "Star City Games": {
                enabled: _chk("buyout-enable-scg", true),
                shipping: _num("buyout-ship-scg", 3.99),
                free_threshold: _num("buyout-free-scg", 75.0),
            },
            "CoolStuffInc": {
                enabled: _chk("buyout-enable-csi", true),
                shipping: _num("buyout-ship-csi", 1.99),
                free_threshold: _num("buyout-free-csi", 150.0),
            },
            "Mighty Meeple": {
                enabled: _chk("buyout-enable-mm", true),
                shipping: _num("buyout-ship-mm", 4.99),
                free_threshold: _num("buyout-free-mm", 50.0),
            },
            "Get Some Game": {
                enabled: _chk("buyout-enable-gsg", true),
                shipping: _num("buyout-ship-gsg", 4.99),
                free_threshold: _num("buyout-free-gsg", 50.0),
            },
            "Twist of Fate Games": {
                enabled: _chk("buyout-enable-tof", true),
                shipping: _num("buyout-ship-tof", 4.99),
                free_threshold: _num("buyout-free-tof", 200.0),
            },
            "ManaPool": {
                enabled: _chk("buyout-enable-mp", true),
                shipping: _num("buyout-ship-mp", 4.99),
                free_threshold: _num("buyout-free-mp", 60.0),
            },
        },
        include_tcg_direct: _chk("buyout-enable-tcg-direct", true),
        tcg_direct_shipping: _num("buyout-ship-tcg-direct", 5.0),
        tcg_direct_free_threshold: _num("buyout-free-tcg-direct", 50.0),
        include_tcgplayer: _chk("buyout-enable-tcg", true),
        tcg_free_ship_threshold: _num("buyout-free-tcg", 5.0),
        consolidation_mode: document.getElementById("buyout-consolidation-mode")?.value || "balanced",
    };
}

function applyBuyoutPrefsToDom(prefs) {
    const p = prefs || getBuyoutDefaultPrefs();
    const ds = p.dedicated_stores || {};
    const _setPair = (chkId, shipId, freeId, cfg, defShip, defFree) => {
        const cEl = document.getElementById(chkId);
        const sEl = document.getElementById(shipId);
        const fEl = document.getElementById(freeId);
        if (cEl) cEl.checked = cfg?.enabled !== false;
        if (sEl) sEl.value = (cfg?.shipping ?? defShip).toFixed(2);
        if (fEl) fEl.value = (cfg?.free_threshold ?? defFree).toFixed(2);
    };
    _setPair("buyout-enable-ck", "buyout-ship-ck", "buyout-free-ck", ds["Card Kingdom"], 4.99, 50.0);
    _setPair("buyout-enable-scg", "buyout-ship-scg", "buyout-free-scg", ds["Star City Games"], 3.99, 75.0);
    _setPair("buyout-enable-csi", "buyout-ship-csi", "buyout-free-csi", ds["CoolStuffInc"], 1.99, 150.0);
    _setPair("buyout-enable-mm", "buyout-ship-mm", "buyout-free-mm", ds["Mighty Meeple"], 4.99, 50.0);
    _setPair("buyout-enable-gsg", "buyout-ship-gsg", "buyout-free-gsg", ds["Get Some Game"], 4.99, 50.0);
    _setPair("buyout-enable-tof", "buyout-ship-tof", "buyout-free-tof", ds["Twist of Fate Games"], 4.99, 200.0);
    _setPair("buyout-enable-mp", "buyout-ship-mp", "buyout-free-mp", ds["ManaPool"], 4.99, 60.0);

    const dChk = document.getElementById("buyout-enable-tcg-direct");
    const dShip = document.getElementById("buyout-ship-tcg-direct");
    const dFree = document.getElementById("buyout-free-tcg-direct");
    if (dChk) dChk.checked = p.include_tcg_direct !== false;
    if (dShip) dShip.value = (p.tcg_direct_shipping ?? 5.0).toFixed(2);
    if (dFree) dFree.value = (p.tcg_direct_free_threshold ?? 50.0).toFixed(2);

    const tChk = document.getElementById("buyout-enable-tcg");
    const tFree = document.getElementById("buyout-free-tcg");
    if (tChk) tChk.checked = p.include_tcgplayer !== false;
    if (tFree) tFree.value = (p.tcg_free_ship_threshold ?? 5.0).toFixed(2);

    const cMode = document.getElementById("buyout-consolidation-mode");
    if (cMode && p.consolidation_mode) cMode.value = p.consolidation_mode;
}

function saveBuyoutShippingPrefs() {
    try {
        const prefs = readBuyoutPrefsFromDom();
        localStorage.setItem(BUYOUT_PREFS_KEY, JSON.stringify(prefs));
    } catch (e) {}
}

function loadBuyoutShippingPrefs() {
    try {
        const raw = localStorage.getItem(BUYOUT_PREFS_KEY);
        if (raw) {
            const parsed = JSON.parse(raw);
            applyBuyoutPrefsToDom(parsed);
            return;
        }
    } catch (e) {}
    applyBuyoutPrefsToDom(getBuyoutDefaultPrefs());
}

function resetBuyoutShippingDefaults() {
    const defs = getBuyoutDefaultPrefs();
    applyBuyoutPrefsToDom(defs);
    saveBuyoutShippingPrefs();
    if (typeof showToast === "function") showToast("Reset buyout shipping defaults.", "info");
}

function setMightyMeepleLocalPickup() {
    const chk = document.getElementById("buyout-enable-mm");
    const ship = document.getElementById("buyout-ship-mm");
    const free = document.getElementById("buyout-free-mm");
    if (chk) chk.checked = true;
    if (ship) ship.value = "0.00";
    if (free) free.value = "0.00";
    saveBuyoutShippingPrefs();
    if (typeof showToast === "function") showToast("Mighty Meeple set to $0.00 Local Pickup.", "success");
}

function setGetSomeGameLocalPickup() {
    const chk = document.getElementById("buyout-enable-gsg");
    const ship = document.getElementById("buyout-ship-gsg");
    const free = document.getElementById("buyout-free-gsg");
    if (chk) chk.checked = true;
    if (ship) ship.value = "0.00";
    if (free) free.value = "0.00";
    saveBuyoutShippingPrefs();
    if (typeof showToast === "function") showToast("Get Some Game set to $0.00 Local Pickup.", "success");
}

function initTagBuyout() {
    if (!tagBuyoutInitialized) {
        tagBuyoutInitialized = true;
        loadBuyoutShippingPrefs();

        const params = new URLSearchParams(window.location.search || "");
        const urlTag = (params.get("tag") || "").trim();
        const autorun = params.get("autorun") === "1";
        const sel = document.getElementById("buyout-tag-select");
        if (urlTag && sel) {
            const low = urlTag.toLowerCase();
            const matchOpt = Array.from(sel.options).find(o => (o.value || "").toLowerCase() === low);
            if (matchOpt) {
                sel.value = matchOpt.value;
                if (autorun) {
                    runTagBuyoutScan();
                }
            }
        }
    }
}

async function runTagBuyoutScan() {
    const sel = document.getElementById("buyout-tag-select");
    const tag = (sel?.value || "").trim();
    if (!tag) {
        if (typeof showToast === "function") showToast("Please select a Watchlist tag first.", "warning");
        if (sel) sel.focus();
        return;
    }

    const btn = document.getElementById("btn-run-tag-buyout");
    const spinner = document.getElementById("buyout-scan-spinner");
    const btnLabel = document.getElementById("buyout-scan-btn-label");
    const statusText = document.getElementById("buyout-status-text");

    const prefs = readBuyoutPrefsFromDom();
    saveBuyoutShippingPrefs();

    const payload = {
        tag: tag,
        dedicated_stores: prefs.dedicated_stores,
        include_dedicated_sites: Object.values(prefs.dedicated_stores).some(s => s.enabled),
        include_tcgplayer: prefs.include_tcgplayer,
        include_tcg_direct: prefs.include_tcg_direct,
        tcg_direct_shipping: prefs.tcg_direct_shipping,
        tcg_direct_free_threshold: prefs.tcg_direct_free_threshold,
        tcg_free_ship_threshold: prefs.tcg_free_ship_threshold,
        live_refresh_dedicated: Boolean(document.getElementById("buyout-live-refresh")?.checked),
        exclude_owned: Boolean(document.getElementById("buyout-exclude-owned")?.checked),
        english_only: Boolean(document.getElementById("buyout-english-only")?.checked ?? true),
        allow_mp: Boolean(document.getElementById("buyout-allow-mp")?.checked),
        price_tolerance_mode: document.getElementById("buyout-price-tolerance")?.value || "smart_50",
        consolidation_mode: prefs.consolidation_mode || "balanced",
        max_packages: document.getElementById("buyout-max-packages")?.value || null,
    };

    if (btn) btn.disabled = true;
    if (spinner) spinner.classList.remove("hidden");
    if (btnLabel) btnLabel.textContent = "OPTIMIZING BUYOUT...";
    if (statusText) statusText.textContent = "Analyzing dedicated retailers and live TCGplayer sellers...";

    try {
        const resp = await fetch("/api/deals/tag-buyout", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to optimize tag buyout.");
        }

        lastBuyoutData = data;
        activeBuyoutPlanKey = "best_overall";
        activeBuyoutPlanObj = data.recommended_plan || null;
        renderTagBuyoutResults(data);

        const rec = data.recommended_plan;
        if (statusText) {
            if (rec) {
                statusText.textContent = `Optimized "${data.tag}": ${rec.covered_count}/${data.total_cards_in_tag} cards for $${rec.landed_total.toFixed(2)} across ${rec.package_count} package(s) (${data.duration_seconds}s).`;
            } else {
                statusText.textContent = data.message || `No purchasable offers found for "${data.tag}".`;
            }
        }
        if (rec && typeof showToast === "function") {
            showToast(`Best buyout for "${data.tag}": $${rec.landed_total.toFixed(2)} (${rec.package_count} pkg)`, "success");
        }
    } catch (err) {
        console.error("Tag buyout optimization error:", err);
        if (typeof showToast === "function") showToast(err.message || "Tag buyout optimization failed.", "error");
        if (statusText) statusText.textContent = `Optimization failed: ${err.message}`;
    } finally {
        if (btn) btn.disabled = false;
        if (spinner) spinner.classList.add("hidden");
        if (btnLabel) btnLabel.textContent = "⚡ OPTIMIZE TAG BUYOUT";
    }
}

function renderTagBuyoutResults(data) {
    const kpiRow = document.getElementById("buyout-telemetry-kpis");
    const tabsRow = document.getElementById("buyout-strategy-tabs");
    const planBox = document.getElementById("buyout-active-plan-container");
    const dedBox = document.getElementById("buyout-dedicated-leaderboard");
    const uncovBox = document.getElementById("buyout-uncovered-container");

    const rec = data.recommended_plan;
    const base = data.baseline || {};

    if (kpiRow) {
        kpiRow.classList.remove("hidden");
        document.getElementById("kpi-buyout-landed").textContent = rec ? `$${rec.landed_total.toFixed(2)}` : "$0.00";
        document.getElementById("kpi-buyout-ship-note").textContent = rec
            ? `Cards: $${rec.subtotal.toFixed(2)} + Ship: $${rec.est_shipping.toFixed(2)}`
            : "No offers found";
        document.getElementById("kpi-buyout-savings").textContent = rec ? `$${(base.savings_vs_separate || 0).toFixed(2)}` : "$0.00";
        const mktDelta = base.savings_vs_market || 0;
        document.getElementById("kpi-buyout-mkt-delta").textContent = base.market_sum
            ? `${mktDelta >= 0 ? "Saves" : "Over"} $${Math.abs(mktDelta).toFixed(2)} vs $${base.market_sum.toFixed(2)} Mkt`
            : "vs separate shipping";
        document.getElementById("kpi-buyout-coverage").textContent = `${data.coverable_count || 0} / ${data.total_cards_in_tag || 0}`;
        const skipParts = [];
        if (data.skipped_sealed_count > 0) skipParts.push(`${data.skipped_sealed_count} sealed skipped`);
        if (data.skipped_owned_count > 0) skipParts.push(`${data.skipped_owned_count} owned skipped`);
        document.getElementById("kpi-buyout-skipped").textContent = skipParts.length ? skipParts.join(" • ") : "active singles in tag";
        document.getElementById("kpi-buyout-packages").textContent = rec ? `${rec.package_count} pkg${rec.package_count === 1 ? "" : "s"}` : "0";
        document.getElementById("kpi-buyout-duration").textContent = `${data.duration_seconds || 0}s`;
    }

    // Strategy Comparison Cards
    if (tabsRow) {
        const plans = data.plans || {};
        const defs = [
            { key: "best_overall", title: "🏆 Best Overall", plan: plans.best_overall },
            { key: "best_combo", title: "🔀 Best Hybrid Combo", plan: plans.best_combo },
            { key: "best_tcgplayer", title: "🛒 Best TCGplayer-Only", plan: plans.best_tcgplayer },
            { key: "fewest_packages", title: "📦 Fewest Packages", plan: plans.fewest_packages },
        ].filter(d => Boolean(d.plan));

        if (defs.length > 0) {
            tabsRow.classList.remove("hidden");
            tabsRow.innerHTML = defs.map(d => {
                const p = d.plan;
                const isActive = activeBuyoutPlanKey === d.key;
                const winnerBadge = d.key === "best_overall"
                    ? `<span class="bg-[#2DD4BF] text-[#10141D] text-[9px] px-1.5 py-0.2 font-black uppercase">WINNER</span>`
                    : (p.extra_cost_vs_best > 0
                        ? `<span class="text-[#F59E0B] text-[10px]">+$${p.extra_cost_vs_best.toFixed(2)}</span>`
                        : "");
                return `
                    <button type="button" onclick="selectBuyoutPlan('${d.key}')"
                        class="buyout-strategy-card ${isActive ? "active" : ""} text-left p-3 border border-[#263245] bg-[#1B2230] hover:border-[#2DD4BF] transition space-y-1">
                        <div class="flex items-center justify-between gap-1">
                            <span class="text-xs font-bold text-white uppercase">${d.title}</span>
                            ${winnerBadge}
                        </div>
                        <div class="text-lg font-bold text-[#2DD4BF]">$${p.landed_total.toFixed(2)}</div>
                        <div class="text-[10px] text-[#94A3B8]">
                            ${p.package_count} pkg${p.package_count === 1 ? "" : "s"} &bull; ${p.covered_count}/${p.total_cards} cards &bull; ${_buyoutEsc(p.strategy_label)}
                        </div>
                    </button>
                `;
            }).join("");
        } else {
            tabsRow.classList.add("hidden");
            tabsRow.innerHTML = "";
        }
    }

    renderActiveBuyoutPlan(activeBuyoutPlanObj, data);
    renderDedicatedSitesLeaderboard(data.dedicated_sites || []);
    renderUncoveredCardsNotice(data);
}

function selectBuyoutPlan(planKey) {
    if (!lastBuyoutData || !lastBuyoutData.plans) return;
    const plan = lastBuyoutData.plans[planKey];
    if (!plan) return;
    activeBuyoutPlanKey = planKey;
    activeBuyoutPlanObj = plan;
    renderTagBuyoutResults(lastBuyoutData);
}

function selectDedicatedFillPlan(storeName) {
    if (!lastBuyoutData || !lastBuyoutData.dedicated_sites) return;
    const site = lastBuyoutData.dedicated_sites.find(s => s.store_name === storeName);
    if (!site || !site.with_tcg_fill) return;
    activeBuyoutPlanKey = `fill:${storeName}`;
    activeBuyoutPlanObj = site.with_tcg_fill;
    renderTagBuyoutResults(lastBuyoutData);
    document.getElementById("buyout-active-plan-container")?.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderActiveBuyoutPlan(plan, data) {
    const container = document.getElementById("buyout-active-plan-container");
    if (!container) return;

    if (!plan || !plan.packages || plan.packages.length === 0) {
        container.innerHTML = `
            <div class="bg-[#1B2230] border border-[#263245] p-8 text-center font-mono">
                <div class="text-xs text-[#F59E0B] uppercase font-bold">// NO BUYOUT PLAN AVAILABLE</div>
                <p class="text-xs text-[#94A3B8] mt-1 font-sans">${_buyoutEsc(data?.message || "No enabled vendors had in-stock offers for this tag.")}</p>
            </div>
        `;
        return;
    }

    const uncons = data?.plans?.cheapest_unconsolidated;
    let consolNoteHtml = "";
    if (
        activeBuyoutPlanKey === "best_overall" &&
        data?.consolidation_mode !== "cheapest" &&
        uncons &&
        uncons.package_count > plan.package_count &&
        uncons.landed_total < plan.landed_total
    ) {
        const extraPkgs = uncons.package_count - plan.package_count;
        const deltaDollars = (plan.landed_total - uncons.landed_total).toFixed(2);
        consolNoteHtml = `<div class="text-[11px] text-[#10B981] mt-1">✓ Consolidated: avoided ${extraPkgs} extra package${extraPkgs === 1 ? "" : "s"} (+$${deltaDollars} vs split $${uncons.landed_total.toFixed(2)} / ${uncons.package_count} pkgs)</div>`;
    }

    let html = `
        <div class="bg-[#1B2230] border border-[#2DD4BF]/50 p-3.5 sm:p-4 font-mono flex flex-col sm:flex-row sm:items-center justify-between gap-2">
            <div>
                <div class="text-[10px] text-[#2DD4BF] uppercase font-bold tracking-wider">ACTIVE CHECKOUT PLAN // ${_buyoutEsc(plan.strategy_label)}</div>
                <div class="text-sm font-bold text-white mt-0.5">
                    ${plan.covered_count}/${plan.total_cards} Cards &bull; ${plan.package_count} Package${plan.package_count === 1 ? "" : "s"} &bull;
                    Subtotal $${plan.subtotal.toFixed(2)} + Shipping $${plan.est_shipping.toFixed(2)} = <span class="text-[#2DD4BF]">$${plan.landed_total.toFixed(2)}</span>
                </div>
                ${consolNoteHtml}
            </div>
            <button type="button" onclick="copyFullBuyoutPlan()" class="btn-bridge px-3 py-1.5 text-xs text-[#2DD4BF] border-[#2DD4BF]/40 hover:bg-[#2DD4BF] hover:text-[#10141D] font-bold uppercase whitespace-nowrap">
                📋 Copy Full Plan
            </button>
        </div>
    `;

    plan.packages.forEach((pkg, pIdx) => {
        const typeBadge = pkg.vendor_type === "dedicated"
            ? `<span class="bg-[#8B5CF6]/20 text-[#C4B5FD] border border-[#8B5CF6]/50 text-[10px] px-2 py-0.5 font-bold uppercase">Dedicated Store</span>`
            : (pkg.vendor_type === "tcg_direct"
                ? `<span class="bg-[#2DD4BF]/20 text-[#2DD4BF] border border-[#2DD4BF]/50 text-[10px] px-2 py-0.5 font-bold uppercase">TCGplayer Direct</span>`
                : `<span class="bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/50 text-[10px] px-2 py-0.5 font-bold uppercase">TCGplayer Seller</span>`);

        const shipBadge = pkg.est_shipping === 0
            ? `<span class="text-[#10B981] font-bold">FREE${pkg.free_ship_unlocked ? " (THRESHOLD UNLOCKED)" : ""}</span>`
            : `<span class="text-white font-bold">$${pkg.est_shipping.toFixed(2)}</span>${pkg.amount_to_free_ship > 0 ? ` <span class="text-[10px] text-[#64748B]">($${pkg.amount_to_free_ship.toFixed(2)} to free)</span>` : ""}`;

        const rowsHtml = (pkg.cards || []).map(c => {
            const deltaHtml = c.deltaPct !== null && c.deltaPct !== undefined
                ? (c.deltaPct <= 0
                    ? `<span class="text-[#10B981] text-[10px] font-bold">${c.deltaPct}%</span>`
                    : `<span class="text-[#F59E0B] text-[10px] font-bold">+${c.deltaPct}%</span>`)
                : "";
            const warnBadge = c.priceWarning
                ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/40 text-[9px] px-1 uppercase font-bold" title="Cheapest available listing exceeded price guardrail">⚠ Above Cap</span>`
                : "";
            const imgHtml = c.imageUri
                ? `<img src="${toScryfallThumb(c.imageUri)}" alt="" loading="lazy" class="w-8 h-11 object-cover border border-[#263245] bg-[#10141D] flex-shrink-0">`
                : `<div class="w-8 h-11 border border-[#263245] bg-[#10141D] flex-shrink-0"></div>`;
            return `
                <tr class="border-b border-[#263245]/60 hover:bg-[#161C28] font-mono text-xs">
                    <td class="p-2 w-10">${imgHtml}</td>
                    <td class="p-2 min-w-0">
                        <div class="font-bold text-white truncate">${_buyoutEsc(c.name)}</div>
                        <div class="text-[10px] text-[#94A3B8] flex flex-wrap items-center gap-1 mt-0.5">
                            ${c.setName ? `<span>${_buyoutEsc(c.setName)}</span>` : ""}
                            <span class="text-[#00CED1]">${_buyoutEsc(c.condition)}</span>
                            <span>&bull; ${_buyoutEsc(c.printing)}</span>
                            ${warnBadge}
                        </div>
                    </td>
                    <td class="p-2 text-right whitespace-nowrap">
                        <div class="font-bold text-[#2DD4BF]">$${c.price.toFixed(2)}</div>
                        <div class="text-[10px] text-[#64748B]">${c.baseMarketPrice ? `Mkt $${c.baseMarketPrice.toFixed(2)} ` : ""}${deltaHtml}</div>
                    </td>
                    <td class="p-2 text-right whitespace-nowrap">
                        <a href="${_buyoutEsc(c.buyUrl)}" target="_blank" rel="noopener" class="btn-crimson inline-block px-2.5 py-1 text-[10px] font-bold uppercase">Buy &rarr;</a>
                    </td>
                </tr>
            `;
        }).join("");

        html += `
            <div class="bg-[#1B2230] border-2 border-[#263245] hover:border-[#2DD4BF]/70 p-4 font-mono space-y-3 transition">
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-[#263245] pb-3">
                    <div>
                        <div class="flex items-center flex-wrap gap-2">
                            <span class="text-xs font-bold text-[#2DD4BF]">PACKAGE #${pIdx + 1}</span>
                            ${typeBadge}
                            ${pkg.gold_seller ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/40 text-[10px] px-1.5 py-0.2 font-bold">★ Gold</span>` : ""}
                        </div>
                        <div class="flex flex-wrap items-center gap-2 mt-1">
                            <h4 class="text-base font-heading font-black text-white uppercase tracking-wider">${_buyoutEsc(pkg.vendor_name)}</h4>
                            ${pkg.seller_key && typeof renderTcgSellerKeyBadge === "function" ? renderTcgSellerKeyBadge(pkg.seller_key, pkg.vendor_name) : ""}
                        </div>
                        ${pkg.seller_rating ? `<div class="text-[11px] text-[#94A3B8]">★ ${pkg.seller_rating}% &bull; ${_buyoutEsc(pkg.seller_sales)} Sales</div>` : ""}
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5">
                        ${pkg.seller_key ? `<button type="button" onclick="if (typeof openSellerInScout === 'function') openSellerInScout('${_buyoutEsc(pkg.seller_key)}', '${_buyoutEsc((pkg.vendor_name || '').replace(/'/g, "\\'"))}', 'Tag Buyout', true)" class="btn-bridge px-2.5 py-1.5 text-xs bg-[#10B981]/20 text-[#10B981] hover:bg-[#10B981] hover:text-[#10141D] border border-[#10B981]/50 font-bold uppercase transition" title="Run Seller Scout on ${_buyoutEsc(pkg.vendor_name)}">🎯 Scout Store</button>` : ""}
                        <button type="button" onclick="copyBuyoutPackageMassEntry(${pIdx})" class="btn-bridge px-2.5 py-1.5 text-xs bg-[#2DD4BF]/20 text-[#2DD4BF] hover:bg-[#2DD4BF] hover:text-[#10141D] border border-[#2DD4BF]/50 font-bold uppercase">
                            🛒 Mass Entry
                        </button>
                        <button type="button" onclick="copyBuyoutPackageList(${pIdx})" class="btn-bridge px-2.5 py-1.5 text-xs text-[#94A3B8] hover:text-white uppercase">
                            📋 Copy List
                        </button>
                        <a href="${_buyoutEsc(pkg.store_url)}" target="_blank" rel="noopener" class="btn-bridge px-2.5 py-1.5 text-xs text-[#00CED1] hover:text-white uppercase font-bold">
                            🏪 Storefront
                        </a>
                    </div>
                </div>

                <div class="grid grid-cols-3 gap-2 bg-[#10141D] p-2.5 border border-[#263245] text-xs">
                    <div>
                        <span class="text-[10px] text-[#94A3B8] uppercase block">${pkg.card_count} Card${pkg.card_count === 1 ? "" : "s"} Subtotal</span>
                        <span class="font-bold text-white text-sm">$${pkg.subtotal.toFixed(2)}</span>
                    </div>
                    <div>
                        <span class="text-[10px] text-[#94A3B8] uppercase block">Est. Shipping</span>
                        <span class="text-sm">${shipBadge}</span>
                    </div>
                    <div class="text-right">
                        <span class="text-[10px] text-[#94A3B8] uppercase block">Package Landed</span>
                        <span class="font-bold text-[#2DD4BF] text-sm">$${pkg.landed_total.toFixed(2)}</span>
                    </div>
                </div>

                <div class="border border-[#263245] bg-[#10141D] overflow-x-auto">
                    <table class="w-full text-left border-collapse">
                        <thead>
                            <tr class="border-b border-[#263245] bg-[#161C28] text-[10px] text-[#94A3B8] uppercase">
                                <th class="p-2 w-10">Art</th>
                                <th class="p-2">Card</th>
                                <th class="p-2 text-right">Price</th>
                                <th class="p-2 text-right">Link</th>
                            </tr>
                        </thead>
                        <tbody>${rowsHtml}</tbody>
                    </table>
                </div>
            </div>
        `;
    });

    container.innerHTML = html;
}

function renderDedicatedSitesLeaderboard(sites) {
    const box = document.getElementById("buyout-dedicated-leaderboard");
    if (!box) return;
    if (!sites || sites.length === 0) {
        box.classList.add("hidden");
        box.innerHTML = "";
        return;
    }

    const rows = sites.map(s => {
        const fillCell = s.with_tcg_fill
            ? `<button type="button" onclick="selectDedicatedFillPlan('${_buyoutEsc(s.store_name)}')"
                class="text-xs font-bold text-[#2DD4BF] hover:underline text-right"
                title="View plan: ${s.store_name} + TCGplayer fill for ${s.missing_count} missing card(s)">
                $${s.with_tcg_fill.landed_total.toFixed(2)} (${s.with_tcg_fill.package_count} pkg) &rarr;
               </button>`
            : (s.missing_count === 0 && s.in_stock_count > 0
                ? `<span class="text-[#10B981] text-[10px] font-bold uppercase">100% Covered</span>`
                : `<span class="text-[#64748B]">—</span>`);

        const missingDetail = s.missing_count > 0
            ? `<details class="mt-1"><summary class="text-[10px] text-[#F59E0B] cursor-pointer">${s.missing_count} missing</summary><div class="text-[10px] text-[#94A3B8] mt-1">${s.missing_cards.map(m => _buyoutEsc(m.name)).join(", ")}</div></details>`
            : `<span class="text-[10px] text-[#10B981]">All in stock</span>`;

        return `
            <tr class="border-b border-[#263245] hover:bg-[#161C28]">
                <td class="p-2.5 font-bold text-white">${_buyoutEsc(s.store_name)}${missingDetail}</td>
                <td class="p-2.5 text-center">${s.in_stock_count} / ${s.total_cards} <span class="text-[#64748B]">(${s.coverage_pct}%)</span></td>
                <td class="p-2.5 text-right text-white">$${s.subtotal.toFixed(2)}</td>
                <td class="p-2.5 text-right ${s.est_shipping === 0 && s.in_stock_count > 0 ? "text-[#10B981] font-bold" : "text-[#94A3B8]"}">
                    ${s.in_stock_count === 0 ? "—" : (s.est_shipping === 0 ? "FREE" : `$${s.est_shipping.toFixed(2)}`)}
                </td>
                <td class="p-2.5 text-right font-bold text-[#00CED1]">${s.in_stock_count > 0 ? `$${s.landed_total.toFixed(2)}` : "—"}</td>
                <td class="p-2.5 text-right">${fillCell}</td>
            </tr>
        `;
    }).join("");

    box.classList.remove("hidden");
    box.innerHTML = `
        <div class="bg-[#1B2230] border border-[#263245] p-4 space-y-2.5 font-mono">
            <div class="flex items-center justify-between">
                <span class="text-xs font-bold text-[#C4B5FD] uppercase tracking-wider">DEDICATED SITES LEADERBOARD (+ 1-SITE + TCGPLAYER FILL)</span>
            </div>
            <div class="overflow-x-auto border border-[#263245] bg-[#10141D]">
                <table class="w-full text-left text-xs">
                    <thead class="bg-[#161C28] text-[#94A3B8] uppercase text-[10px] border-b border-[#263245]">
                        <tr>
                            <th class="p-2.5">Store</th>
                            <th class="p-2.5 text-center">In-Stock</th>
                            <th class="p-2.5 text-right">Subtotal</th>
                            <th class="p-2.5 text-right">Shipping</th>
                            <th class="p-2.5 text-right">Site Total</th>
                            <th class="p-2.5 text-right">Site + TCG Fill</th>
                        </tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>
        </div>
    `;
}

function renderUncoveredCardsNotice(data) {
    const box = document.getElementById("buyout-uncovered-container");
    if (!box) return;
    const uncov = data.uncovered_cards || [];
    if (uncov.length === 0) {
        box.classList.add("hidden");
        box.innerHTML = "";
        return;
    }
    box.classList.remove("hidden");
    box.innerHTML = `
        <div class="bg-[#1B2230] border border-[#F59E0B]/50 p-4 font-mono text-xs space-y-1.5">
            <div class="text-[#F59E0B] font-bold uppercase">⚠ ${uncov.length} Card(s) Out of Stock Across All Enabled Sources</div>
            <div class="text-[#94A3B8]">${uncov.map(c => _buyoutEsc(c.name)).join(" • ")}</div>
        </div>
    `;
}

function copyBuyoutPackageMassEntry(pkgIndex) {
    if (!activeBuyoutPlanObj || !activeBuyoutPlanObj.packages[pkgIndex]) return;
    const pkg = activeBuyoutPlanObj.packages[pkgIndex];
    const text = pkg.mass_entry_text || "";
    navigator.clipboard.writeText(text).then(() => {
        if (typeof showToast === "function") {
            showToast(`Copied ${pkg.card_count} cards for ${pkg.vendor_name} Mass Entry!`, "success");
        }
        if (pkg.mass_entry_url) {
            window.open(pkg.mass_entry_url, "_blank", "noopener,noreferrer");
        }
    }).catch(() => {
        if (pkg.mass_entry_url) window.open(pkg.mass_entry_url, "_blank", "noopener,noreferrer");
    });
}

function copyBuyoutPackageList(pkgIndex) {
    if (!activeBuyoutPlanObj || !activeBuyoutPlanObj.packages[pkgIndex]) return;
    const pkg = activeBuyoutPlanObj.packages[pkgIndex];
    const keyTag = pkg.seller_key ? ` [${pkg.seller_key}]` : "";
    let text = `${pkg.vendor_name}${keyTag} (${pkg.card_count} cards | Subtotal: $${pkg.subtotal.toFixed(2)} | Ship: $${pkg.est_shipping.toFixed(2)} | Total: $${pkg.landed_total.toFixed(2)})\n`;
    text += `--------------------------------------------------\n`;
    (pkg.cards || []).forEach(c => {
        text += `1x ${c.name} (${c.condition}, ${c.printing}) - $${c.price.toFixed(2)}\n`;
    });
    navigator.clipboard.writeText(text).then(() => {
        if (typeof showToast === "function") showToast(`Copied ${pkg.vendor_name} list to clipboard!`, "success");
    });
}

function copyFullBuyoutPlan() {
    if (!activeBuyoutPlanObj) return;
    const p = activeBuyoutPlanObj;
    let text = `CHIMAERA TAG BUYOUT PLAN (${p.strategy_label})\n`;
    text += `Tag: ${lastBuyoutData?.tag || ""} | Cards: ${p.covered_count}/${p.total_cards} | Packages: ${p.package_count} | Landed Total: $${p.landed_total.toFixed(2)}\n`;
    text += `==================================================\n`;
    (p.packages || []).forEach((pkg, i) => {
        const keyTag = pkg.seller_key ? ` [${pkg.seller_key}]` : "";
        text += `\n[${i + 1}] ${pkg.vendor_name}${keyTag} — ${pkg.card_count} cards ($${pkg.subtotal.toFixed(2)} + $${pkg.est_shipping.toFixed(2)} ship = $${pkg.landed_total.toFixed(2)})\n`;
        (pkg.cards || []).forEach(c => {
            text += `  1x ${c.name} (${c.condition}) - $${c.price.toFixed(2)}\n`;
        });
    });
    navigator.clipboard.writeText(text).then(() => {
        if (typeof showToast === "function") showToast("Copied full Tag Buyout plan to clipboard!", "success");
    });
}
