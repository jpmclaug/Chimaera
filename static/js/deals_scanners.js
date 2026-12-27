// =========================================================================
// TCGplayer Seller Lot Finder (Consolidation & Budget Optimizer)
// =========================================================================
let currentLotFinderMode = "lots";
let currentSellerLots = [];
let currentNearMissLots = [];
let currentLotScanResponse = null;
let lotSellerViewTabs = {}; // sellerRef -> "qualifying" | "above" | "all"
let lotSelectedAboveCards = {}; // sellerRef -> Set<cardKey>
let lotGlobalViewMode = "qualifying"; // "qualifying" | "above" | "all"
let lotAboveSortMode = "closest"; // "closest" | "price"
let selectedAnchorCards = []; // [{ id: number, name: string, setCode: string }]
let anchorMatchMode = "all"; // "all" | "any"

function switchDealsSection(section) {
    const singleContainer = document.getElementById("deals-single-container");
    const lotsContainer = document.getElementById("deals-lot-finder-container");
    const sealedContainer = document.getElementById("deals-sealed-finder-container");
    const retailersContainer = document.getElementById("deals-retailers-container");
    const scoutContainer = document.getElementById("deals-seller-scout-container");
    const buyoutContainer = document.getElementById("deals-tag-buyout-container");
    const btnSingle = document.getElementById("btn-deals-sec-single");
    const btnLots = document.getElementById("btn-deals-sec-lots");
    const btnSealed = document.getElementById("btn-deals-sec-sealed");
    const btnRetailers = document.getElementById("btn-deals-sec-retailers");
    const btnScout = document.getElementById("btn-deals-sec-scout");
    const btnBuyout = document.getElementById("btn-deals-sec-buyout");

    if (!singleContainer || !lotsContainer) return;

    const inactiveCls = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 text-[#94A3B8] hover:text-white hover:bg-[#10141D]";

    singleContainer.classList.add("hidden");
    lotsContainer.classList.add("hidden");
    if (sealedContainer) sealedContainer.classList.add("hidden");
    if (retailersContainer) retailersContainer.classList.add("hidden");
    if (scoutContainer) scoutContainer.classList.add("hidden");
    if (buyoutContainer) buyoutContainer.classList.add("hidden");
    if (btnSingle) btnSingle.className = inactiveCls;
    if (btnLots) btnLots.className = inactiveCls;
    if (btnSealed) btnSealed.className = inactiveCls;
    if (btnRetailers) btnRetailers.className = inactiveCls;
    if (btnScout) btnScout.className = inactiveCls;
    if (btnBuyout) btnBuyout.className = inactiveCls;

    if (section === "lots") {
        lotsContainer.classList.remove("hidden");
        if (btnLots) {
            btnLots.className = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 bg-[#00CED1] text-[#10141D]";
        }
        try { history.replaceState(null, "", "#lots"); } catch (e) {}
    } else if (section === "sealed" && sealedContainer) {
        sealedContainer.classList.remove("hidden");
        if (btnSealed) {
            btnSealed.className = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 bg-[#F59E0B] text-[#10141D]";
        }
        try { history.replaceState(null, "", "#sealed"); } catch (e) {}
        initSealedProductFinder();
    } else if (section === "retailers" && retailersContainer) {
        retailersContainer.classList.remove("hidden");
        if (btnRetailers) {
            btnRetailers.className = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 bg-[#8B5CF6] text-white";
        }
        try { history.replaceState(null, "", "#retailers"); } catch (e) {}
    } else if (section === "scout" && scoutContainer) {
        scoutContainer.classList.remove("hidden");
        if (btnScout) {
            btnScout.className = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 scout-tab-active";
        }
        try { history.replaceState(null, "", "#scout"); } catch (e) {}
        if (typeof initSellerScout === "function") initSellerScout();
    } else if (section === "buyout" && buyoutContainer) {
        buyoutContainer.classList.remove("hidden");
        if (btnBuyout) {
            btnBuyout.className = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 buyout-tab-active";
        }
        try { history.replaceState(null, "", "#buyout"); } catch (e) {}
        if (typeof initTagBuyout === "function") initTagBuyout();
    } else {
        singleContainer.classList.remove("hidden");
        if (btnSingle) {
            btnSingle.className = "py-2 px-3 text-xs font-mono font-bold uppercase transition flex items-center justify-center space-x-2 bg-[#DC143C] text-white";
        }
        try { history.replaceState(null, "", "#single"); } catch (e) {}
    }
}

function setLotFinderMode(mode) {
    currentLotFinderMode = mode;
    const modes = ["lots", "anchor_card", "dollar_amount"];
    modes.forEach(m => {
        const btn = document.getElementById(`btn-mode-${m}`);
        if (btn) {
            if (m === mode) {
                btn.className = "lot-mode-btn active p-2.5 sm:p-3 text-left border border-[#00CED1] bg-[#00CED1]/10 text-white transition";
            } else {
                btn.className = "lot-mode-btn p-2.5 sm:p-3 text-left border border-[#263245] bg-[#10141D] text-[#94A3B8] hover:text-white transition";
            }
        }
    });

    const anchorBox = document.getElementById("lot-anchor-card-box");
    const dollarBox = document.getElementById("lot-dollar-amount-box");

    if (anchorBox) {
        if (mode === "anchor_card") anchorBox.classList.remove("hidden");
        else anchorBox.classList.add("hidden");
    }

    if (dollarBox) {
        if (mode === "dollar_amount") dollarBox.classList.remove("hidden");
        else dollarBox.classList.add("hidden");
    }
}

function setAnchorMatchMode(mode) {
    anchorMatchMode = mode === "any" ? "any" : "all";
    const btnAll = document.getElementById("btn-anchor-match-all");
    const btnAny = document.getElementById("btn-anchor-match-any");
    const activeCls = "px-2 py-0.5 border border-[#00CED1] bg-[#00CED1]/15 text-[#00CED1] font-bold uppercase transition";
    const inactiveCls = "px-2 py-0.5 border border-[#263245] bg-[#161C28] text-[#94A3B8] hover:text-white font-bold uppercase transition";
    if (btnAll) btnAll.className = anchorMatchMode === "all" ? activeCls : inactiveCls;
    if (btnAny) btnAny.className = anchorMatchMode === "any" ? activeCls : inactiveCls;
}

function filterAnchorCardOptions() {
    const filterInput = document.getElementById("lot-anchor-card-filter");
    const select = document.getElementById("lot-anchor-card-select");
    if (!select) return;
    const query = (filterInput?.value || "").trim().toLowerCase();
    Array.from(select.options).forEach((opt, idx) => {
        if (idx === 0) return; // keep placeholder
        const text = (opt.textContent || "").toLowerCase();
        opt.hidden = query ? !text.includes(query) : false;
    });
}

function addAnchorCardById(cardId) {
    const select = document.getElementById("lot-anchor-card-select");
    const id = parseInt(cardId, 10);
    if (!select || !Number.isFinite(id) || id <= 0) return null;

    const existing = selectedAnchorCards.find(c => c.id === id);
    if (existing) return existing;

    const opt = Array.from(select.options).find(o => parseInt(o.value, 10) === id);
    if (!opt) return null;

    const card = {
        id,
        name: opt.dataset?.name || opt.textContent?.trim() || "",
        setCode: opt.dataset?.set || "",
        collectorNumber: opt.dataset?.collectorNumber || "",
        finish: opt.dataset?.finish || "",
        flavor: opt.dataset?.flavor || "",
    };
    selectedAnchorCards.push(card);
    renderSelectedAnchorCards();
    return card;
}

function addAnchorCardFromSelect() {
    const select = document.getElementById("lot-anchor-card-select");
    if (!select || !select.value) return;
    addAnchorCardById(select.value);
    select.value = "";
}

function openLotFinderWithAnchors(cardIds, options = {}) {
    const idList = Array.isArray(cardIds) ? cardIds : [cardIds];
    switchDealsSection("lots");
    setLotFinderMode("anchor_card");

    if (options.replace !== false) {
        selectedAnchorCards = [];
        renderSelectedAnchorCards();
    }

    if (options.matchMode === "any" || options.matchMode === "all") {
        setAnchorMatchMode(options.matchMode);
    }

    const added = [];
    idList.forEach(rawId => {
        const card = addAnchorCardById(rawId);
        if (card && !added.some(c => c.id === card.id)) {
            added.push(card);
        }
    });

    const statusText = document.getElementById("lot-status-text");
    if (added.length > 0) {
        if (statusText) {
            const label = added.length === 1
                ? `Anchor selected: ${added[0].name}`
                : `${added.length} anchor cards selected`;
            statusText.textContent = `${label} — adjust filters or click SCAN TCGPLAYER SELLERS.`;
        }
        if (options.scroll !== false) {
            const anchorBox = document.getElementById("lot-anchor-card-box") || document.getElementById("deals-lot-finder-container");
            if (anchorBox && typeof anchorBox.scrollIntoView === "function") {
                anchorBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
            }
        }
        if (options.autorun) {
            runTcgplayerLotScan();
        }
    } else if (typeof showToast === "function") {
        showToast("That watchlist card is not available as an active anchor card.", "warning");
    }

    return added;
}

function initLotFinderFromUrl() {
    const params = new URLSearchParams(window.location.search || "");
    const rawIds = [];

    params.getAll("anchor_id").forEach(val => {
        const clean = (val || "").trim();
        if (clean) rawIds.push(clean);
    });

    const multiAnchors = (params.get("anchor_ids") || "").trim();
    if (multiAnchors) {
        multiAnchors.split(",").forEach(part => {
            const clean = part.trim();
            if (clean) rawIds.push(clean);
        });
    }

    const uniqueIds = [];
    rawIds.forEach(raw => {
        const parsed = parseInt(raw, 10);
        if (Number.isFinite(parsed) && parsed > 0 && !uniqueIds.includes(parsed)) {
            uniqueIds.push(parsed);
        }
    });

    if (uniqueIds.length === 0) return false;

    const matchMode = (params.get("anchor_match") || "").trim().toLowerCase();
    const autorun = params.get("autorun") === "1";

    openLotFinderWithAnchors(uniqueIds, {
        replace: true,
        matchMode: (matchMode === "any" || matchMode === "all") ? matchMode : undefined,
        autorun,
        scroll: false,
    });
    return true;
}

function removeAnchorCard(cardId) {
    selectedAnchorCards = selectedAnchorCards.filter(c => c.id !== cardId);
    renderSelectedAnchorCards();
}

function clearAnchorCards() {
    selectedAnchorCards = [];
    renderSelectedAnchorCards();
}

function renderSelectedAnchorCards() {
    const container = document.getElementById("lot-anchor-selected-list");
    if (!container) return;

    if (selectedAnchorCards.length === 0) {
        container.innerHTML = `<span class="text-[11px] text-[#64748B] font-mono italic">No anchor cards selected yet. Pick one or more from the dropdown above.</span>`;
        return;
    }

    const chipsHtml = selectedAnchorCards.map(c => {
        const flavorLabel = c.flavor ? ` (${escapeHtml(c.flavor)})` : "";
        const metaParts = [];
        if (c.setCode && c.setCode.toUpperCase() !== "ANY") {
            metaParts.push(`${c.setCode.toUpperCase()}${c.collectorNumber ? ` #${c.collectorNumber}` : ""}`);
        }
        if (c.finish && c.finish.toLowerCase() !== "any") {
            metaParts.push(c.finish.toUpperCase());
        }
        const setLabel = metaParts.length > 0 ? ` <span class="text-[#94A3B8]">[${escapeHtml(metaParts.join(" • "))}]</span>` : "";
        return `
            <span class="inline-flex items-center gap-1.5 px-2 py-1 bg-[#00CED1]/15 border border-[#00CED1]/50 text-[#00CED1] text-[11px] font-mono font-bold">
                <span>🎯 ${escapeHtml(c.name)}${flavorLabel}${setLabel}</span>
                <button type="button" onclick="removeAnchorCard(${c.id})" class="text-[#94A3B8] hover:text-white leading-none" title="Remove anchor">&times;</button>
            </span>
        `;
    }).join("");

    const clearBtn = selectedAnchorCards.length > 1
        ? `<button type="button" onclick="clearAnchorCards()" class="text-[10px] font-mono text-[#94A3B8] hover:text-[#FF3358] underline ml-1">Clear All</button>`
        : "";

    container.innerHTML = chipsHtml + clearBtn;
}

function applyDollarPreset(preset) {
    const maxPrice = document.getElementById("lot-max-card-price");
    const targetBundle = document.getElementById("lot-target-bundle-amount");
    const bundleType = document.getElementById("lot-bundle-amount-type");

    if (!maxPrice || !targetBundle || !bundleType) return;

    if (preset === "free_ship") {
        targetBundle.value = "5.00";
        bundleType.value = "min_threshold";
        showToast("Set $5.00 minimum spend goal (TCGplayer free shipping threshold).", "info");
    } else if (preset === "budget_2") {
        maxPrice.value = "2.00";
        showToast("Filtering watchlist to singles under $2.00.", "info");
    } else if (preset === "budget_5") {
        maxPrice.value = "5.00";
        showToast("Filtering watchlist to staples under $5.00.", "info");
    } else if (preset === "bundle_25") {
        targetBundle.value = "25.00";
        bundleType.value = "max_budget";
        showToast("Set $25.00 cart budget target.", "info");
    } else if (preset === "clear") {
        maxPrice.value = "";
        targetBundle.value = "";
        bundleType.value = "max_budget";
        showToast("Cleared dollar amount presets.", "info");
    }
}

async function runTcgplayerLotScan() {
    const btn = document.getElementById("btn-run-lot-scan");
    const btnLabel = document.getElementById("lot-scan-btn-label");
    const spinner = document.getElementById("lot-scan-spinner");
    const statusText = document.getElementById("lot-status-text");

    const minCards = parseInt(document.getElementById("lot-min-cards")?.value || "5", 10);
    const priceTolerance = document.getElementById("lot-price-tolerance")?.value || "decent_10";
    const tagFilter = document.getElementById("lot-tag-filter")?.value || "all";
    const allowMp = document.getElementById("lot-allow-mp")?.checked || false;

    const anchorSelect = document.getElementById("lot-anchor-card-select");
    const anchorCardIds = selectedAnchorCards.map(c => c.id);
    const anchorCardNames = selectedAnchorCards.map(c => c.name);

    if (currentLotFinderMode === "anchor_card" && anchorCardIds.length === 0) {
        showToast("Please choose at least one anchor card from your watchlist.", "warning");
        if (anchorSelect) anchorSelect.focus();
        return;
    }

    const maxCardPrice = document.getElementById("lot-max-card-price")?.value || null;
    const targetBundleAmount = document.getElementById("lot-target-bundle-amount")?.value || null;
    const bundleAmountType = document.getElementById("lot-bundle-amount-type")?.value || "max_budget";
    const englishOnly = document.getElementById("lot-english-only") ? document.getElementById("lot-english-only").checked : true;

    if (btn) btn.disabled = true;
    if (spinner) spinner.classList.remove("hidden");
    if (btnLabel) btnLabel.textContent = "SCANNING MARKET...";
    if (statusText) statusText.textContent = "Querying live TCGplayer seller inventories across watchlist...";

    showToast("Launching TCGplayer seller lot scan...", "info");

    const payload = {
        mode: currentLotFinderMode,
        min_cards: minCards,
        price_tolerance_mode: priceTolerance,
        tag_filter: tagFilter,
        allow_mp: allowMp,
        english_only: englishOnly,
        anchor_card_ids: anchorCardIds,
        anchor_card_names: anchorCardNames,
        anchor_match_mode: anchorMatchMode,
        max_card_price: maxCardPrice,
        target_bundle_amount: targetBundleAmount,
        bundle_amount_type: bundleAmountType,
    };

    try {
        const resp = await fetch("/api/deals/tcgplayer-lots", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });

        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to scan TCGplayer seller lots.");
        }

        currentSellerLots = data.sellers || [];
        currentNearMissLots = data.near_miss_sellers || [];
        currentLotScanResponse = data;
        lotSellerViewTabs = {};
        lotSelectedAboveCards = {};
        lotGlobalViewMode = "qualifying";
        lotAboveSortMode = "closest";
        renderSellerLotResults(data);

        const nearMissCount = currentNearMissLots.length;
        const aboveTotal = currentSellerLots.reduce((acc, s) => acc + Number(s.aboveToleranceCount || 0), 0);
        if (statusText) {
            const extraBits = [];
            if (aboveTotal > 0) extraBits.push(`${aboveTotal} over-threshold watchlist matches`);
            if (nearMissCount > 0) extraBits.push(`${nearMissCount} near-miss store(s)`);
            const suffix = extraBits.length ? ` · ${extraBits.join(", ")}` : "";
            statusText.textContent = `Scan complete: Found ${data.total_sellers_found} qualifying sellers across ${data.scanned_cards_count} monitored cards${suffix} (${data.duration_seconds}s).`;
        }

        if (data.total_sellers_found > 0) {
            showToast(`Found ${data.total_sellers_found} seller lots holding ${minCards}+ watchlist cards!`, "success");
        } else if (nearMissCount > 0) {
            showToast(`0 stores reached ${minCards}+ at strict threshold, but ${nearMissCount} near-miss store(s) stocked ${minCards}+ watchlist cards above threshold.`, "info");
        } else {
            showToast(`No sellers found matching ${minCards}+ cards with current filters. Try relaxing price tolerance or min cards.`, "info");
        }
    } catch (err) {
        console.error("Error during TCGplayer lot scan:", err);
        showToast(err.message || "Failed to complete seller lot scan.", "error");
        if (statusText) statusText.textContent = `Scan failed: ${err.message}`;
    } finally {
        if (btn) btn.disabled = false;
        if (spinner) spinner.classList.add("hidden");
        if (btnLabel) btnLabel.textContent = "🔍 SCAN TCGPLAYER SELLERS";
    }
}

function _getLotSellerByRef(sellerRef) {
    if (typeof sellerRef === "number") {
        return currentSellerLots[sellerRef] || null;
    }
    const str = String(sellerRef || "");
    if (str.startsWith("near-")) {
        const idx = parseInt(str.slice(5), 10);
        return isNaN(idx) ? null : (currentNearMissLots[idx] || null);
    }
    if (str.startsWith("qual-")) {
        const idx = parseInt(str.slice(5), 10);
        return isNaN(idx) ? null : (currentSellerLots[idx] || null);
    }
    const num = parseInt(str, 10);
    return isNaN(num) ? null : (currentSellerLots[num] || null);
}

function _lotCardKey(card) {
    return `${card.slotKey || card.id || card.name || "c"}_${card.productId || card.condition || "0"}`;
}

function _sortAboveToleranceCards(cards) {
    const arr = (cards || []).slice();
    if (lotAboveSortMode === "price") {
        arr.sort((a, b) => {
            const aAnc = a.isAnchor ? 0 : 1;
            const bAnc = b.isAnchor ? 0 : 1;
            if (aAnc !== bAnc) return aAnc - bAnc;
            return Number(a.price || 0) - Number(b.price || 0);
        });
    } else {
        arr.sort((a, b) => {
            const aAnc = a.isAnchor ? 0 : 1;
            const bAnc = b.isAnchor ? 0 : 1;
            if (aAnc !== bAnc) return aAnc - bAnc;
            const aPct = a.overThresholdPct != null ? Number(a.overThresholdPct) : (a.deltaPct != null ? Number(a.deltaPct) : 999999);
            const bPct = b.overThresholdPct != null ? Number(b.overThresholdPct) : (b.deltaPct != null ? Number(b.deltaPct) : 999999);
            if (aPct !== bPct) return aPct - bPct;
            const aAmt = a.overThresholdAmt != null ? Number(a.overThresholdAmt) : Number(a.price || 0);
            const bAmt = b.overThresholdAmt != null ? Number(b.overThresholdAmt) : Number(b.price || 0);
            if (aAmt !== bAmt) return aAmt - bAmt;
            return Number(a.price || 0) - Number(b.price || 0);
        });
    }
    return arr;
}

function _formatSignedPct(val) {
    if (val === null || val === undefined || isNaN(Number(val))) return "";
    const num = Number(val);
    return `${num > 0 ? "+" : ""}${num}%`;
}

function setLotGlobalViewMode(mode) {
    lotGlobalViewMode = (mode === "above" || mode === "all") ? mode : "qualifying";
    currentSellerLots.forEach((s, idx) => {
        const ref = `qual-${idx}`;
        if (lotGlobalViewMode === "qualifying") {
            lotSellerViewTabs[ref] = "qualifying";
        } else if (Number(s.aboveToleranceCount || 0) > 0) {
            lotSellerViewTabs[ref] = lotGlobalViewMode;
        } else {
            lotSellerViewTabs[ref] = "qualifying";
        }
    });
    if (currentLotScanResponse) {
        renderSellerLotResults(currentLotScanResponse);
    }
}

function setLotAboveSortMode(mode) {
    lotAboveSortMode = mode === "price" ? "price" : "closest";
    if (currentLotScanResponse) {
        renderSellerLotResults(currentLotScanResponse);
    }
}

function setLotSellerViewTab(sellerRef, tab, scrollToTable) {
    lotSellerViewTabs[sellerRef] = tab;
    if (currentLotScanResponse) {
        renderSellerLotResults(currentLotScanResponse);
    }
    if (scrollToTable) {
        const el = document.getElementById(`seller-lot-tabs-${sellerRef}`);
        if (el && typeof el.scrollIntoView === "function") {
            el.scrollIntoView({ behavior: "smooth", block: "nearest" });
        }
    }
}

function toggleLotAboveCardSelection(sellerRef, cardKey, checked) {
    if (!lotSelectedAboveCards[sellerRef]) {
        lotSelectedAboveCards[sellerRef] = new Set();
    }
    if (checked) lotSelectedAboveCards[sellerRef].add(cardKey);
    else lotSelectedAboveCards[sellerRef].delete(cardKey);
    if (currentLotScanResponse) {
        renderSellerLotResults(currentLotScanResponse);
    }
}

function clearLotAboveCardSelection(sellerRef) {
    if (lotSelectedAboveCards[sellerRef]) {
        lotSelectedAboveCards[sellerRef].clear();
    }
    if (currentLotScanResponse) {
        renderSellerLotResults(currentLotScanResponse);
    }
}

function _getSelectedAboveCardsForSeller(sellerRef, seller) {
    const set = lotSelectedAboveCards[sellerRef];
    if (!set || !set.size) return [];
    return (seller.aboveToleranceCards || []).filter((c) => set.has(_lotCardKey(c)));
}

function _renderLotCardTableRow(seller, sellerRef, card, idx, isAbove) {
    const binderBadge = card.inBinder ? `
        <span class="bg-[#10B981]/20 text-[#10B981] border border-[#10B981]/40 text-[9px] px-1 py-0.2 uppercase font-bold" title="In Binder (${card.binderCount})">
            💼 IN BINDER (${card.binderCount})
        </span>
    ` : "";

    const tagBadge = card.tag ? `<span class="bg-[#9333EA]/20 text-[#C084FC] border border-[#9333EA]/40 text-[9px] px-1 py-0.2 uppercase font-bold">🏷️ ${escapeHtml(card.tag)}</span>` : "";
    const anchorBadge = card.isAnchor ? `<span class="bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/50 text-[9px] px-1 py-0.2 uppercase font-bold">🎯 ANCHOR</span>` : "";
    const exactPrintBadge = card.isSpecificVersion
        ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/40 text-[9px] px-1 py-0.2 uppercase font-bold" title="Exact Printing Matched">${escapeHtml((card.setCode || "").toUpperCase())}${card.collectorNumber ? ` #${escapeHtml(card.collectorNumber)}` : ""}</span>`
        : "";
    const displayTitle = (card.isSpecificVersion && card.productName) ? card.productName : card.name;

    const baseMktText = card.baseMarketPrice ? `$${Number(card.baseMarketPrice).toFixed(2)}` : "--";
    const deltaPctNum = (card.deltaPct !== null && card.deltaPct !== undefined) ? Number(card.deltaPct) : null;
    const deltaBadge = deltaPctNum !== null ? (
        deltaPctNum <= 0
            ? `<span class="text-[#10B981] text-[10px] font-bold">${_formatSignedPct(deltaPctNum)}</span>`
            : `<span class="text-[#F59E0B] text-[10px] font-bold">${_formatSignedPct(deltaPctNum)}</span>`
    ) : "";

    const fancyNotice = card.isFancyTreatment && card.marketPrice ? `
        <span class="text-[9px] text-[#F59E0B] block" title="Special treatment (Edition Market: $${Number(card.marketPrice).toFixed(2)})">
            ★ Premium Edition (Base: ${baseMktText})
        </span>
    ` : "";

    const imgHtml = card.imageUri ? `
        <img src="${toScryfallThumb(card.imageUri)}" alt="${escapeHtml(displayTitle)}" loading="lazy" decoding="async" class="w-8 h-11 object-cover border border-[#263245] bg-[#10141D] flex-shrink-0 cursor-pointer"
            onclick="openCardImageOverlay(this)" data-card-image="${card.imageUri}" data-card-name="${escapeHtml(displayTitle)}">
    ` : `<div class="w-8 h-11 border border-[#263245] bg-[#10141D] flex items-center justify-center text-[8px] text-[#64748B] flex-shrink-0">NO ART</div>`;

    if (!isAbove) {
        const targetInfo = card.targetPrice ? ` &middot; Tgt: $${Number(card.targetPrice).toFixed(2)}` : "";
        return `
            <tr class="border-b border-[#263245]/60 hover:bg-[#161C28] transition font-mono text-xs">
                <td class="p-2 w-10">${imgHtml}</td>
                <td class="p-2 min-w-0">
                    <div class="font-bold text-white truncate" title="${escapeHtml(displayTitle)}">${escapeHtml(displayTitle)}</div>
                    <div class="text-[10px] text-[#94A3B8] truncate flex flex-wrap items-center gap-1 mt-0.5">
                        <span>${escapeHtml(card.setName || "Magic: The Gathering")}</span>
                        <span class="text-[#00CED1]">&bull; ${escapeHtml(card.condition)}</span>
                        <span>&bull; ${escapeHtml(card.printing)}</span>
                        <span class="bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/30 text-[9px] px-1 py-0.2 uppercase font-bold" title="${escapeHtml(card.language || 'English')}">
                            ${escapeHtml(card.languageAbbreviation || "EN")}
                        </span>
                        ${exactPrintBadge}
                        ${anchorBadge}
                        ${tagBadge}
                        ${binderBadge}
                    </div>
                    ${fancyNotice}
                </td>
                <td class="p-2 text-right whitespace-nowrap">
                    <div class="font-bold text-[#00CED1] text-sm">$${Number(card.price).toFixed(2)}</div>
                    <div class="text-[10px] text-[#64748B]" title="Compared to cheapest baseline regular version across printings">
                        Base Mkt: ${baseMktText} ${deltaBadge}${targetInfo}
                    </div>
                </td>
                <td class="p-2 text-right whitespace-nowrap">
                    <div class="flex items-center justify-end space-x-1.5">
                        <a href="${card.storeSearchUrl || card.tcgplayerUrl}" target="_blank" rel="noopener"
                            class="btn-bridge inline-block px-2 py-1 text-[10px] text-[#00CED1] hover:text-white uppercase font-bold"
                            title="Search for this card in ${escapeHtml(seller.sellerName)}'s store">
                            🔍 In Store
                        </a>
                        <a href="${card.tcgplayerUrl}" target="_blank" rel="noopener"
                            class="btn-crimson inline-block px-2.5 py-1 text-[10px] font-bold uppercase tracking-wider">
                            Buy &rarr;
                        </a>
                    </div>
                </td>
            </tr>
        `;
    }

    // Above-threshold watchlist match row
    const cKey = _lotCardKey(card);
    const isSelected = Boolean(lotSelectedAboveCards[sellerRef] && lotSelectedAboveCards[sellerRef].has(cKey));
    const overBits = [];
    if (card.overThresholdAmt !== null && card.overThresholdAmt !== undefined) {
        const pctStr = (card.overThresholdPct !== null && card.overThresholdPct !== undefined)
            ? ` (+${Number(card.overThresholdPct).toFixed(1)}%)`
            : "";
        overBits.push(`+$${Number(card.overThresholdAmt).toFixed(2)} over limit${pctStr}`);
    } else if (deltaPctNum !== null) {
        overBits.push(`${_formatSignedPct(deltaPctNum)} vs market`);
    }
    const overPill = overBits.length
        ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/50 text-[9px] px-1.5 py-0.2 uppercase font-bold">${escapeHtml(overBits[0])}</span>`
        : "";
    const reasonPill = card.priceLabel
        ? `<span class="bg-[#334155]/70 text-[#CBD5E1] text-[9px] px-1 py-0.2 uppercase">${escapeHtml(card.priceLabel)}</span>`
        : "";

    const refParts = [];
    if (card.thresholdPrice) refParts.push(`Limit: $${Number(card.thresholdPrice).toFixed(2)}`);
    if (card.targetPrice) refParts.push(`Tgt: $${Number(card.targetPrice).toFixed(2)}`);
    refParts.push(`Base Mkt: ${baseMktText}`);

    return `
        <tr class="border-b border-[#263245]/60 bg-[#F59E0B]/5 hover:bg-[#F59E0B]/10 transition font-mono text-xs">
            <td class="p-2 w-10">
                <div class="flex items-center gap-1.5">
                    <input type="checkbox" ${isSelected ? "checked" : ""}
                        onchange="toggleLotAboveCardSelection('${escapeHtml(sellerRef)}', '${escapeHtml(cKey)}', this.checked)"
                        title="Include this above-threshold card when copying or opening Mass Entry for this store"
                        class="form-checkbox text-[#F59E0B] rounded-none bg-[#161C28] border-[#F59E0B]/60 cursor-pointer flex-shrink-0">
                    ${imgHtml}
                </div>
            </td>
            <td class="p-2 min-w-0">
                <div class="flex flex-wrap items-center gap-1.5">
                    <span class="font-bold text-white truncate" title="${escapeHtml(displayTitle)}">${escapeHtml(displayTitle)}</span>
                    ${overPill}
                    ${reasonPill}
                </div>
                <div class="text-[10px] text-[#94A3B8] truncate flex flex-wrap items-center gap-1 mt-0.5">
                    <span>${escapeHtml(card.setName || "Magic: The Gathering")}</span>
                    <span class="text-[#F59E0B]">&bull; ${escapeHtml(card.condition)}</span>
                    <span>&bull; ${escapeHtml(card.printing || "Normal")}</span>
                    <span class="bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/30 text-[9px] px-1 py-0.2 uppercase font-bold" title="${escapeHtml(card.language || 'English')}">
                        ${escapeHtml(card.languageAbbreviation || "EN")}
                    </span>
                    ${exactPrintBadge}
                    ${anchorBadge}
                    ${tagBadge}
                    ${binderBadge}
                </div>
                ${fancyNotice}
            </td>
            <td class="p-2 text-right whitespace-nowrap">
                <div class="font-bold text-[#F59E0B] text-sm">$${Number(card.price).toFixed(2)}</div>
                <div class="text-[10px] text-[#94A3B8]">
                    ${refParts.join(" &middot; ")} ${deltaBadge}
                </div>
            </td>
            <td class="p-2 text-right whitespace-nowrap">
                <div class="flex items-center justify-end space-x-1.5">
                    <a href="${card.storeSearchUrl || card.tcgplayerUrl}" target="_blank" rel="noopener"
                        class="btn-bridge inline-block px-2 py-1 text-[10px] text-[#00CED1] hover:text-white uppercase font-bold"
                        title="Search for this card in ${escapeHtml(seller.sellerName)}'s store">
                        🔍 In Store
                    </a>
                    <a href="${card.tcgplayerUrl}" target="_blank" rel="noopener"
                        class="btn-bridge inline-block px-2.5 py-1 text-[10px] text-[#F59E0B] border-[#F59E0B]/50 hover:bg-[#F59E0B] hover:text-[#10141D] font-bold uppercase tracking-wider">
                        Buy &rarr;
                    </a>
                </div>
            </td>
        </tr>
    `;
}

function _renderSingleLotSellerCard(seller, idx, isNearMiss) {
    const sellerRef = isNearMiss ? `near-${idx}` : `qual-${idx}`;
    const aboveCards = _sortAboveToleranceCards(seller.aboveToleranceCards || []);
    const aboveCount = Number(seller.aboveToleranceCount || aboveCards.length || 0);
    const qualCards = seller.cards || [];
    const qualCount = Number(seller.qualifyingCount || qualCards.length || 0);
    const totalMatched = qualCount + aboveCount;

    const defaultTab = isNearMiss ? (qualCount > 0 ? "all" : "above") : "qualifying";
    const activeTab = lotSellerViewTabs[sellerRef] || defaultTab;
    const selectedAbove = _getSelectedAboveCardsForSeller(sellerRef, seller);
    const selectedAboveSum = selectedAbove.reduce((acc, c) => acc + Number(c.price || 0), 0);

    const directBadge = seller.directSeller ? `<span class="bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/40 text-[10px] px-2 py-0.5 font-bold uppercase tracking-wider">TCG Direct</span>` : "";
    const goldBadge = seller.goldSeller ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/40 text-[10px] px-2 py-0.5 font-bold uppercase tracking-wider">★ Gold Star</span>` : "";
    const anchorHeaderBadge = (seller.totalAnchorCount && seller.totalAnchorCount > 1)
        ? `<span class="bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/40 text-[10px] px-2 py-0.5 font-bold uppercase tracking-wider">🎯 ${seller.matchedAnchorCount}/${seller.totalAnchorCount} Anchors</span>`
        : "";
    const nearMissTag = isNearMiss
        ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/60 text-[10px] px-2 py-0.5 font-bold uppercase tracking-wider">⚡ Near Miss</span>`
        : "";

    let bundleSection = "";
    if (seller.bundleInfo) {
        const b = seller.bundleInfo;
        const bLabel = b.bundleType === "min_threshold" ? "Free Shipping Goal" : "Target Budget Cap";
        bundleSection = `
            <div class="mt-3 p-3 bg-[#10B981]/10 border border-[#10B981]/40 font-mono text-xs">
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-1 text-[#10B981] font-bold">
                    <span>🎯 OPTIMAL BUNDLE RECOMMENDATION (${bLabel}):</span>
                    <span>${b.count} Cards &bull; Bundle Total: $${seller.subtotal.toFixed(2)} (Cap: $${b.targetAmount.toFixed(2)})</span>
                </div>
            </div>
        `;
    }

    const nearMissReasonBanner = isNearMiss && seller.missReason ? `
        <div class="p-2.5 bg-[#F59E0B]/10 border border-[#F59E0B]/40 text-[11px] font-mono text-[#FCD34D] flex flex-wrap items-center justify-between gap-2">
            <span>⚠ <strong>Why not in qualifying lots:</strong> ${escapeHtml(seller.missReason)} (${qualCount} at threshold + ${aboveCount} over threshold = ${totalMatched} total watchlist cards in stock)</span>
        </div>
    ` : "";

    const countBadge = seller.bundleInfo ? `
        <span class="bg-[#10B981] text-[#10141D] text-xs px-2.5 py-1.5 font-bold uppercase tracking-wider flex items-center space-x-1.5 flex-shrink-0" title="Target Bundle: ${qualCount} cards totaling $${seller.subtotal.toFixed(2)}">
            <span>🎯 ${qualCount} Bundle Cards ($${seller.subtotal.toFixed(2)})</span>
        </span>
    ` : `
        <span class="${isNearMiss ? "bg-[#334155] text-white" : "bg-[#00CED1] text-[#10141D]"} text-xs px-2.5 py-1.5 font-bold uppercase tracking-wider flex items-center space-x-1.5 flex-shrink-0">
            <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M5 13l4 4L19 7"></path>
            </svg>
            <span>${qualCount} At Threshold</span>
        </span>
    `;

    const aboveHeaderPill = aboveCount > 0 ? `
        <button type="button" onclick="setLotSellerViewTab('${sellerRef}', '${activeTab === "above" ? "qualifying" : "above"}', true)"
            class="text-xs px-2.5 py-1.5 font-bold uppercase tracking-wider flex items-center space-x-1 flex-shrink-0 transition border ${activeTab === "above" || activeTab === "all" ? "bg-[#F59E0B] text-[#10141D] border-[#F59E0B]" : "bg-[#F59E0B]/15 text-[#F59E0B] border-[#F59E0B]/60 hover:bg-[#F59E0B] hover:text-[#10141D]"}"
            title="Click to inspect ${aboveCount} extra watchlist card(s) stocked at ${escapeHtml(seller.sellerName)} above your price threshold">
            <span>⚠ +${aboveCount} Over Threshold</span>
        </button>
    ` : "";

    // Build table rows according to activeTab
    let cardsTableRows = "";
    if (activeTab === "qualifying") {
        cardsTableRows = qualCards.map((c, i) => _renderLotCardTableRow(seller, sellerRef, c, i, false)).join("");
    } else if (activeTab === "above") {
        cardsTableRows = aboveCards.map((c, i) => _renderLotCardTableRow(seller, sellerRef, c, i, true)).join("");
    } else {
        // "all" tab: qualifying cards first, then clear amber divider, then above-threshold cards
        const qualRows = qualCards.map((c, i) => _renderLotCardTableRow(seller, sellerRef, c, i, false)).join("");
        const dividerRow = aboveCards.length > 0 ? `
            <tr class="bg-[#F59E0B]/15 border-y border-[#F59E0B]/50 font-mono text-[10px] uppercase font-bold text-[#F59E0B]">
                <td colspan="4" class="px-3 py-1.5">
                    ⚠ Matched From Watchlist — Above Selected Price Threshold (${aboveCards.length} card${aboveCards.length === 1 ? "" : "s"}, sorted by ${lotAboveSortMode === "price" ? "lowest price" : "closest to limit"} · check boxes to include in Mass Entry)
                </td>
            </tr>
        ` : "";
        const aboveRows = aboveCards.map((c, i) => _renderLotCardTableRow(seller, sellerRef, c, i, true)).join("");
        cardsTableRows = qualRows + dividerRow + aboveRows;
    }

    if (!cardsTableRows) {
        cardsTableRows = `
            <tr class="font-mono text-xs text-[#94A3B8]">
                <td colspan="4" class="p-4 text-center">No cards in this view.</td>
            </tr>
        `;
    }

    // Per-store tabs bar (shown whenever store has above-threshold matches)
    let tabsBarHtml = "";
    if (aboveCount > 0) {
        const tabCls = (isActive, accentBg) => isActive
            ? `px-3 py-1.5 text-[11px] font-bold uppercase transition ${accentBg}`
            : `px-3 py-1.5 text-[11px] font-bold uppercase transition text-[#94A3B8] hover:text-white hover:bg-[#161C28]`;
        const sortControl = (activeTab === "above" || activeTab === "all") ? `
            <div class="flex items-center gap-1.5 text-[10px] ml-auto">
                <span class="text-[#64748B] uppercase">Over-Limit Sort:</span>
                <button type="button" onclick="setLotAboveSortMode('closest')" class="px-2 py-0.5 border ${lotAboveSortMode === "closest" ? "border-[#F59E0B] bg-[#F59E0B]/20 text-[#F59E0B] font-bold" : "border-[#263245] text-[#94A3B8] hover:text-white"}">Closest</button>
                <button type="button" onclick="setLotAboveSortMode('price')" class="px-2 py-0.5 border ${lotAboveSortMode === "price" ? "border-[#F59E0B] bg-[#F59E0B]/20 text-[#F59E0B] font-bold" : "border-[#263245] text-[#94A3B8] hover:text-white"}">Lowest $</button>
            </div>
        ` : "";
        tabsBarHtml = `
            <div id="seller-lot-tabs-${sellerRef}" class="flex flex-wrap items-center gap-1.5 bg-[#10141D] border border-[#263245] p-1 font-mono">
                <button type="button" onclick="setLotSellerViewTab('${sellerRef}', 'qualifying', false)"
                    class="${tabCls(activeTab === "qualifying", "bg-[#00CED1] text-[#10141D]")}">
                    ✓ At Threshold (${qualCount})
                </button>
                <button type="button" onclick="setLotSellerViewTab('${sellerRef}', 'above', false)"
                    class="${tabCls(activeTab === "above", "bg-[#F59E0B] text-[#10141D]")}">
                    ⚠ Over Threshold (${aboveCount})
                </button>
                <button type="button" onclick="setLotSellerViewTab('${sellerRef}', 'all', false)"
                    class="${tabCls(activeTab === "all", "bg-[#222B3D] text-white border border-[#3D4F6B]")}">
                    📦 All Watchlist (${totalMatched})
                </button>
                ${sortControl}
            </div>
        `;
    }

    // Selected above-threshold cards action bar
    let selectedAboveBar = "";
    if (selectedAbove.length > 0) {
        const combinedCount = qualCount + selectedAbove.length;
        const combinedSub = Number(seller.subtotal || 0) + selectedAboveSum;
        selectedAboveBar = `
            <div class="p-2.5 bg-[#F59E0B]/15 border border-[#F59E0B]/60 font-mono text-xs flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                <div class="text-[#FCD34D]">
                    <strong>+${selectedAbove.length} over-threshold card${selectedAbove.length === 1 ? "" : "s"} selected</strong> (+$${selectedAboveSum.toFixed(2)}) &rarr; Combined: <strong class="text-white">${combinedCount} cards ($${combinedSub.toFixed(2)})</strong>
                </div>
                <div class="flex flex-wrap items-center gap-1.5">
                    <button type="button" onclick="openTcgMassEntry('${sellerRef}')" class="btn-bridge px-2.5 py-1 text-[11px] bg-[#10B981] text-[#10141D] font-bold uppercase">
                        🛒 Mass Entry (${combinedCount})
                    </button>
                    <button type="button" onclick="copySellerLotList('${sellerRef}')" class="btn-bridge px-2.5 py-1 text-[11px] text-white uppercase">
                        📋 Copy (${combinedCount})
                    </button>
                    <button type="button" onclick="clearLotAboveCardSelection('${sellerRef}')" class="btn-bridge px-2 py-1 text-[11px] text-[#94A3B8] hover:text-white uppercase">
                        Clear
                    </button>
                </div>
            </div>
        `;
    }

    // Prominent preview callout beneath table when viewing only "qualifying" and store has above-threshold matches
    let aboveCalloutHtml = "";
    if (aboveCount > 0 && activeTab === "qualifying") {
        const previewPills = aboveCards.slice(0, 4).map((c) => {
            const cTitle = (c.isSpecificVersion && c.productName) ? c.productName : c.name;
            const gapStr = (c.overThresholdAmt !== null && c.overThresholdAmt !== undefined)
                ? `+$${Number(c.overThresholdAmt).toFixed(2)}`
                : (c.deltaPct !== null && c.deltaPct !== undefined ? _formatSignedPct(c.deltaPct) : `$${Number(c.price).toFixed(2)}`);
            return `<span class="inline-flex items-center gap-1 px-2 py-0.5 bg-[#10141D] border border-[#F59E0B]/40 text-[11px] text-[#F1F5F9]"><span class="truncate max-w-[160px]">${escapeHtml(cTitle)}</span><span class="text-[#F59E0B] font-bold">${escapeHtml(gapStr)}</span></span>`;
        }).join("");
        const moreLabel = aboveCount > 4 ? `<span class="text-[10px] text-[#94A3B8]">+${aboveCount - 4} more</span>` : "";
        aboveCalloutHtml = `
            <div class="p-3 bg-[#F59E0B]/10 border border-[#F59E0B]/45 font-mono space-y-2">
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                    <div class="text-xs text-[#FCD34D]">
                        <strong class="text-[#F59E0B] uppercase">⚠ ${aboveCount} More Watchlist Card${aboveCount === 1 ? "" : "s"} In Stock Above Threshold</strong>
                        <span class="text-[#94A3B8] ml-1">(closest to limit first)</span>
                    </div>
                    <div class="flex items-center gap-1.5 flex-shrink-0">
                        <button type="button" onclick="setLotSellerViewTab('${sellerRef}', 'above', true)"
                            class="btn-bridge px-2.5 py-1 text-[11px] bg-[#F59E0B] text-[#10141D] font-bold uppercase hover:bg-[#F59E0B]/90">
                            View ${aboveCount} Over-Threshold &rarr;
                        </button>
                        <button type="button" onclick="setLotSellerViewTab('${sellerRef}', 'all', true)"
                            class="btn-bridge px-2.5 py-1 text-[11px] text-white uppercase">
                            Show All ${totalMatched}
                        </button>
                    </div>
                </div>
                <div class="flex flex-wrap items-center gap-1.5">
                    ${previewPills}
                    ${moreLabel}
                </div>
            </div>
        `;
    }

    let otherInStockHtml = "";
    if (seller.otherInStockCount > 0) {
        otherInStockHtml = `
            <div class="mt-3 pt-3 border-t border-[#263245]/60 text-xs font-mono">
                <details class="cursor-pointer group">
                    <summary class="text-[#00CED1] hover:text-white flex items-center justify-between text-[11px] font-bold uppercase">
                        <span>+ ${seller.otherInStockCount} More In-Stock Watchlist Cards from this Store (Total Stocked: ${seller.allStockedCount} cards, $${seller.allStockedSubtotal ? seller.allStockedSubtotal.toFixed(2) : '--'})</span>
                        <span class="text-[#64748B] text-[10px] group-open:rotate-180 transition-transform">&darr;</span>
                    </summary>
                    <div class="mt-2 space-y-1.5 pl-2 border-l border-[#00CED1]/40">
                        ${(seller.otherInStockCards || []).map(c => {
                            const cTitle = (c.isSpecificVersion && c.productName) ? c.productName : c.name;
                            const cPrintTag = c.isSpecificVersion && c.setCode
                                ? ` [${escapeHtml(c.setCode)}${c.collectorNumber ? ` #${escapeHtml(c.collectorNumber)}` : ""}]`
                                : "";
                            return `
                            <div class="flex items-center justify-between text-[11px] text-[#94A3B8]">
                                <span class="truncate">${escapeHtml(cTitle)}${cPrintTag} (${escapeHtml(c.condition)}, ${escapeHtml(c.printing)})</span>
                                <div class="flex items-center space-x-2 whitespace-nowrap">
                                    <span class="text-white font-bold">$${Number(c.price).toFixed(2)}</span>
                                    <span class="text-[#64748B] text-[10px]">(Base Mkt: $${c.baseMarketPrice ? Number(c.baseMarketPrice).toFixed(2) : '--'})</span>
                                    <a href="${c.storeSearchUrl || c.tcgplayerUrl}" target="_blank" rel="noopener" class="text-[#00CED1] hover:underline text-[10px]">[In Store]</a>
                                    <a href="${c.tcgplayerUrl}" target="_blank" rel="noopener" class="text-[#FF3358] hover:underline text-[10px]">[Buy]</a>
                                </div>
                            </div>
                            `;
                        }).join("")}
                        ${seller.allCardsSearchUrl ? `
                            <div class="pt-2">
                                <a href="${seller.allCardsSearchUrl}" target="_blank" rel="noopener" class="text-xs text-[#00CED1] hover:underline font-bold">
                                    🔍 Search All ${seller.allStockedCount} In-Stock Cards in ${escapeHtml(seller.sellerName)}'s Store &rarr;
                                </a>
                            </div>
                        ` : ""}
                    </div>
                </details>
            </div>
        `;
    }

    const borderCls = isNearMiss
        ? "border-2 border-[#F59E0B]/50 hover:border-[#F59E0B]"
        : "border-2 border-[#263245] hover:border-[#00CED1]";
    const rankLabel = isNearMiss
        ? `<span class="text-xs font-mono font-bold text-[#F59E0B] uppercase tracking-wider">NEAR-MISS #${idx + 1}</span>`
        : `<span class="text-xs font-mono font-bold text-[#00CED1] uppercase tracking-wider">#${idx + 1} TCGPLAYER STORE</span>`;

    const massEntryCount = qualCount + selectedAbove.length;

    return `
        <div class="bg-[#1B2230] ${borderCls} transition p-4 sm:p-5 font-mono space-y-3.5" id="seller-lot-${sellerRef}">
            <!-- Seller Card Header -->
            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-[#263245] pb-3">
                <div>
                    <div class="flex flex-wrap items-center gap-2">
                        ${rankLabel}
                        ${nearMissTag}
                        ${directBadge}
                        ${goldBadge}
                        ${anchorHeaderBadge}
                    </div>
                    <div class="flex flex-wrap items-center gap-2 mt-0.5">
                        <h4 class="text-base sm:text-lg font-heading font-black text-white uppercase tracking-wider">
                            ${escapeHtml(seller.sellerName)}
                        </h4>
                        ${typeof renderTcgSellerKeyBadge === "function" ? renderTcgSellerKeyBadge(seller.sellerKey, seller.sellerName) : ""}
                    </div>
                    <div class="text-xs text-[#94A3B8] mt-0.5 flex flex-wrap items-center gap-2">
                        <span>★ ${seller.sellerRating}% Rating</span>
                        <span>&bull;</span>
                        <span>${seller.sellerSales} Sales</span>
                        <span>&bull;</span>
                        <a href="${seller.storeUrl}" target="_blank" rel="noopener" class="text-[#00CED1] hover:underline flex items-center space-x-1 font-bold">
                            <span>🏪 Open Storefront &rarr;</span>
                        </a>
                    </div>
                </div>

                <div class="flex flex-wrap items-center gap-1.5 sm:justify-end">
                    ${countBadge}
                    ${aboveHeaderPill}
                    <button type="button" onclick="scoutSellerFromLotFinder('${sellerRef}')"
                        class="btn-bridge text-xs px-2.5 py-1.5 bg-[#10B981]/20 text-[#10B981] hover:bg-[#10B981] hover:text-[#10141D] border border-[#10B981]/50 flex items-center space-x-1 font-bold uppercase tracking-wider transition"
                        title="Run Seller Scout on ${escapeHtml(seller.sellerName)} without copying the URL">
                        <span>🎯 Scout Store</span>
                    </button>
                    <button onclick="openTcgMassEntry('${sellerRef}')" class="btn-bridge text-xs px-3 py-1.5 bg-[#10B981]/20 text-[#10B981] hover:bg-[#10B981] hover:text-[#10141D] flex items-center space-x-1.5 font-bold uppercase tracking-wider transition border border-[#10B981]/40"
                        title="Copy ${massEntryCount} card(s) to clipboard and open TCGplayer Mass Entry tool to cart them together">
                        <span>🛒 Cart Lot (${massEntryCount})</span>
                    </button>
                    <a href="${seller.storeUrl}" target="_blank" rel="noopener"
                        class="btn-bridge text-xs px-2.5 py-1.5 text-[#00CED1] hover:text-white flex items-center space-x-1 font-bold"
                        title="Browse ${escapeHtml(seller.sellerName)}'s live catalog on TCGplayer">
                        <span>🏪 Storefront</span>
                    </a>
                    <button onclick="copySellerLotList('${sellerRef}')" class="btn-bridge text-xs px-2.5 py-1.5 text-[#94A3B8] hover:text-white" title="Copy Card List to Clipboard">
                        📋 Copy List
                    </button>
                </div>
            </div>

            ${nearMissReasonBanner}

            <!-- Financial Telemetry Breakdown -->
            <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 bg-[#10141D] p-3 border border-[#263245] text-xs">
                <div>
                    <div class="text-[#94A3B8] text-[10px] uppercase">${seller.bundleInfo ? 'Bundle Subtotal' : 'At-Threshold Subtotal'}</div>
                    <div class="text-sm sm:text-base font-bold text-white mt-0.5">$${Number(seller.subtotal || 0).toFixed(2)}</div>
                </div>
                <div>
                    <div class="text-[#94A3B8] text-[10px] uppercase">Est. Shipping</div>
                    <div class="text-sm sm:text-base font-bold ${seller.estShipping === 0 ? 'text-[#10B981]' : 'text-white'} mt-0.5">
                        ${seller.estShipping === 0 ? 'FREE / DIRECT' : '$' + Number(seller.estShipping || 0).toFixed(2)}
                    </div>
                </div>
                <div>
                    <div class="text-[#94A3B8] text-[10px] uppercase">${seller.bundleInfo ? 'Bundle Landed Total' : 'Landed Total'}</div>
                    <div class="text-sm sm:text-base font-bold text-[#00CED1] mt-0.5">$${Number(seller.landedTotal || 0).toFixed(2)}</div>
                </div>
                <div>
                    <div class="text-[#94A3B8] text-[10px] uppercase" title="Savings compared to cheapest baseline regular version market price">Net Savings vs Base</div>
                    <div class="text-sm sm:text-base font-bold ${seller.netSavings > 0 ? 'text-[#10B981]' : 'text-[#94A3B8]'} mt-0.5">
                        ${seller.netSavings > 0 ? '+$' + Number(seller.netSavings).toFixed(2) + ' (' + seller.savingsPct + '%)' : '$0.00'}
                    </div>
                </div>
            </div>

            ${bundleSection}
            ${tabsBarHtml}
            ${selectedAboveBar}

            <!-- Cards Table -->
            <div class="border border-[#263245] bg-[#10141D] overflow-x-auto">
                <table class="w-full text-left border-collapse">
                    <thead>
                        <tr class="border-b border-[#263245] bg-[#161C28] text-[10px] text-[#94A3B8] uppercase font-bold tracking-wider">
                            <th class="p-2 w-10">Art</th>
                            <th class="p-2">Card &amp; Printing</th>
                            <th class="p-2 text-right">Price &amp; Threshold</th>
                            <th class="p-2 text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${cardsTableRows}
                    </tbody>
                </table>
            </div>

            ${aboveCalloutHtml}
            ${otherInStockHtml}
        </div>
    `;
}

function renderSellerLotResults(data) {
    const kpiRow = document.getElementById("lot-telemetry-kpis");
    const toolbar = document.getElementById("lot-results-toolbar");
    const container = document.getElementById("lot-results-container");
    if (!container) return;

    const sellers = data.sellers || [];
    const nearMissSellers = data.near_miss_sellers || [];
    const minCards = data.min_cards || 5;
    const totalAboveOnQualifying = sellers.reduce((acc, s) => acc + Number(s.aboveToleranceCount || 0), 0);
    const totalAboveOnNearMiss = nearMissSellers.reduce((acc, s) => acc + Number(s.aboveToleranceCount || 0), 0);
    const totalAboveAll = totalAboveOnQualifying + totalAboveOnNearMiss;

    // Update KPI summary cards
    if (kpiRow) {
        kpiRow.classList.remove("hidden");
        const countEl = document.getElementById("kpi-lot-sellers-count");
        const minLabel = document.getElementById("kpi-lot-min-label");
        const maxCardsEl = document.getElementById("kpi-lot-max-cards");
        const aboveCountEl = document.getElementById("kpi-lot-above-count");
        const aboveSubEl = document.getElementById("kpi-lot-above-sub");
        const maxSavingsEl = document.getElementById("kpi-lot-max-savings");
        const durationEl = document.getElementById("kpi-lot-duration");
        const scannedCardsEl = document.getElementById("kpi-lot-scanned-cards");

        if (countEl) countEl.textContent = data.total_sellers_found || 0;
        if (minLabel) minLabel.textContent = minCards;
        if (maxCardsEl) {
            const maxCards = sellers.length > 0 ? Math.max(...sellers.map(s => s.qualifyingCount)) : 0;
            maxCardsEl.textContent = maxCards;
        }
        if (aboveCountEl) aboveCountEl.textContent = totalAboveAll;
        if (aboveSubEl) {
            if (nearMissSellers.length > 0 && sellers.length > 0) {
                aboveSubEl.textContent = `${totalAboveOnQualifying} in lots · ${nearMissSellers.length} near-miss`;
            } else if (nearMissSellers.length > 0) {
                aboveSubEl.textContent = `across ${nearMissSellers.length} near-miss store(s)`;
            } else {
                aboveSubEl.textContent = "extra watchlist items in stock";
            }
        }
        if (maxSavingsEl) {
            const maxSav = sellers.length > 0 ? Math.max(...sellers.map(s => s.netSavings)) : 0;
            maxSavingsEl.textContent = `$${maxSav.toFixed(2)}`;
        }
        if (durationEl) durationEl.textContent = `${data.duration_seconds || 0}s`;
        if (scannedCardsEl) scannedCardsEl.textContent = data.scanned_cards_count || 0;
    }

    // Update global toolbar for switching all stores' above-threshold visibility in 1 click
    if (toolbar) {
        if (sellers.length > 0 && totalAboveOnQualifying > 0) {
            const btnCls = (active, activeColor) => active
                ? `px-2.5 py-1 text-[11px] font-bold uppercase transition ${activeColor}`
                : `px-2.5 py-1 text-[11px] font-bold uppercase transition text-[#94A3B8] hover:text-white`;
            toolbar.classList.remove("hidden");
            toolbar.innerHTML = `
                <div class="flex flex-wrap items-center gap-2">
                    <span class="text-[10px] uppercase font-bold text-[#94A3B8]">Store Cards View:</span>
                    <div class="inline-flex border border-[#263245] bg-[#10141D] p-0.5">
                        <button type="button" onclick="setLotGlobalViewMode('qualifying')" class="${btnCls(lotGlobalViewMode === "qualifying", "bg-[#00CED1] text-[#10141D]")}">
                            ✓ At Threshold
                        </button>
                        <button type="button" onclick="setLotGlobalViewMode('above')" class="${btnCls(lotGlobalViewMode === "above", "bg-[#F59E0B] text-[#10141D]")}">
                            ⚠ Over Threshold (${totalAboveOnQualifying})
                        </button>
                        <button type="button" onclick="setLotGlobalViewMode('all')" class="${btnCls(lotGlobalViewMode === "all", "bg-[#222B3D] text-white")}">
                            📦 All Matched
                        </button>
                    </div>
                </div>
                <div class="flex flex-wrap items-center gap-2 text-[11px]">
                    <span class="text-[10px] uppercase font-bold text-[#94A3B8]">Over-Limit Sort:</span>
                    <button type="button" onclick="setLotAboveSortMode('closest')" class="px-2 py-1 border ${lotAboveSortMode === "closest" ? "border-[#F59E0B] bg-[#F59E0B]/20 text-[#F59E0B] font-bold" : "border-[#263245] text-[#94A3B8] hover:text-white"}">
                        Closest to Limit
                    </button>
                    <button type="button" onclick="setLotAboveSortMode('price')" class="px-2 py-1 border ${lotAboveSortMode === "price" ? "border-[#F59E0B] bg-[#F59E0B]/20 text-[#F59E0B] font-bold" : "border-[#263245] text-[#94A3B8] hover:text-white"}">
                        Lowest Price
                    </button>
                </div>
            `;
        } else {
            toolbar.classList.add("hidden");
            toolbar.innerHTML = "";
        }
    }

    if (sellers.length === 0) {
        let emptyHtml = `
            <div class="bg-[#1B2230] border border-[#263245] p-6 sm:p-8 text-center font-mono">
                <div class="text-xs text-[#F59E0B] uppercase font-bold tracking-widest">// NO SELLERS REACHED THRESHOLD</div>
                <h4 class="text-base font-heading font-black text-white uppercase tracking-wider mt-1">
                    0 Sellers Matched ${minCards}+ Cards at Selected Tolerance
                </h4>
                <p class="text-xs text-[#94A3B8] max-w-lg mx-auto font-sans mt-2 leading-relaxed">
                    No single TCGplayer store held ${minCards} or more cards at or below your chosen price tolerance.
                    Try lowering <strong>Min Cards at Seller</strong> or relaxing <strong>Decent Price Rule</strong>${nearMissSellers.length > 0 ? ", or inspect the near-miss stores below that stocked your watchlist cards above threshold." : "."}
                </p>
            </div>
        `;
        if (nearMissSellers.length > 0) {
            emptyHtml += `
                <div class="space-y-4 mt-4">
                    <div class="bg-[#F59E0B]/10 border border-[#F59E0B]/50 px-4 py-2.5 font-mono flex flex-wrap items-center justify-between gap-2">
                        <span class="text-xs font-bold text-[#F59E0B] uppercase">⚡ Near-Miss Stores (${nearMissSellers.length}) — Matched ${minCards}+ Watchlist Cards Including Over-Threshold Items</span>
                        <span class="text-[11px] text-[#94A3B8]">Sorted by closest to threshold</span>
                    </div>
                    ${nearMissSellers.map((s, idx) => _renderSingleLotSellerCard(s, idx, true)).join("")}
                </div>
            `;
        }
        container.innerHTML = emptyHtml;
        return;
    }

    let html = `<div class="space-y-4">`;
    sellers.forEach((seller, idx) => {
        html += _renderSingleLotSellerCard(seller, idx, false);
    });
    html += `</div>`;

    if (nearMissSellers.length > 0) {
        html += `
            <div class="mt-5 border border-[#F59E0B]/40 bg-[#1B2230] p-3 sm:p-4 font-mono">
                <details class="group">
                    <summary class="cursor-pointer flex flex-wrap items-center justify-between gap-2 text-xs font-bold text-[#F59E0B] uppercase">
                        <span>⚡ ${nearMissSellers.length} Additional Near-Miss Store${nearMissSellers.length === 1 ? "" : "s"} Matched ${minCards}+ Watchlist Cards (Some Above Price Threshold)</span>
                        <span class="text-[11px] text-[#94A3B8] group-open:hidden">▼ Expand Near-Miss Stores</span>
                        <span class="text-[11px] text-[#94A3B8] hidden group-open:inline">▲ Hide Near-Miss Stores</span>
                    </summary>
                    <div class="mt-3 space-y-4">
                        ${nearMissSellers.map((s, idx) => _renderSingleLotSellerCard(s, idx, true)).join("")}
                    </div>
                </details>
            </div>
        `;
    }

    container.innerHTML = html;
}

function scoutSellerFromLotFinder(sellerRef) {
    const seller = _getLotSellerByRef(sellerRef);
    if (!seller || !seller.sellerKey) {
        showToast("Seller key unavailable for this lot.", "warning");
        return;
    }
    if (typeof openSellerInScout === "function") {
        openSellerInScout(seller.sellerKey, seller.sellerName, "Lot Finder", true);
    } else {
        switchDealsSection("scout");
        const inp = document.getElementById("scout-seller-input");
        if (inp) inp.value = seller.sellerKey;
        if (typeof runSellerValueScan === "function") {
            runSellerValueScan(false);
        }
    }
}

function copySellerLotList(sellerRef) {
    const seller = _getLotSellerByRef(sellerRef);
    if (!seller) return;

    const refStr = typeof sellerRef === "number" ? `qual-${sellerRef}` : String(sellerRef);
    const extraAbove = _getSelectedAboveCardsForSeller(refStr, seller);
    const allCards = [...(seller.cards || []), ...extraAbove];
    const sub = allCards.reduce((acc, c) => acc + Number(c.price || 0), 0);

    const keyTag = seller.sellerKey ? ` [${seller.sellerKey}]` : "";
    let text = `TCGplayer Seller Lot: ${seller.sellerName}${keyTag}\n`;
    text += `Cards In Stock: ${allCards.length} | Subtotal: $${sub.toFixed(2)} | Est. Shipping: $${Number(seller.estShipping || 0).toFixed(2)}\n`;
    text += `--------------------------------------------------\n`;

    allCards.forEach(c => {
        text += `1x ${c.name} (${c.condition}, ${c.printing}) - $${Number(c.price).toFixed(2)}\n`;
    });

    navigator.clipboard.writeText(text).then(() => {
        showToast(`Copied ${allCards.length} cards from ${seller.sellerName} to clipboard!`, "success");
    }).catch(err => {
        console.error("Clipboard copy error:", err);
        showToast("Failed to copy card list.", "error");
    });
}

function openTcgMassEntry(sellerRef) {
    const seller = _getLotSellerByRef(sellerRef);
    if (!seller) return;

    const refStr = typeof sellerRef === "number" ? `qual-${sellerRef}` : String(sellerRef);
    const extraAbove = _getSelectedAboveCardsForSeller(refStr, seller);
    const allCards = [...(seller.cards || []), ...extraAbove];
    if (!allCards.length) {
        showToast("Select at least one card to send to Mass Entry.", "warning");
        return;
    }

    let lines = [];
    const seen = new Set();
    allCards.forEach(c => {
        const cname = c.cleanName || c.name.split(" // ")[0].trim();
        const low = cname.toLowerCase();
        if (seen.has(low)) return;
        seen.add(low);
        lines.push(`1 ${cname}`);
    });
    const text = lines.join("\n");

    navigator.clipboard.writeText(text).then(() => {
        showToast(`Copied ${lines.length} cards in Mass Entry format! Opening TCGplayer Mass Entry...`, "success");
        window.open("https://www.tcgplayer.com/massentry", "_blank", "noopener,noreferrer");
    }).catch(err => {
        console.error("Clipboard error:", err);
        window.open("https://www.tcgplayer.com/massentry", "_blank", "noopener,noreferrer");
    });
}

// =========================================================================
// TCGplayer Sealed Product Deal Finder & Watchlist Integration
// =========================================================================
let sealedSetsLoaded = false;
let allSealedSets = [];
let currentSealedSetProducts = [];
let selectedSealedProductIds = new Set();
let sealedCustomTargets = {}; // productId -> float
let activeSealedSubtype = "all";

function initSealedProductFinder() {
    if (!sealedSetsLoaded) {
        loadSealedSets();
    }
}

async function loadSealedSets() {
    const badge = document.getElementById("sealed-sets-count-badge");
    const select = document.getElementById("sealed-set-select");
    const recentBar = document.getElementById("sealed-recent-sets-bar");
    if (badge) badge.textContent = "Loading sets...";

    try {
        const resp = await fetch("/api/sealed/sets");
        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to load TCGplayer sealed sets.");
        }

        allSealedSets = data.sets || [];
        sealedSetsLoaded = true;

        if (badge) {
            badge.innerHTML = `TCGplayer Scope: <strong class="text-white">${allSealedSets.length} Sets</strong>`;
        }

        populateSealedSetDropdown(allSealedSets);

        if (recentBar) {
            const topRecent = allSealedSets.slice(0, 8);
            let pillsHtml = `<span class="text-[10px] text-[#64748B] uppercase font-bold flex-shrink-0">RECENT SETS:</span>`;
            topRecent.forEach(s => {
                const codeTag = s.setCode ? `[${s.setCode}] ` : "";
                const safeSlug = (s.setUrlName || "").replace(/'/g, "\\'");
                pillsHtml += `
                    <button type="button" onclick="selectSealedSetQuick('${safeSlug}')"
                        class="tag-pill flex-shrink-0 hover:border-[#F59E0B] hover:text-[#F59E0B]"
                        title="${s.setName} (${s.productCount} sealed items)">
                        ${codeTag}${s.setName}
                    </button>
                `;
            });
            recentBar.innerHTML = pillsHtml;
        }
    } catch (err) {
        console.error("Failed loading sealed sets:", err);
        if (badge) badge.textContent = "Failed to load sets";
        if (select) select.innerHTML = `<option value="">-- ERROR LOADING SETS --</option>`;
        showToast(err.message || "Could not load MTG sets from TCGplayer.", "error");
    }
}

function populateSealedSetDropdown(sets) {
    const select = document.getElementById("sealed-set-select");
    if (!select) return;
    const prevVal = select.value;

    let html = `<option value="">-- SELECT AN MTG SET (${sets.length} AVAILABLE) --</option>`;
    sets.forEach(s => {
        const codePart = s.setCode ? `[${s.setCode}] ` : "";
        const yearPart = s.releasedAt ? ` (${s.releasedAt.slice(0, 4)})` : "";
        html += `<option value="${s.setUrlName}">${codePart}${s.setName}${yearPart} — ${s.productCount} items</option>`;
    });
    select.innerHTML = html;

    if (prevVal && sets.some(s => s.setUrlName === prevVal)) {
        select.value = prevVal;
    }
}

function filterSealedSetDropdown(query) {
    const q = (query || "").trim().toLowerCase();
    if (!q) {
        populateSealedSetDropdown(allSealedSets);
        return;
    }
    const filtered = allSealedSets.filter(s =>
        (s.setName || "").toLowerCase().includes(q) ||
        (s.setUrlName || "").toLowerCase().includes(q) ||
        (s.setCode || "").toLowerCase().includes(q)
    );
    populateSealedSetDropdown(filtered);
    // If exact or single match, auto-select in dropdown
    const select = document.getElementById("sealed-set-select");
    if (select && filtered.length === 1) {
        select.value = filtered[0].setUrlName;
    }
}

function selectSealedSetQuick(setUrlName) {
    const select = document.getElementById("sealed-set-select");
    const search = document.getElementById("sealed-set-search");
    if (search) search.value = "";
    populateSealedSetDropdown(allSealedSets);
    if (select) {
        select.value = setUrlName;
    }
    loadSealedProductsForSelectedSet();
}

function getCheckedSealedCategories() {
    const checked = [];
    document.querySelectorAll(".sealed-cat-checkbox").forEach(cb => {
        if (cb.checked) checked.push(cb.value);
    });
    return checked;
}

function setSealedBoosterSubtype(subtype) {
    activeSealedSubtype = subtype || "all";
    document.querySelectorAll(".sealed-subtype-pill").forEach(btn => {
        if ((btn.dataset.subtype || "all") === activeSealedSubtype) {
            btn.classList.add("active");
        } else {
            btn.classList.remove("active");
        }
    });
    renderSealedSetProducts();
}

async function loadSealedProductsForSelectedSet() {
    const select = document.getElementById("sealed-set-select");
    const setSlug = select?.value || "";
    const grid = document.getElementById("sealed-products-grid");
    const heading = document.getElementById("sealed-selected-set-heading");
    const countPill = document.getElementById("sealed-product-count-pill");
    const includeCases = document.getElementById("sealed-include-cases")?.checked || false;

    if (!setSlug) return;

    const setObj = allSealedSets.find(s => s.setUrlName === setSlug);
    const setLabel = setObj ? setObj.setName : setSlug;
    if (heading) heading.textContent = `Loading sealed products for ${setLabel}...`;
    if (grid) {
        grid.innerHTML = `<div class="col-span-full py-8 text-center text-xs text-[#00CED1]">Querying TCGplayer catalog for <strong>${setLabel}</strong>...</div>`;
    }

    try {
        const params = new URLSearchParams({
            set: setSlug,
            include_cases: includeCases ? "true" : "false",
        });
        const resp = await fetch(`/api/sealed/products?${params.toString()}`);
        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to load sealed products for set.");
        }

        currentSealedSetProducts = data.products || [];
        selectedSealedProductIds = new Set();
        sealedCustomTargets = {};

        // Pre-populate any existing watchlist target prices
        currentSealedSetProducts.forEach(p => {
            if (p.watchlistTargetPrice) {
                sealedCustomTargets[p.productId] = p.watchlistTargetPrice;
            }
        });

        if (heading) heading.textContent = `${setLabel} — Sealed Catalog`;
        if (countPill) {
            countPill.textContent = `${currentSealedSetProducts.length} products`;
            countPill.classList.remove("hidden");
        }

        renderSealedSetProducts();
    } catch (err) {
        console.error("Error loading set sealed products:", err);
        if (grid) {
            grid.innerHTML = `<div class="col-span-full py-6 text-center text-xs text-[#FF3358]">${err.message || "Error loading sealed products."}</div>`;
        }
        showToast(err.message || "Failed to load sealed products.", "error");
    }
}

function getFilteredSealedProducts() {
    const allowedCats = new Set(getCheckedSealedCategories());
    return currentSealedSetProducts.filter(p => {
        if (allowedCats.size > 0 && !allowedCats.has(p.category)) {
            return false;
        }
        if (activeSealedSubtype && activeSealedSubtype !== "all") {
            if ((p.boosterSubtype || "").toLowerCase() !== activeSealedSubtype.toLowerCase()) {
                return false;
            }
        }
        return true;
    });
}

function renderSealedSetProducts() {
    const grid = document.getElementById("sealed-products-grid");
    const countPill = document.getElementById("sealed-product-count-pill");
    if (!grid) return;

    const products = getFilteredSealedProducts();
    if (countPill && currentSealedSetProducts.length > 0) {
        countPill.textContent = `${products.length} of ${currentSealedSetProducts.length} shown`;
        countPill.classList.remove("hidden");
    }

    if (products.length === 0) {
        grid.innerHTML = `
            <div class="col-span-full py-8 text-center text-xs text-[#94A3B8]">
                No sealed products match the current category / booster type filters for this set. Try checking more categories above.
            </div>
        `;
        updateSealedSelectionUI();
        return;
    }

    let html = "";
    products.forEach(p => {
        const isChecked = selectedSealedProductIds.has(p.productId);
        const mktStr = p.marketPrice ? `$${p.marketPrice.toFixed(2)}` : "N/A";
        const lowStr = p.lowestLandedPrice ? `$${p.lowestLandedPrice.toFixed(2)}` : "Out of Stock";
        const customTarget = sealedCustomTargets[p.productId] !== undefined ? sealedCustomTargets[p.productId] : "";

        let deltaBadge = "";
        if (p.deltaVsMarketPct !== null && p.deltaVsMarketPct !== undefined) {
            if (p.deltaVsMarketPct <= -5) {
                deltaBadge = `<span class="bg-[#10B981]/20 text-[#10B981] border border-[#10B981]/40 text-[10px] px-1.5 py-0.5 font-bold">${p.deltaVsMarketPct}% vs Mkt</span>`;
            } else if (p.deltaVsMarketPct <= 0) {
                deltaBadge = `<span class="bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/40 text-[10px] px-1.5 py-0.5 font-bold">${p.deltaVsMarketPct}% vs Mkt</span>`;
            } else {
                deltaBadge = `<span class="bg-[#10141D] text-[#94A3B8] border border-[#263245] text-[10px] px-1.5 py-0.5">+${p.deltaVsMarketPct}%</span>`;
            }
        }

        const perPackBadge = p.pricePerPack
            ? `<span class="text-[10px] text-[#2DD4BF] bg-[#2DD4BF]/10 border border-[#2DD4BF]/30 px-1.5 py-0.5" title="${p.packCount} packs">$${p.pricePerPack.toFixed(2)}/pk</span>`
            : "";

        const watchedBadge = p.inWatchlist
            ? `<span class="bg-[#9333EA]/20 text-[#C084FC] border border-[#9333EA]/50 text-[9px] px-1.5 py-0.5 font-bold uppercase">★ Watching</span>`
            : "";

        const subtypeBadge = p.boosterSubtype && p.boosterSubtype !== "Standard"
            ? `<span class="bg-[#F59E0B]/15 text-[#F59E0B] border border-[#F59E0B]/40 text-[9px] px-1.5 py-0.5 uppercase font-bold">${p.boosterSubtype}</span>`
            : "";

        html += `
            <div class="bg-[#10141D] border ${isChecked ? 'border-[#F59E0B] bg-[#F59E0B]/5' : 'border-[#263245] hover:border-[#3D4F6B]'} p-3 flex flex-col justify-between gap-2.5 transition" id="sealed-prod-card-${p.productId}">
                <div class="flex items-start gap-2.5">
                    <div class="pt-0.5 flex-shrink-0">
                        <input type="checkbox" class="sealed-prod-checkbox w-4 h-4 text-[#F59E0B] rounded-none bg-[#161C28] border-[#263245] cursor-pointer"
                            data-pid="${p.productId}" ${isChecked ? "checked" : ""}
                            onchange="toggleSealedProductSelection(${p.productId}, this.checked)">
                    </div>
                    <img src="${p.imageUrl}" alt="${p.productName}" loading="lazy" decoding="async"
                        class="w-14 h-14 object-contain border border-[#263245] bg-[#161C28] flex-shrink-0 cursor-pointer"
                        onclick="toggleSealedProductSelection(${p.productId}, !selectedSealedProductIds.has(${p.productId}))">
                    <div class="min-w-0 flex-1">
                        <div class="text-xs font-bold text-white leading-snug cursor-pointer" title="${p.productName}"
                            onclick="toggleSealedProductSelection(${p.productId}, !selectedSealedProductIds.has(${p.productId}))">
                            ${p.productName}
                        </div>
                        <div class="flex flex-wrap items-center gap-1 mt-1">
                            <span class="bg-[#1B2230] text-[#94A3B8] border border-[#263245] text-[9px] px-1.5 py-0.5 uppercase">${p.categoryLabel}</span>
                            ${subtypeBadge}
                            ${watchedBadge}
                        </div>
                    </div>
                </div>

                <!-- Prices -->
                <div class="grid grid-cols-2 gap-2 bg-[#161C28] p-2 border border-[#263245] text-[11px]">
                    <div>
                        <div class="text-[9px] text-[#64748B] uppercase">TCG Market</div>
                        <div class="font-bold text-white">${mktStr}</div>
                    </div>
                    <div>
                        <div class="text-[9px] text-[#64748B] uppercase">Lowest Landed</div>
                        <div class="font-bold ${p.inStock ? 'text-[#00CED1]' : 'text-[#FF3358]'}">${lowStr}</div>
                    </div>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-1.5">
                    <div class="flex items-center gap-1 flex-wrap">
                        ${deltaBadge}
                        ${perPackBadge}
                        <span class="text-[10px] text-[#64748B]">${p.totalListings} listings</span>
                    </div>
                </div>

                <!-- Optional Target Price + Quick Watch -->
                <div class="flex items-center justify-between gap-2 pt-2 border-t border-[#263245]/60">
                    <div class="flex items-center space-x-1 flex-1 min-w-0">
                        <span class="text-[10px] text-[#64748B] uppercase flex-shrink-0">Target $:</span>
                        <input type="number" step="0.50" min="0" inputmode="decimal" value="${customTarget}" placeholder="Optional"
                            class="w-full max-w-[95px] bg-[#161C28] border border-[#263245] px-1.5 py-1 text-[11px] text-white font-mono focus:border-[#F59E0B]"
                            onchange="updateSealedProductTarget(${p.productId}, this.value)">
                    </div>
                    <div class="flex items-center gap-1.5 flex-shrink-0">
                        <button type="button" onclick="quickWatchSealedProduct(${p.productId})"
                            class="text-[10px] px-2 py-1 border border-[#10B981]/40 text-[#10B981] hover:bg-[#10B981] hover:text-[#10141D] font-bold uppercase transition"
                            title="Add this sealed product to your Watchlist">
                            ${p.inWatchlist ? "Update" : "+ Watch"}
                        </button>
                        <a href="${p.tcgplayerUrl}" target="_blank" rel="noopener"
                            class="text-[10px] px-2 py-1 border border-[#263245] text-[#94A3B8] hover:text-white hover:border-[#00CED1] uppercase font-bold">
                            TCG &rarr;
                        </a>
                    </div>
                </div>
            </div>
        `;
    });

    grid.innerHTML = html;
    updateSealedSelectionUI();
}

function toggleSealedProductSelection(productId, isSelected) {
    if (isSelected) {
        selectedSealedProductIds.add(productId);
    } else {
        selectedSealedProductIds.delete(productId);
    }
    const card = document.getElementById(`sealed-prod-card-${productId}`);
    const cb = card?.querySelector(".sealed-prod-checkbox");
    if (cb) cb.checked = isSelected;
    if (card) {
        if (isSelected) {
            card.classList.remove("border-[#263245]");
            card.classList.add("border-[#F59E0B]", "bg-[#F59E0B]/5");
        } else {
            card.classList.remove("border-[#F59E0B]", "bg-[#F59E0B]/5");
            card.classList.add("border-[#263245]");
        }
    }
    updateSealedSelectionUI();
}

function selectSealedProductsPreset(preset) {
    const visible = getFilteredSealedProducts();
    if (preset === "clear") {
        selectedSealedProductIds.clear();
    } else if (preset === "all") {
        visible.forEach(p => { if (p.inStock) selectedSealedProductIds.add(p.productId); });
    } else if (preset === "boxes") {
        selectedSealedProductIds.clear();
        visible.forEach(p => { if (p.category === "booster_box" && p.inStock) selectedSealedProductIds.add(p.productId); });
    } else if (preset === "packs") {
        selectedSealedProductIds.clear();
        visible.forEach(p => { if (p.category === "booster_pack" && p.inStock) selectedSealedProductIds.add(p.productId); });
    } else if (preset === "below_market") {
        selectedSealedProductIds.clear();
        visible.forEach(p => {
            if (p.inStock && p.deltaVsMarketPct !== null && p.deltaVsMarketPct <= 0) {
                selectedSealedProductIds.add(p.productId);
            }
        });
    }
    renderSealedSetProducts();
}

function updateSealedProductTarget(productId, val) {
    const num = parseFloat(val);
    if (!isNaN(num) && num > 0) {
        sealedCustomTargets[productId] = Math.round(num * 100) / 100;
    } else {
        delete sealedCustomTargets[productId];
    }
}

function applySealedTargetPreset(multiplier) {
    const visible = getFilteredSealedProducts();
    const targetList = selectedSealedProductIds.size > 0
        ? visible.filter(p => selectedSealedProductIds.has(p.productId))
        : visible;

    let updatedCount = 0;
    targetList.forEach(p => {
        if (p.marketPrice && p.marketPrice > 0) {
            sealedCustomTargets[p.productId] = Math.round(p.marketPrice * multiplier * 100) / 100;
            updatedCount += 1;
        }
    });
    renderSealedSetProducts();
    const pctLabel = multiplier === 1 ? "Market Price" : `${Math.round((1 - multiplier) * 100)}% below Market`;
    showToast(`Applied target price (${pctLabel}) to ${updatedCount} sealed product(s).`, "info");
}

function updateSealedSelectionUI() {
    const count = selectedSealedProductIds.size;
    const status = document.getElementById("sealed-selection-status");
    const scanBtn = document.getElementById("btn-scan-sealed-deals");
    const watchBtn = document.getElementById("btn-watch-sealed-selected");

    if (status) {
        status.textContent = count === 0
            ? "0 sealed products selected. Check products above to scan live seller listings or add to Watchlist."
            : `${count} sealed product${count === 1 ? "" : "s"} selected.`;
    }
    if (scanBtn) scanBtn.disabled = count === 0;
    if (watchBtn) watchBtn.disabled = count === 0;
}

function buildSelectedSealedPayload() {
    const byId = {};
    currentSealedSetProducts.forEach(p => { byId[p.productId] = p; });
    const list = [];
    selectedSealedProductIds.forEach(pid => {
        const p = byId[pid];
        if (!p) return;
        list.push({
            ...p,
            targetPrice: sealedCustomTargets[pid] || null,
        });
    });
    return list;
}

async function runSealedDealScan() {
    const selected = buildSelectedSealedPayload();
    if (selected.length === 0) {
        showToast("Please select at least one sealed product to scan.", "warning");
        return;
    }

    const btn = document.getElementById("btn-scan-sealed-deals");
    const spinner = document.getElementById("sealed-scan-spinner");
    const label = document.getElementById("sealed-scan-btn-label");
    const toleranceMode = document.getElementById("sealed-tolerance-mode")?.value || "market_0";
    const englishOnly = document.getElementById("sealed-english-only") ? document.getElementById("sealed-english-only").checked : true;

    if (btn) btn.disabled = true;
    if (spinner) spinner.classList.remove("hidden");
    if (label) label.textContent = `SCANNING ${selected.length} PRODUCT(S)...`;

    try {
        const resp = await fetch("/api/sealed/scan-deals", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                products: selected,
                tolerance_mode: toleranceMode,
                english_only: englishOnly,
                max_listings: 10,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to scan sealed product deals.");
        }

        renderSealedDealScanResults(data);
        const dealsFound = data.summary?.dealsFound || 0;
        showToast(`Sealed scan complete: ${dealsFound} active deal(s) across ${data.summary?.productsScanned || 0} product(s).`, dealsFound > 0 ? "success" : "info");
    } catch (err) {
        console.error("Sealed deal scan error:", err);
        showToast(err.message || "Error scanning TCGplayer sealed listings.", "error");
    } finally {
        if (btn) btn.disabled = selectedSealedProductIds.size === 0;
        if (spinner) spinner.classList.add("hidden");
        if (label) label.textContent = "🔍 Scan Live TCGplayer Deals";
    }
}

function renderSealedDealScanResults(data) {
    const kpis = document.getElementById("sealed-scan-kpis");
    const container = document.getElementById("sealed-results-container");
    if (!container) return;

    const summary = data.summary || {};
    if (kpis) {
        kpis.classList.remove("hidden");
        const setEl = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
        setEl("kpi-sealed-scanned", summary.productsScanned || 0);
        setEl("kpi-sealed-duration", `${data.durationSeconds || 0}s live scan`);
        setEl("kpi-sealed-deals", summary.dealsFound || 0);
        setEl("kpi-sealed-best-savings", `$${(summary.bestSavingsAmt || 0).toFixed(2)}`);
        setEl("kpi-sealed-best-pct", `${(summary.bestSavingsPct || 0).toFixed(1)}% off market`);
        setEl("kpi-sealed-multi-sellers", summary.multiSellerCount || 0);
    }

    let html = "";

    // Multi-Product Seller Consolidation Banner
    const multiSellers = data.multiProductSellers || [];
    if (multiSellers.length > 0) {
        html += `
            <div class="bg-[#1B2230] border-2 border-[#00CED1] p-4 font-mono space-y-3">
                <div class="flex items-center justify-between flex-wrap gap-2">
                    <div>
                        <span class="text-[10px] text-[#00CED1] uppercase font-bold tracking-wider">⚡ MULTI-ITEM SELLER OVERLAP</span>
                        <h4 class="text-sm sm:text-base font-heading font-black text-white uppercase">Sellers Carrying 2+ of Your Selected Sealed Products</h4>
                    </div>
                    <span class="text-[11px] text-[#94A3B8]">Combine items from one store to save on shipping</span>
                </div>
                <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
                    ${multiSellers.slice(0, 4).map(s => `
                        <div class="bg-[#10141D] border border-[#263245] p-3 space-y-2 text-xs">
                            <div class="flex items-center justify-between gap-2">
                                <div>
                                    <div class="font-bold text-white flex items-center gap-1.5 flex-wrap">
                                        <span>${escapeHtml(s.sellerName)}</span>
                                        ${typeof renderTcgSellerKeyBadge === "function" ? renderTcgSellerKeyBadge(s.sellerKey, s.sellerName, { compact: true }) : ""}
                                    </div>
                                    <div class="text-[10px] text-[#94A3B8]">★ ${s.sellerRating}% &bull; ${s.sellerSales} Sales &bull; ${s.productCount} Items</div>
                                </div>
                                <a href="${s.storeUrl}" target="_blank" rel="noopener" class="btn-bridge px-2.5 py-1 text-[10px] text-[#00CED1] hover:text-white uppercase font-bold">
                                    🏪 Store &rarr;
                                </a>
                            </div>
                            <div class="space-y-1 border-t border-[#263245]/60 pt-2">
                                ${(s.products || []).map(p => `
                                    <div class="flex items-center justify-between gap-2 text-[11px]">
                                        <span class="text-[#CBD5E1] truncate">${p.productName}</span>
                                        <div class="flex items-center gap-2 whitespace-nowrap">
                                            <span class="text-[#00CED1] font-bold">$${p.price.toFixed(2)}</span>
                                            <a href="${p.buyUrl}" target="_blank" rel="noopener" class="text-[#FF3358] hover:underline text-[10px]">Buy</a>
                                        </div>
                                    </div>
                                `).join("")}
                            </div>
                            <div class="flex items-center justify-between text-[11px] pt-1.5 border-t border-[#263245]/60">
                                <span class="text-[#94A3B8]">Est. Combined Total: <strong class="text-white">$${s.estCombinedTotal.toFixed(2)}</strong></span>
                                ${s.netSavingsVsMarket > 0 ? `<span class="text-[#10B981] font-bold">Save $${s.netSavingsVsMarket.toFixed(2)} vs Mkt</span>` : ""}
                            </div>
                        </div>
                    `).join("")}
                </div>
            </div>
        `;
    }

    // Per-Product Deal Cards
    const products = data.products || [];
    products.forEach(p => {
        const borderCls = p.isDeal ? "border-[#10B981]" : "border-[#263245]";
        const mktStr = p.marketPrice ? `$${p.marketPrice.toFixed(2)}` : "N/A";
        const bestStr = p.bestLandedPrice ? `$${p.bestLandedPrice.toFixed(2)}` : "Out of Stock";
        const targetStr = p.targetPrice ? `$${p.targetPrice.toFixed(2)}` : "None";

        const dealBadge = p.isDeal
            ? `<span class="bg-[#10B981] text-[#10141D] text-[10px] px-2 py-0.5 font-bold uppercase tracking-wider">✓ ${p.dealLabel || "DEAL"}</span>`
            : `<span class="bg-[#10141D] text-[#94A3B8] border border-[#263245] text-[10px] px-2 py-0.5 uppercase">${p.dealLabel || "Market"}</span>`;

        const savingsText = (p.savingsVsMarket !== null && p.savingsVsMarket !== undefined)
            ? (p.savingsVsMarket >= 0
                ? `<span class="text-[#10B981] font-bold">Save $${p.savingsVsMarket.toFixed(2)} (${p.savingsVsMarketPct}% off Market)</span>`
                : `<span class="text-[#F59E0B]">+$${Math.abs(p.savingsVsMarket).toFixed(2)} (+${Math.abs(p.savingsVsMarketPct)}% vs Market)</span>`)
            : `<span class="text-[#64748B]">No Market Baseline</span>`;

        const rowsHtml = (p.listings || []).map((l, idx) => {
            const shipStr = l.shippingPrice === 0 ? `<span class="text-[#10B981]">FREE</span>` : `+$${l.shippingPrice.toFixed(2)}`;
            const directTag = l.directSeller ? `<span class="bg-[#00CED1]/20 text-[#00CED1] text-[9px] px-1">Direct</span>` : "";
            const goldTag = l.goldSeller ? `<span class="bg-[#F59E0B]/20 text-[#F59E0B] text-[9px] px-1">★ Gold</span>` : "";
            const deltaCell = l.deltaVsMarketPct !== null && l.deltaVsMarketPct !== undefined
                ? `<span class="${l.deltaVsMarketPct <= 0 ? 'text-[#10B981]' : 'text-[#94A3B8]'} font-bold">${l.deltaVsMarketPct > 0 ? '+' : ''}${l.deltaVsMarketPct}%</span>`
                : "--";
            return `
                <tr class="border-b border-[#263245]/60 hover:bg-[#161C28] text-xs ${idx === 0 && l.isDeal ? 'bg-[#10B981]/5' : ''}">
                    <td class="p-2">
                        <div class="font-bold text-white flex items-center gap-1.5 flex-wrap">
                            <span>${escapeHtml(l.sellerName)}</span>
                            ${typeof renderTcgSellerKeyBadge === "function" ? renderTcgSellerKeyBadge(l.sellerKey, l.sellerName, { compact: true }) : ""}
                            ${directTag}
                            ${goldTag}
                        </div>
                        <div class="text-[10px] text-[#64748B]">★ ${l.sellerRating}% &bull; ${l.sellerSales} sales &bull; Qty: ${l.quantity}</div>
                    </td>
                    <td class="p-2 text-right whitespace-nowrap text-[#CBD5E1]">$${l.price.toFixed(2)}</td>
                    <td class="p-2 text-right whitespace-nowrap">${shipStr}</td>
                    <td class="p-2 text-right whitespace-nowrap">
                        <div class="font-bold text-[#00CED1]">$${l.landedPrice.toFixed(2)}</div>
                        ${l.pricePerPack ? `<div class="text-[10px] text-[#2DD4BF]">$${l.pricePerPack.toFixed(2)}/pk</div>` : ""}
                    </td>
                    <td class="p-2 text-right whitespace-nowrap">${deltaCell}</td>
                    <td class="p-2 text-right whitespace-nowrap">
                        <a href="${l.buyUrl}" target="_blank" rel="noopener" class="btn-crimson inline-block px-2.5 py-1 text-[10px] font-bold uppercase">
                            Buy &rarr;
                        </a>
                    </td>
                </tr>
            `;
        }).join("");

        html += `
            <div class="bg-[#1B2230] border-2 ${borderCls} p-4 font-mono space-y-3">
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 border-b border-[#263245] pb-3">
                    <div class="flex items-start gap-3 min-w-0">
                        <img src="${p.imageUrl}" alt="${p.productName}" loading="lazy" decoding="async" class="w-14 h-14 object-contain border border-[#263245] bg-[#10141D] flex-shrink-0">
                        <div class="min-w-0">
                            <div class="flex flex-wrap items-center gap-1.5">
                                ${dealBadge}
                                <span class="text-[10px] text-[#94A3B8] uppercase">${p.categoryLabel}</span>
                                ${p.packCount ? `<span class="text-[10px] text-[#2DD4BF]">${p.packCount} Packs</span>` : ""}
                            </div>
                            <h4 class="text-sm sm:text-base font-heading font-black text-white mt-0.5">${p.productName}</h4>
                            <div class="text-xs mt-0.5">${savingsText}</div>
                        </div>
                    </div>
                    <div class="flex flex-wrap items-center gap-2 flex-shrink-0">
                        <button type="button" onclick="quickWatchSealedProduct(${p.productId})"
                            class="btn-bridge px-3 py-1.5 text-xs text-[#10B981] border-[#10B981]/40 hover:bg-[#10B981] hover:text-[#10141D] font-bold uppercase">
                            ${p.inWatchlist ? "★ Update Watchlist" : "+ Add to Watchlist"}
                        </button>
                        <a href="${p.bestBuyUrl}" target="_blank" rel="noopener" class="btn-crimson px-3.5 py-1.5 text-xs font-bold uppercase">
                            Best Deal ${bestStr} &rarr;
                        </a>
                    </div>
                </div>

                <!-- Summary Metrics -->
                <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 bg-[#10141D] p-2.5 border border-[#263245] text-xs">
                    <div>
                        <div class="text-[10px] text-[#94A3B8] uppercase">Best Landed Price</div>
                        <div class="text-sm font-bold text-[#00CED1]">${bestStr}</div>
                    </div>
                    <div>
                        <div class="text-[10px] text-[#94A3B8] uppercase">TCG Market Price</div>
                        <div class="text-sm font-bold text-white">${mktStr}</div>
                    </div>
                    <div>
                        <div class="text-[10px] text-[#94A3B8] uppercase">Your Target</div>
                        <div class="text-sm font-bold text-white">${targetStr}</div>
                    </div>
                    <div>
                        <div class="text-[10px] text-[#94A3B8] uppercase">Est. Price / Pack</div>
                        <div class="text-sm font-bold text-[#2DD4BF]">${p.pricePerPack ? '$' + p.pricePerPack.toFixed(2) : 'N/A'}</div>
                    </div>
                </div>

                <!-- Top Live Listings Table -->
                ${rowsHtml ? `
                    <div class="border border-[#263245] bg-[#10141D] overflow-x-auto">
                        <table class="w-full text-left border-collapse">
                            <thead>
                                <tr class="border-b border-[#263245] bg-[#161C28] text-[10px] text-[#94A3B8] uppercase font-bold">
                                    <th class="p-2">Seller</th>
                                    <th class="p-2 text-right">Item</th>
                                    <th class="p-2 text-right">Ship</th>
                                    <th class="p-2 text-right">Landed</th>
                                    <th class="p-2 text-right">vs Mkt</th>
                                    <th class="p-2 text-right">Action</th>
                                </tr>
                            </thead>
                            <tbody>${rowsHtml}</tbody>
                        </table>
                    </div>
                ` : `<div class="text-xs text-[#94A3B8] py-2">No live unopened English listings found for this product.</div>`}
            </div>
        `;
    });

    container.innerHTML = html;
}

async function addSelectedSealedToWatchlist() {
    const selected = buildSelectedSealedPayload();
    if (selected.length === 0) {
        showToast("Please select at least one sealed product to add to your Watchlist.", "warning");
        return;
    }

    const tag = (document.getElementById("sealed-watchlist-tag")?.value || "Sealed").trim() || "Sealed";
    const toleranceMode = document.getElementById("sealed-tolerance-mode")?.value || "market_0";
    const btn = document.getElementById("btn-watch-sealed-selected");
    if (btn) btn.disabled = true;

    try {
        const resp = await fetch("/api/watchlist/add-sealed", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                products: selected,
                tag: tag,
                target_strategy: toleranceMode,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to add sealed products to Watchlist.");
        }

        // Update local watchlist flags
        selected.forEach(s => {
            const found = currentSealedSetProducts.find(p => p.productId === s.productId);
            if (found) found.inWatchlist = true;
        });
        renderSealedSetProducts();
        showToast(data.message || "Added sealed products to your Watchlist!", "success");
    } catch (err) {
        console.error("Error adding sealed products to watchlist:", err);
        showToast(err.message || "Failed to save sealed products.", "error");
    } finally {
        if (btn) btn.disabled = selectedSealedProductIds.size === 0;
    }
}

async function quickWatchSealedProduct(productId) {
    const prod = currentSealedSetProducts.find(p => p.productId === productId);
    if (!prod) return;

    const tag = (document.getElementById("sealed-watchlist-tag")?.value || "Sealed").trim() || "Sealed";
    const toleranceMode = document.getElementById("sealed-tolerance-mode")?.value || "market_0";

    try {
        const resp = await fetch("/api/watchlist/add-sealed", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                products: [{ ...prod, targetPrice: sealedCustomTargets[productId] || null }],
                tag: tag,
                target_strategy: toleranceMode,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to save sealed product to Watchlist.");
        }
        prod.inWatchlist = true;
        renderSealedSetProducts();
        showToast(data.message || `Added ${prod.productName} to your Watchlist!`, "success");
    } catch (err) {
        showToast(err.message || "Could not add sealed product to Watchlist.", "error");
    }
}

function filterRetailerRows() {
    const onlyOpps = document.getElementById('retailers-deals-only-toggle')?.checked;
    document.querySelectorAll('.retailer-deal-row').forEach(tr => {
        const isOpp = tr.getAttribute('data-is-opp') === 'true';
        tr.classList.toggle('hidden', Boolean(onlyOpps && !isOpp));
    });
}

async function dealsSellerAction(action, name, urlOrDomain, vendorPriceId, btnEl) {
    let domain = '';
    if (urlOrDomain) {
        try {
            domain = urlOrDomain.includes('://')
                ? new URL(urlOrDomain).hostname.replace(/^www\./, '')
                : urlOrDomain.replace(/^www\./, '');
        } catch (e) { domain = urlOrDomain; }
    }
    const endpoints = {
        trust: '/api/sealed/trusted-shops/add',
        untrust: '/api/sealed/trusted-shops/remove',
        block: '/api/sealed/blocked-shops/add',
        unblock: '/api/sealed/blocked-shops/remove',
    };
    const payload = { name: name || '', domain: domain || '' };
    if (vendorPriceId) payload.vendor_price_id = vendorPriceId;
    try {
        const resp = await fetch(endpoints[action], {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (resp.ok && data.success) {
            const label = name || domain || 'Seller';
            const verbMap = {
                trust: `Whitelisted "${label}"`,
                untrust: `Removed "${label}" from whitelist`,
                block: `Blacklisted "${label}"`,
                unblock: `Unblocked "${label}"`,
            };
            if (typeof showToast === 'function') {
                showToast(verbMap[action] || 'Updated seller list.', 'success');
            }
            const mgrRow = btnEl ? btnEl.closest('.seller-mgr-row') : null;
            if (mgrRow) {
                mgrRow.remove();
            } else if (btnEl) {
                const actionBox = btnEl.parentElement;
                if (actionBox) {
                    const isTrust = action === 'trust';
                    actionBox.innerHTML = `<span class="text-[10px] font-mono font-bold uppercase ${isTrust ? 'text-[#00CED1]' : 'text-[#FF3358]'}">${isTrust ? '✓ Whitelisted' : 'Blocked'}</span>`;
                }
            } else if (action === 'trust' || action === 'block') {
                const listId = action === 'trust' ? 'trusted-shops-list' : 'blocked-shops-list';
                const listEl = document.getElementById(listId);
                if (listEl) {
                    const emptyEl = listEl.querySelector('.seller-empty-msg');
                    if (emptyEl) emptyEl.remove();
                    const row = document.createElement('div');
                    row.className = 'seller-mgr-row flex items-center justify-between text-xs bg-[#10141D] border border-[#263245] px-2.5 py-1.5';
                    const safeLabel = typeof escapeHtml === 'function' ? escapeHtml(label) : label;
                    const safeDomain = domain && name ? (typeof escapeHtml === 'function' ? escapeHtml(domain) : domain) : '';
                    const oppAction = action === 'trust' ? 'block' : 'trust';
                    const oppLabel = action === 'trust' ? 'Blacklist' : 'Whitelist';
                    const oppColor = action === 'trust' ? 'text-[#FF3358]' : 'text-[#00CED1]';
                    const remAction = action === 'trust' ? 'untrust' : 'unblock';
                    const remLabel = action === 'trust' ? 'Remove' : 'Unblock';
                    const nameArg = JSON.stringify(name || '').replace(/"/g, '&quot;');
                    const domArg = JSON.stringify(domain || '').replace(/"/g, '&quot;');
                    row.innerHTML = `<div class="truncate"><span class="text-white font-bold">${safeLabel}</span>${safeDomain ? `<span class="text-[#64748B] ml-1.5">${safeDomain}</span>` : ''}</div><div class="flex items-center space-x-1.5 flex-shrink-0 ml-2"><button type="button" onclick="dealsSellerAction('${oppAction}', ${nameArg}, ${domArg}, null, this)" class="text-[10px] ${oppColor} hover:underline uppercase font-bold">${oppLabel}</button><span class="text-[#334155]">|</span><button type="button" onclick="dealsSellerAction('${remAction}', ${nameArg}, ${domArg}, null, this)" class="text-[10px] text-[#94A3B8] hover:text-white uppercase">${remLabel}</button></div>`;
                    listEl.prepend(row);
                }
            }
            return true;
        } else {
            alert(data.error || 'Failed to update seller list.');
            return false;
        }
    } catch (err) {
        alert('Network error updating seller list.');
        return false;
    }
}

async function manualSellerAdd(action) {
    const prefix = action === 'trust' ? 'whitelist' : 'blacklist';
    const nameEl = document.getElementById(`input-${prefix}-name`);
    const domainEl = document.getElementById(`input-${prefix}-domain`);
    const name = (nameEl?.value || '').trim();
    const domain = (domainEl?.value || '').trim();
    if (!name && !domain) {
        alert('Enter a store name or domain.');
        return;
    }
    const ok = await dealsSellerAction(action, name, domain, null, null);
    if (ok) {
        if (nameEl) nameEl.value = '';
        if (domainEl) domainEl.value = '';
    }
}

document.addEventListener("DOMContentLoaded", () => {
    if (typeof switchDealsSection !== "function") return;
    if (initLotFinderFromUrl()) {
        return;
    }
    if (typeof initSellerScoutFromUrl === "function" && initSellerScoutFromUrl()) {
        return;
    }
    if (window.location.hash === "#retailers") {
        switchDealsSection("retailers");
    } else if (window.location.hash === "#lots") {
        switchDealsSection("lots");
    } else if (window.location.hash === "#sealed") {
        switchDealsSection("sealed");
    } else if (window.location.hash === "#scout") {
        switchDealsSection("scout");
    } else if (window.location.hash === "#buyout") {
        switchDealsSection("buyout");
    }
});
