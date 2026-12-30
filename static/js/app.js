// =========================================================================
// CHIMAERA // TACTICAL INTELLIGENCE CLIENT TELEMETRY & CONTROLS
// =========================================================================

let currentPrintsData = [];
let autocompleteTimeout = null;
let currentPriceIntel = { market: null, great: null, good: null, fair: null };
let editPriceIntel = { market: null, great: null, good: null, fair: null };
let activeViewMode = "grid";
const swipeTrackState = {
    "registry-swipe-track": { index: 0 },
    "deals-swipe-track": { index: 0 }
};
let isSubmittingAddCard = false;
let printsFetchSeq = 0;
let isSubmittingAcquireCard = false;

async function safeParseJsonResponse(res) {
    const text = await res.text();
    if (!text) return {};
    try {
        return JSON.parse(text);
    } catch (_) {
        return { error: `Unexpected server response (HTTP ${res.status})` };
    }
}

// =========================================================================
// Tactical Timezone Formatter (Eastern Time)
// =========================================================================
function formatESTDate(dateInput, includeTime = true) {
    if (!dateInput) return "--";
    try {
        const d = (dateInput instanceof Date) ? dateInput : new Date(dateInput);
        if (isNaN(d.getTime())) return String(dateInput);
        const options = {
            timeZone: "America/New_York",
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            ...(includeTime ? {
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
                hour12: false
            } : {})
        };
        return new Intl.DateTimeFormat("en-US", options).format(d) + " EST";
    } catch {
        return String(dateInput);
    }
}

// =========================================================================
// Tactical Toast Notification System
// =========================================================================
function showToast(message, type = "success") {
    const container = document.getElementById("toast-container");
    if (!container) return;

    const toast = document.createElement("div");
    let borderColor = "border-[#00CED1]";
    let prefixTag = "[SYS:CONFIRMED]";
    let textColor = "text-[#00CED1]";

    if (type === "error") {
        borderColor = "border-[#DC143C]";
        prefixTag = "[SYS:ALERT]";
        textColor = "text-[#FF3358]";
    } else if (type === "info") {
        borderColor = "border-[#3D4F6B]";
        prefixTag = "[SYS:TELEMETRY]";
        textColor = "text-[#94A3B8]";
    }
    
    toast.className = `bg-[#1B2230] ${borderColor} border text-[#F1F5F9] text-xs px-4 py-3 font-mono flex items-start justify-between space-x-2.5 transition-all duration-200 transform translate-y-2 opacity-0 pointer-events-auto shadow-xl max-w-md`;
    toast.innerHTML = `
        <div class="flex items-start space-x-2 min-w-0">
            <span class="${textColor} font-bold text-xs uppercase tracking-wider flex-shrink-0">${prefixTag}</span>
            <span class="tracking-tight text-xs text-[#F1F5F9] whitespace-pre-wrap">${message}</span>
        </div>
        <button onclick="this.parentElement.remove()" class="text-[#94A3B8] hover:text-white text-sm leading-none ml-2 flex-shrink-0">&times;</button>
    `;

    container.appendChild(toast);

    // Animate in
    requestAnimationFrame(() => {
        toast.classList.remove("translate-y-2", "opacity-0");
    });

    // ONLY auto-remove non-error toasts; keep error alerts visible until dismissed
    if (type !== "error") {
        setTimeout(() => {
            if (toast.parentElement) {
                toast.classList.add("opacity-0", "translate-y-2");
                setTimeout(() => toast.remove(), 250);
            }
        }, 4500);
    }
}

// =========================================================================
// Modal & Viewport Scroll Lock Controls
// =========================================================================
window.openModalsCount = 0;

function lockBody() {
    window.openModalsCount = Math.max(0, window.openModalsCount) + 1;
    document.body.classList.add("overflow-hidden");
}

function unlockBody(force = false) {
    if (force) {
        window.openModalsCount = 0;
    } else {
        window.openModalsCount = Math.max(0, window.openModalsCount - 1);
    }
    if (window.openModalsCount === 0) {
        document.body.classList.remove("overflow-hidden");
    }
}

function openAddCardModal() {
    const modal = document.getElementById("modal-add-card");
    if (modal) {
        const wasHidden = modal.classList.contains("hidden");
        modal.classList.remove("hidden");
        if (wasHidden) lockBody();
        isSubmittingAddCard = false;
        const submitBtn = document.getElementById("btn-submit-add-card");
        if (submitBtn) {
            submitBtn.innerHTML = "Add to Watchlist";
            submitBtn.disabled = (!currentPrintsData || currentPrintsData.length === 0);
        }
        const input = document.getElementById("card-search-input");
        if (input && window.matchMedia("(min-width: 768px)").matches) input.focus();
    }
}

function appDebounce(fn, delayMs = 150) {
    let timer = null;
    return function (...args) {
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => {
            timer = null;
            fn.apply(this, args);
        }, delayMs);
    };
}

// =========================================================================
// Card Image Overlay / Enlarged View Controls
// =========================================================================
function openCardImageModal(imageUri, cardName, setCode, collectorNumber, finish) {
    if (!imageUri) return;
    const modal = document.getElementById("modal-card-image");
    const imgElem = document.getElementById("modal-card-image-img");
    const nameElem = document.getElementById("modal-card-image-name");
    const metaElem = document.getElementById("modal-card-image-meta");
    const finishElem = document.getElementById("modal-card-image-finish");

    if (!modal || !imgElem) return;

    if (nameElem) {
        nameElem.textContent = cardName || "Card Intel";
        nameElem.title = cardName || "";
    }

    if (metaElem) {
        if (setCode && setCode.toUpperCase() !== "ANY") {
            metaElem.textContent = `${setCode.toUpperCase()}${collectorNumber ? ' #' + collectorNumber : ''}`;
            metaElem.classList.remove("hidden");
        } else {
            metaElem.textContent = "ANY VERSION";
            metaElem.classList.remove("hidden");
        }
    }

    if (finishElem) {
        if (finish) {
            finishElem.textContent = finish.toUpperCase();
            finishElem.classList.remove("hidden");
        } else {
            finishElem.classList.add("hidden");
        }
    }

    const actionsEl = document.getElementById("modal-card-image-actions");
    if (actionsEl) {
        const cleanName = String(cardName || "").trim();
        const isSealedFinish = String(finish || "").trim().toLowerCase() === "sealed";
        if (cleanName && !isSealedFinish) {
            const encName = encodeURIComponent(cleanName);
            const path = (window.location && window.location.pathname) || "/";
            const links = [];
            if (!path.startsWith("/add-evaluator")) {
                links.push(`<a href="/add-evaluator?card=${encName}" class="px-2 py-1 bg-[#10141D] hover:bg-[#00CED1]/20 text-[#00CED1] border border-[#263245] hover:border-[#00CED1]/60 text-[10px] font-bold uppercase transition" title="Evaluate ${escapeHtml(cleanName)} for your Commander decks">🧠 Eval Decks</a>`);
            }
            if (!path.startsWith("/inventory")) {
                links.push(`<a href="/inventory?q=${encName}" class="px-2 py-1 bg-[#10141D] hover:bg-[#10B981]/20 text-[#10B981] border border-[#263245] hover:border-[#10B981]/60 text-[10px] font-bold uppercase transition" title="Search ${escapeHtml(cleanName)} in Collection / Binder">💼 Binder</a>`);
            }
            if (!path.startsWith("/buylist")) {
                links.push(`<a href="/buylist?q=${encName}" class="px-2 py-1 bg-[#10141D] hover:bg-[#2DD4BF]/20 text-[#2DD4BF] border border-[#263245] hover:border-[#2DD4BF]/60 text-[10px] font-bold uppercase transition" title="Check Mighty Meeple buylist quote for ${escapeHtml(cleanName)}">💵 Buylist</a>`);
            }
            if (path !== "/") {
                links.push(`<a href="/?q=${encName}" class="px-2 py-1 bg-[#10141D] hover:bg-[#C084FC]/20 text-[#C084FC] border border-[#263245] hover:border-[#C084FC]/60 text-[10px] font-bold uppercase transition" title="Find ${escapeHtml(cleanName)} in Watchlist">👁 Watchlist</a>`);
            }
            actionsEl.innerHTML = links.join("");
            actionsEl.classList.toggle("hidden", links.length === 0);
        } else {
            actionsEl.innerHTML = "";
            actionsEl.classList.add("hidden");
        }
    }

    // Set dataset tracker to avoid async image swap race conditions
    imgElem.dataset.currentCard = cardName || imageUri;

    // Immediately show existing cached image so there is no blank loading flicker
    imgElem.onerror = function() {
        imgElem.onerror = null;
        imgElem.src = imageUri;
    };
    imgElem.src = imageUri;
    imgElem.alt = cardName || "Card Art";

    // If Scryfall normal URL, asynchronously upgrade to large high-res version
    if (imageUri && imageUri.includes("/normal/")) {
        const largeUri = imageUri.replace("/normal/", "/large/");
        const highResLoader = new Image();
        highResLoader.onload = function() {
            if (modal && !modal.classList.contains("hidden") && imgElem.dataset.currentCard === (cardName || imageUri)) {
                imgElem.src = largeUri;
            }
        };
        highResLoader.src = largeUri;
    }

    modal.classList.remove("hidden");
    lockBody();
}

function openCardImageOverlay(el) {
    if (!el) return;
    const imageUri = el.dataset.cardImage || el.getAttribute("src") || "";
    const cardName = el.dataset.cardName || el.getAttribute("alt") || "";
    const setCode = el.dataset.cardSet || "";
    const collectorNumber = el.dataset.cardNumber || "";
    const finish = el.dataset.cardFinish || "";
    openCardImageModal(imageUri, cardName, setCode, collectorNumber, finish);
}

function closeCardImageModal() {
    const modal = document.getElementById("modal-card-image");
    if (modal) {
        const wasVisible = !modal.classList.contains("hidden");
        modal.classList.add("hidden");
        if (wasVisible) unlockBody();
    }
}

function handleCardImageBackdropClick(e) {
    if (e.target && e.target.id === "modal-card-image") {
        closeCardImageModal();
    }
}

function setModalTag(inputId, tagName) {
    const input = document.getElementById(inputId);
    if (input) {
        input.value = tagName;
        input.focus();
    }
}

function updateBuyoutTagButton(tagValue) {
    const btn = document.getElementById("btn-buyout-selected-tag");
    const lbl = document.getElementById("btn-buyout-selected-tag-label");
    if (!btn) return;
    const clean = (tagValue || "").trim();
    if (!clean || clean.toLowerCase() === "all") {
        btn.classList.add("hidden");
        btn.classList.remove("inline-flex");
        return;
    }
    btn.classList.remove("hidden");
    btn.classList.add("inline-flex");
    btn.href = `/deals?tag=${encodeURIComponent(clean)}&autorun=1#buyout`;
    if (lbl) {
        lbl.textContent = clean.toLowerCase() === "__untagged__" ? "Buy Out Untagged" : "Buy Out Tag";
    }
}

function filterByTag(tagName) {
    const filter = document.getElementById("watchlist-filter-tag");
    const tagVal = (tagName || "").toLowerCase().trim();
    if (filter) {
        filter.value = tagVal;
    }
    syncTagPillHighlight(".tag-pill-btn", tagVal);
    updateBuyoutTagButton(tagName);
    filterWatchlist();
}

function syncTagDropdownToPills(tagValue) {
    syncTagPillHighlight(".tag-pill-btn", tagValue);
    updateBuyoutTagButton(tagValue);
    filterWatchlist();
}

function filterDealsByTag(tagName) {
    const filter = document.getElementById("deals-filter-tag");
    const tagVal = (tagName || "").toLowerCase().trim();
    if (filter) {
        filter.value = tagVal;
    }
    syncTagPillHighlight(".deals-tag-pill", tagVal);
    filterDeals();
}

function syncDealsTagDropdownToPills(tagValue) {
    syncTagPillHighlight(".deals-tag-pill", tagValue);
    filterDeals();
}

function syncTagPillHighlight(pillSelector, tagValue) {
    const pills = document.querySelectorAll(pillSelector);
    const cleanTag = (tagValue || "").toLowerCase().trim();
    pills.forEach(p => {
        const pillTag = (p.dataset.tag || "").toLowerCase().trim();
        if (pillTag === cleanTag || (!cleanTag && pillTag === "all") || (cleanTag === "all" && pillTag === "all")) {
            p.classList.add("active");
        } else {
            p.classList.remove("active");
        }
    });
}

function closeAddCardModal() {
    const modal = document.getElementById("modal-add-card");
    if (modal) {
        const wasVisible = !modal.classList.contains("hidden");
        modal.classList.add("hidden");
        if (wasVisible) unlockBody();
        printsFetchSeq++;
        isSubmittingAddCard = false;
        const searchInput = document.getElementById("card-search-input");
        if (searchInput) searchInput.value = "";
        const tagInput = document.getElementById("card-tag-input");
        if (tagInput) tagInput.value = "";
        const targetPriceInput = document.getElementById("card-target-price-input");
        if (targetPriceInput) targetPriceInput.value = "";
        const dropdown = document.getElementById("autocomplete-dropdown");
        if (dropdown) dropdown.classList.add("hidden");
        const printContainer = document.getElementById("print-selector-container");
        if (printContainer) printContainer.classList.add("hidden");
        const submitBtn = document.getElementById("btn-submit-add-card");
        if (submitBtn) {
            submitBtn.disabled = true;
            submitBtn.innerHTML = "Add to Watchlist";
        }
        currentPrintsData = [];
        currentPriceIntel = { market: null, great: null, good: null, fair: null };
    }
}

function openBulkAddModal() {
    const modal = document.getElementById("modal-bulk-add");
    if (modal) {
        const wasHidden = modal.classList.contains("hidden");
        modal.classList.remove("hidden");
        if (wasHidden) lockBody();
        const textarea = document.getElementById("bulk-cards-input");
        if (textarea) {
            if (window.matchMedia("(min-width: 768px)").matches) textarea.focus();
            updateBulkCount();
        }
    }
}

const debouncedUpdateBulkCount = appDebounce(updateBulkCount, 150);

function closeBulkAddModal() {
    const modal = document.getElementById("modal-bulk-add");
    if (modal) {
        const wasVisible = !modal.classList.contains("hidden");
        modal.classList.add("hidden");
        if (wasVisible) unlockBody();
        const tagInput = document.getElementById("bulk-tag-input");
        if (tagInput) tagInput.value = "";
        const progressBox = document.getElementById("bulk-progress-box");
        if (progressBox) progressBox.classList.add("hidden");
        const submitBtn = document.getElementById("btn-submit-bulk-add");
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = "<span>Register Targets</span>";
        }
    }
}

function switchToBulkAddModal() {
    closeAddCardModal();
    openBulkAddModal();
}

function switchToSingleAddModal() {
    closeBulkAddModal();
    openAddCardModal();
}

function parseCardNamesFromText(text) {
    if (!text) return [];
    const lines = text.split(/\r?\n/);
    const rawNames = [];
    lines.forEach(line => {
        if (!line.trim()) return;
        const parts = line.split(";");
        parts.forEach(p => {
            const cleaned = p.trim().replace(/^["']|["']$/g, "").trim();
            if (cleaned) rawNames.push(cleaned);
        });
    });
    const seen = new Set();
    const unique = [];
    rawNames.forEach(n => {
        const lower = n.toLowerCase();
        if (!seen.has(lower)) {
            seen.add(lower);
            unique.push(n);
        }
    });
    return unique;
}

function updateBulkCount() {
    const textarea = document.getElementById("bulk-cards-input");
    const badge = document.getElementById("bulk-counter-badge");
    if (!textarea || !badge) return;

    const names = parseCardNamesFromText(textarea.value);
    const count = names.length;
    badge.textContent = `[ ${count} Target${count === 1 ? '' : 's'} Identified ]`;
    if (count > 0) {
        badge.className = "text-[11px] font-mono text-[#00CED1] font-bold bg-[#10141D] px-2 py-0.5 border border-[#00CED1]/40";
    } else {
        badge.className = "text-[11px] font-mono text-[#94A3B8] font-bold bg-[#10141D] px-2 py-0.5 border border-[#263245]";
    }
}

function toggleBulkCustomTargetInput() {
    const strategySelect = document.getElementById("bulk-target-strategy-select");
    const container = document.getElementById("bulk-custom-price-container");
    if (strategySelect && container) {
        if (strategySelect.value === "custom") {
            container.classList.remove("hidden");
            document.getElementById("bulk-custom-target-input")?.focus();
        } else {
            container.classList.add("hidden");
        }
    }
}

async function openEditTargetModal(id, name, currentTarget, notifyMM = true, isAnyVersion = true, currentTag = "", currentFinish = "", notifyCK = true, notifySCG = true, notifyCSI = true, notifyGSG = true, notifyTOF = true, notifyMP = true) {
    const modal = document.getElementById("modal-edit-target");
    if (!modal) return;

    document.getElementById("edit-target-item-id").value = id;
    document.getElementById("edit-target-card-name").textContent = `TARGET: ${name}`;
    document.getElementById("edit-target-price-input").value = currentTarget !== null ? currentTarget : "";
    
    const tagInput = document.getElementById("edit-target-tag-input");
    if (tagInput) {
        tagInput.value = currentTag || "";
    }

    const finishSelect = document.getElementById("edit-target-finish-select");
    if (finishSelect) {
        const domFinish = (document.getElementById(`card-row-${id}`) || document.getElementById(`deal-card-${id}`))?.dataset?.cardFinish;
        const resolvedFinish = (currentFinish || domFinish || "any").toLowerCase().trim();
        finishSelect.value = resolvedFinish;
    }

    const scopeElem = document.getElementById("edit-target-scope-label");
    if (scopeElem) {
        scopeElem.textContent = `Surveillance Scope: ${isAnyVersion ? 'Any Version (Card in General)' : 'Specific Printing'}`;
    }

    const mmCheckbox = document.getElementById("edit-target-mm-alert");
    if (mmCheckbox) {
        mmCheckbox.checked = Boolean(notifyMM);
    }

    const ckCheckbox = document.getElementById("edit-target-ck-alert");
    if (ckCheckbox) {
        ckCheckbox.checked = Boolean(notifyCK);
    }

    const scgCheckbox = document.getElementById("edit-target-scg-alert");
    if (scgCheckbox) {
        scgCheckbox.checked = Boolean(notifySCG);
    }

    const csiCheckbox = document.getElementById("edit-target-csi-alert");
    if (csiCheckbox) {
        csiCheckbox.checked = Boolean(notifyCSI);
    }

    const gsgCheckbox = document.getElementById("edit-target-gsg-alert");
    if (gsgCheckbox) {
        gsgCheckbox.checked = Boolean(notifyGSG);
    }

    const tofCheckbox = document.getElementById("edit-target-tof-alert");
    if (tofCheckbox) {
        tofCheckbox.checked = Boolean(notifyTOF);
    }

    const mpCheckbox = document.getElementById("edit-target-mp-alert");
    if (mpCheckbox) {
        mpCheckbox.checked = Boolean(notifyMP);
    }

    modal.classList.remove("hidden");
    lockBody();
    if (window.matchMedia("(min-width: 768px)").matches) {
        document.getElementById("edit-target-price-input").focus();
    }

    // Fetch price intel for quick presets in edit modal
    try {
        const res = await fetch(`/api/card/price-intel?name=${encodeURIComponent(name)}`);
        if (res.ok) {
            const data = await res.json();
            const mp = data.market_price;
            if (mp && mp > 0) {
                editPriceIntel = {
                    market: mp,
                    great: data.targets.great_deal_20,
                    good: data.targets.good_deal_10,
                    fair: data.targets.fair_market,
                };
                const gLabel = document.getElementById("label-edit-preset-great");
                const gdLabel = document.getElementById("label-edit-preset-good");
                const mLabel = document.getElementById("label-edit-preset-market");
                if (gLabel && editPriceIntel.great) gLabel.textContent = `-20% ($${editPriceIntel.great.toFixed(2)})`;
                if (gdLabel && editPriceIntel.good) gdLabel.textContent = `-10% ($${editPriceIntel.good.toFixed(2)})`;
                if (mLabel && editPriceIntel.fair) mLabel.textContent = `100% ($${editPriceIntel.fair.toFixed(2)})`;
            }
        }
    } catch (e) {
        console.debug("Failed to fetch price intel for edit modal:", e);
    }
}

function closeEditTargetModal() {
    const modal = document.getElementById("modal-edit-target");
    if (modal) {
        const wasVisible = !modal.classList.contains("hidden");
        modal.classList.add("hidden");
        if (wasVisible) unlockBody();
    }
}

// =========================================================================
// Price Intelligence Presets
// =========================================================================
function applyTargetPreset(type) {
    const input = document.getElementById("card-target-price-input");
    if (!input || !currentPriceIntel.market) return;

    if (type === "great" && currentPriceIntel.great !== null) {
        input.value = currentPriceIntel.great.toFixed(2);
    } else if (type === "good" && currentPriceIntel.good !== null) {
        input.value = currentPriceIntel.good.toFixed(2);
    } else if (type === "market" && currentPriceIntel.fair !== null) {
        input.value = currentPriceIntel.fair.toFixed(2);
    }
}

function applyEditTargetPreset(type) {
    const input = document.getElementById("edit-target-price-input");
    if (!input || !editPriceIntel.market) return;

    if (type === "great" && editPriceIntel.great !== null) {
        input.value = editPriceIntel.great.toFixed(2);
    } else if (type === "good" && editPriceIntel.good !== null) {
        input.value = editPriceIntel.good.toFixed(2);
    } else if (type === "market" && editPriceIntel.fair !== null) {
        input.value = editPriceIntel.fair.toFixed(2);
    }
}

function updatePriceIntelPresets(marketPrice) {
    const marketLabel = document.getElementById("intel-market-price");
    const labelGreat = document.getElementById("label-preset-great");
    const labelGood = document.getElementById("label-preset-good");
    const labelMarket = document.getElementById("label-preset-market");

    if (!marketPrice || marketPrice <= 0) {
        currentPriceIntel = { market: null, great: null, good: null, fair: null };
        if (marketLabel) marketLabel.textContent = "Estimating...";
        if (labelGreat) labelGreat.textContent = "-20%";
        if (labelGood) labelGood.textContent = "-10%";
        if (labelMarket) labelMarket.textContent = "100%";
        return;
    }

    const great = Math.round(marketPrice * 0.80 * 100) / 100;
    const good = Math.round(marketPrice * 0.90 * 100) / 100;
    const fair = Math.round(marketPrice * 100) / 100;

    currentPriceIntel = {
        market: marketPrice,
        great: great,
        good: good,
        fair: fair,
    };

    if (marketLabel) marketLabel.textContent = `$${fair.toFixed(2)}`;
    if (labelGreat) labelGreat.textContent = `-20% ($${great.toFixed(2)})`;
    if (labelGood) labelGood.textContent = `-10% ($${good.toFixed(2)})`;
    if (labelMarket) labelMarket.textContent = `100% ($${fair.toFixed(2)})`;
}

// =========================================================================
function getLowestPriceAcrossPrints(prints, finish) {
    if (!prints || prints.length === 0) return null;
    let prices = [];
    if (finish === "any") {
        prints.forEach(p => {
            if (!p.prices) return;
            [p.prices.usd, p.prices.usd_foil, p.prices.usd_etched].forEach(v => {
                if (v) {
                    const num = parseFloat(v);
                    if (!isNaN(num) && num > 0) prices.push(num);
                }
            });
        });
    } else {
        const finishKey = finish === "foil" ? "usd_foil" : (finish === "etched" ? "usd_etched" : "usd");
        prints.forEach(p => {
            if (!p.prices) return;
            const val = p.prices[finishKey] || (finish === "nonfoil" ? p.prices.usd : null);
            if (val) {
                const num = parseFloat(val);
                if (!isNaN(num) && num > 0) {
                    prices.push(num);
                }
            }
        });
        if (prices.length === 0) {
            prints.forEach(p => {
                if (!p.prices) return;
                [p.prices.usd, p.prices.usd_foil, p.prices.usd_etched].forEach(v => {
                    if (v) {
                        const num = parseFloat(v);
                        if (!isNaN(num) && num > 0) prices.push(num);
                    }
                });
            });
        }
    }
    return prices.length > 0 ? Math.min(...prices) : null;
}

// =========================================================================
// Autocomplete & Print Selection
// =========================================================================
function escapeHtml(str) {
    if (!str) return "";
    return String(str)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

function toScryfallThumb(url) {
    if (!url || typeof url !== "string") return url || "";
    if (url.includes("cards.scryfall.io/normal/")) return url.replace("cards.scryfall.io/normal/", "cards.scryfall.io/small/");
    if (url.includes("cards.scryfall.io/large/")) return url.replace("cards.scryfall.io/large/", "cards.scryfall.io/small/");
    return url;
}

// =========================================================================
// Copyable TCGplayer Seller Key Badge Helper
// =========================================================================
function _fallbackCopyText(text) {
    try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "-9999px";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        ta.setSelectionRange(0, text.length);
        const ok = document.execCommand("copy");
        document.body.removeChild(ta);
        return ok;
    } catch (_) {
        return false;
    }
}

function _flashSellerKeyCopied(triggerEl) {
    if (!triggerEl) return;
    triggerEl.classList.add("copied");
    const copyIcon = triggerEl.querySelector(".tcg-seller-key-icon-copy");
    const checkIcon = triggerEl.querySelector(".tcg-seller-key-icon-check");
    if (copyIcon) copyIcon.classList.add("hidden");
    if (checkIcon) checkIcon.classList.remove("hidden");
    if (triggerEl._copyResetTimer) clearTimeout(triggerEl._copyResetTimer);
    triggerEl._copyResetTimer = setTimeout(() => {
        triggerEl.classList.remove("copied");
        if (copyIcon) copyIcon.classList.remove("hidden");
        if (checkIcon) checkIcon.classList.add("hidden");
    }, 1500);
}

function copyTcgSellerKey(sellerKey, sellerName = "", triggerEl = null, ev = null) {
    if (ev) {
        ev.stopPropagation();
        ev.preventDefault();
    }
    const cleanKey = String(sellerKey || "").trim();
    if (!cleanKey) return;
    const cleanName = String(sellerName || "").trim();
    const labelSuffix = cleanName ? ` (${cleanName})` : "";

    const onSuccess = () => {
        _flashSellerKeyCopied(triggerEl);
        if (typeof showToast === "function") {
            showToast(`Copied seller key ${cleanKey}${labelSuffix}`, "success");
        }
    };

    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        navigator.clipboard.writeText(cleanKey).then(onSuccess).catch(() => {
            if (_fallbackCopyText(cleanKey)) {
                onSuccess();
            } else if (typeof showToast === "function") {
                showToast(`Could not copy seller key ${cleanKey}.`, "error");
            }
        });
    } else if (_fallbackCopyText(cleanKey)) {
        onSuccess();
    } else if (typeof showToast === "function") {
        showToast(`Could not copy seller key ${cleanKey}.`, "error");
    }
}

function copyTcgSellerKeyFromEl(el, ev) {
    if (ev) {
        ev.stopPropagation();
        ev.preventDefault();
    }
    if (!el) return;
    copyTcgSellerKey(el.dataset.sellerKey || "", el.dataset.sellerName || "", el);
}

function renderTcgSellerKeyBadge(sellerKey, sellerName = "", options = {}) {
    const cleanKey = String(sellerKey || "").trim();
    if (!cleanKey) return "";
    const escKey = escapeHtml(cleanKey);
    const escName = escapeHtml(String(sellerName || "").trim());
    const classes = ["tcg-seller-key-badge"];
    if (options && options.compact) classes.push("is-compact");
    if (options && options.embedded) classes.push("is-embedded");
    const extraCls = options && options.extraClass ? ` ${options.extraClass}` : "";
    const titleText = escName
        ? `Click to copy TCGplayer seller key ${escKey} (${escName})`
        : `Click to copy TCGplayer seller key ${escKey}`;
    return `<button type="button" class="${classes.join(" ")}${extraCls}" data-seller-key="${escKey}" data-seller-name="${escName}" onclick="copyTcgSellerKeyFromEl(this, event)" title="${titleText}" aria-label="${titleText}"><span class="tcg-seller-key-text">${escKey}</span><svg class="tcg-seller-key-icon tcg-seller-key-icon-copy" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path></svg><svg class="tcg-seller-key-icon tcg-seller-key-icon-check hidden" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2.5" d="M5 13l4 4L19 7"></path></svg></button>`;
}

document.addEventListener("DOMContentLoaded", () => {
    const searchInput = document.getElementById("card-search-input");
    const dropdown = document.getElementById("autocomplete-dropdown");
    const printSelect = document.getElementById("card-print-select");
    const finishSelect = document.getElementById("card-finish-select");
    const searchBtn = document.getElementById("btn-search-card");

    if (searchInput) {
        searchInput.addEventListener("input", (e) => {
            const query = e.target.value.trim();
            clearTimeout(autocompleteTimeout);

            // Invalidate previously loaded prints when the search text diverges so stale cards cannot be submitted
            if (currentPrintsData && currentPrintsData.length > 0) {
                const selectedName = (currentPrintsData[0]?.name || "").toLowerCase();
                if (query.toLowerCase() !== selectedName) {
                    currentPrintsData = [];
                    currentPriceIntel = { market: null, great: null, good: null, fair: null };
                    const printContainer = document.getElementById("print-selector-container");
                    if (printContainer) printContainer.classList.add("hidden");
                    const submitBtn = document.getElementById("btn-submit-add-card");
                    if (submitBtn) submitBtn.disabled = true;
                }
            }

            if (query.length < 2) {
                dropdown.classList.add("hidden");
                dropdown.innerHTML = "";
                return;
            }

            autocompleteTimeout = setTimeout(async () => {
                try {
                    const res = await fetch(`/api/scryfall/autocomplete?q=${encodeURIComponent(query)}`);
                    const data = await res.json();
                    const suggestions = data.suggestions || [];

                    if (suggestions.length === 0) {
                        dropdown.innerHTML = `
                            <div class="p-3 text-xs font-mono text-[#94A3B8] text-center uppercase font-medium">[ NO MATCHING TARGETS IDENTIFIED ]</div>
                            <div class="px-3.5 py-3 sm:py-2.5 text-sm sm:text-xs font-mono text-[#00CED1] hover:bg-[#222B3D] active:bg-[#222B3D] cursor-pointer transition flex items-center justify-between min-h-[44px] sm:min-h-0"
                                 data-action="search-direct">
                                <span>🔍 Search Scryfall directly for "${escapeHtml(query)}"</span>
                                <span class="text-xs text-[#00CED1] font-bold flex-shrink-0 ml-2">&rarr;</span>
                            </div>
                        `;
                    } else {
                        const itemsHtml = suggestions.map(name => `
                            <div class="px-3.5 py-3 sm:py-2.5 text-sm sm:text-xs font-mono text-white hover:bg-[#222B3D] active:bg-[#222B3D] hover:text-[#00CED1] cursor-pointer transition flex items-center justify-between min-h-[44px] sm:min-h-0"
                                 data-card-name="${escapeHtml(name)}">
                                <span class="truncate">${escapeHtml(name)}</span>
                                <span class="text-xs text-[#00CED1] font-bold flex-shrink-0 ml-2">&rarr;</span>
                            </div>
                        `).join("");
                        const directHtml = `
                            <div class="px-3.5 py-3 sm:py-2 text-xs sm:text-[11px] font-mono text-[#00CED1] hover:bg-[#222B3D] active:bg-[#222B3D] cursor-pointer transition flex items-center justify-between bg-[#151B27] min-h-[44px] sm:min-h-0"
                                 data-action="search-direct">
                                <span class="truncate">🔍 Search Scryfall directly for "${escapeHtml(query)}"</span>
                                <span class="text-xs font-bold flex-shrink-0 ml-2">&rarr;</span>
                            </div>
                        `;
                        dropdown.innerHTML = itemsHtml + directHtml;
                    }
                    dropdown.classList.remove("hidden");
                } catch (err) {
                    console.error("Autocomplete error:", err);
                }
            }, 250);
        });

        let autocompleteHighlightIndex = -1;

        function updateAutocompleteHighlight() {
            if (!dropdown) return;
            const items = Array.from(dropdown.querySelectorAll("[data-card-name], [data-action='search-direct']"));
            items.forEach((el, idx) => {
                if (idx === autocompleteHighlightIndex) {
                    el.classList.add("bg-[#222B3D]", "text-[#00CED1]");
                    el.scrollIntoView({ block: "nearest" });
                } else {
                    el.classList.remove("bg-[#222B3D]", "text-[#00CED1]");
                }
            });
        }

        searchInput.addEventListener("input", () => {
            autocompleteHighlightIndex = -1;
        });

        searchInput.addEventListener("keydown", (e) => {
            const isDropdownVisible = dropdown && !dropdown.classList.contains("hidden");
            const items = isDropdownVisible
                ? Array.from(dropdown.querySelectorAll("[data-card-name], [data-action='search-direct']"))
                : [];

            if (e.key === "ArrowDown" && items.length > 0) {
                e.preventDefault();
                autocompleteHighlightIndex = (autocompleteHighlightIndex + 1) % items.length;
                updateAutocompleteHighlight();
                return;
            }
            if (e.key === "ArrowUp" && items.length > 0) {
                e.preventDefault();
                autocompleteHighlightIndex = (autocompleteHighlightIndex - 1 + items.length) % items.length;
                updateAutocompleteHighlight();
                return;
            }
            if (e.key === "Enter") {
                e.preventDefault();
                if (isDropdownVisible && autocompleteHighlightIndex >= 0 && autocompleteHighlightIndex < items.length) {
                    const activeEl = items[autocompleteHighlightIndex];
                    const cardName = activeEl.getAttribute("data-card-name");
                    if (cardName) {
                        selectCardName(cardName);
                    } else if (searchInput.value.trim().length >= 2) {
                        selectCardName(searchInput.value.trim());
                    }
                    return;
                }
                const firstCardItem = dropdown.querySelector("[data-card-name]");
                if (firstCardItem && isDropdownVisible) {
                    const cardName = firstCardItem.getAttribute("data-card-name");
                    if (cardName) selectCardName(cardName);
                } else if (searchInput.value.trim().length >= 2) {
                    selectCardName(searchInput.value.trim());
                }
            }
        });
    }

    if (searchBtn && searchInput) {
        searchBtn.addEventListener("click", () => {
            const val = searchInput.value.trim();
            if (val.length >= 2) {
                selectCardName(val);
            }
        });
    }

    if (dropdown) {
        dropdown.addEventListener("click", (e) => {
            const item = e.target.closest("[data-card-name]");
            if (item) {
                const cardName = item.getAttribute("data-card-name");
                if (cardName) selectCardName(cardName);
                return;
            }
            const direct = e.target.closest('[data-action="search-direct"]');
            if (direct && searchInput) {
                const val = searchInput.value.trim();
                if (val) selectCardName(val);
                return;
            }
        });
    }

    if (printSelect) {
        printSelect.addEventListener("change", () => {
            updateSelectedPrintView();
        });
    }

    if (finishSelect) {
        finishSelect.addEventListener("change", () => {
            updateSelectedPrintView();
        });
    }

    // Close autocomplete on click outside
    document.addEventListener("click", (e) => {
        if (searchInput && dropdown && !searchInput.contains(e.target) && !dropdown.contains(e.target)) {
            dropdown.classList.add("hidden");
        }
    });

    // Close modals on backdrop click
    const modalIds = ["modal-add-card", "modal-bulk-add", "modal-edit-target", "modal-cadence-settings", "modal-buylist-variants", "modal-card-image", "modal-command-palette"];
    modalIds.forEach(id => {
        const modal = document.getElementById(id);
        if (modal) {
            modal.addEventListener("click", (e) => {
                if (e.target === modal) {
                    if (id === "modal-add-card") closeAddCardModal();
                    else if (id === "modal-bulk-add") closeBulkAddModal();
                    else if (id === "modal-edit-target") closeEditTargetModal();
                    else if (id === "modal-cadence-settings") closeCadenceModal();
                    else if (id === "modal-buylist-variants" && typeof closeBuylistVariantModal === "function") closeBuylistVariantModal();
                    else if (id === "modal-card-image") closeCardImageModal();
                    else if (id === "modal-command-palette") closeCommandPalette();
                }
            });
        }
    });

    // Close modals on Escape key & handle Ctrl+K / '/' global shortcuts
    document.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
            e.preventDefault();
            const cpModal = document.getElementById("modal-command-palette");
            if (cpModal && !cpModal.classList.contains("hidden")) {
                closeCommandPalette();
            } else {
                openCommandPalette();
            }
            return;
        }

        if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey) {
            const activeEl = document.activeElement;
            const isTyping = activeEl && (
                activeEl.tagName === "INPUT" ||
                activeEl.tagName === "TEXTAREA" ||
                activeEl.tagName === "SELECT" ||
                activeEl.isContentEditable
            );
            if (!isTyping && window.openModalsCount === 0) {
                const searchBox = document.getElementById("watchlist-search") ||
                    document.getElementById("deals-search") ||
                    document.getElementById("inventorySearch") ||
                    document.getElementById("buylist-single-search") ||
                    document.getElementById("single-card-search");
                if (searchBox) {
                    e.preventDefault();
                    searchBox.focus();
                    searchBox.select();
                }
            }
            return;
        }

        if (e.key === "Escape") {
            closeAddCardModal();
            closeBulkAddModal();
            closeEditTargetModal();
            closeCadenceModal();
            closeCardImageModal();
            closeAcquireCardModal();
            closeCommandPalette();
            if (typeof closeBuylistVariantModal === "function") closeBuylistVariantModal();
            closeMobileDrawer();
            const logoMenu = document.getElementById("logo-dropdown-menu");
            if (logoMenu && !logoMenu.classList.contains("hidden")) {
                logoMenu.classList.add("hidden");
            }
        }
    });
});

async function selectCardName(cardName) {
    const searchInput = document.getElementById("card-search-input");
    const dropdown = document.getElementById("autocomplete-dropdown");
    const printContainer = document.getElementById("print-selector-container");
    const printSelect = document.getElementById("card-print-select");
    const finishSelect = document.getElementById("card-finish-select");
    const submitBtn = document.getElementById("btn-submit-add-card");
    const searchBtn = document.getElementById("btn-search-card");

    const reqSeq = ++printsFetchSeq;
    currentPrintsData = [];
    if (submitBtn) submitBtn.disabled = true;
    if (searchInput) searchInput.value = cardName;
    if (dropdown) dropdown.classList.add("hidden");

    const origSearchHtml = searchBtn ? searchBtn.innerHTML : "";
    if (searchBtn) {
        searchBtn.disabled = true;
        searchBtn.innerHTML = `
            <svg class="w-3.5 h-3.5 animate-spin" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z"></path>
            </svg>
            <span>Loading...</span>
        `;
    }

    // Fetch Prints
    try {
        const res = await fetch(`/api/scryfall/prints?name=${encodeURIComponent(cardName)}`);
        const data = await safeParseJsonResponse(res);
        if (reqSeq !== printsFetchSeq) return;

        if (!res.ok) {
            if (res.status === 401) {
                showToast("Session expired. Please sign in again.", "error");
            } else {
                showToast(data.error || "Failed to load printing classifications", "error");
            }
            return;
        }

        currentPrintsData = data.prints || [];

        if (currentPrintsData.length === 0) {
            showToast("No prints found for target query", "error");
            return;
        }

        // Populate print selector with 'any' as the default first option!
        const printOptions = currentPrintsData.map(p => `
            <option value="${p.id}">
                ${p.set_name} (${p.set_code.toUpperCase()}) #${p.collector_number} [${p.rarity.toUpperCase()}] - ${p.released_at ? p.released_at.substring(0, 4) : ''}
            </option>
        `).join("");

        printSelect.innerHTML = `
            <option value="any" selected>★ Any Version (Card in General - Lowest Market Price)</option>
            ${printOptions}
        `;

        if (finishSelect) {
            finishSelect.value = "any";
        }

        printContainer.classList.remove("hidden");
        if (submitBtn) {
            submitBtn.disabled = false;
        }

        // Render "Any Version" view by default
        updateSelectedPrintView();

    } catch (err) {
        if (reqSeq !== printsFetchSeq) return;
        console.error("Error loading prints:", err);
        showToast("Failed to load printing classifications", "error");
    } finally {
        if (searchBtn && reqSeq === printsFetchSeq) {
            searchBtn.disabled = false;
            searchBtn.innerHTML = origSearchHtml;
        }
    }
}

function updateSelectedPrintView() {
    const printSelect = document.getElementById("card-print-select");
    const finishSelect = document.getElementById("card-finish-select");
    const imgElem = document.getElementById("card-preview-img");
    const titleElem = document.getElementById("card-preview-title");
    const metaElem = document.getElementById("card-preview-meta");
    const priceElem = document.getElementById("card-preview-price");
    const scopeIndicator = document.getElementById("scope-badge-indicator");

    if (!currentPrintsData || currentPrintsData.length === 0) return;

    const selectedValue = printSelect ? printSelect.value : "any";
    const selectedFinish = finishSelect ? finishSelect.value : "any";

    if (selectedValue === "any") {
        // Any Version Mode
        const canonical = currentPrintsData[0];
        if (scopeIndicator) {
            scopeIndicator.textContent = "[ ★ Any Version (General Card) ]";
            scopeIndicator.className = "text-[10px] font-mono text-[#00CED1] font-bold uppercase tracking-wider";
        }
        if (imgElem) {
            imgElem.src = canonical.image_uri || "";
            imgElem.alt = canonical.name;
        }
        if (titleElem) titleElem.textContent = canonical.name;
        if (metaElem) metaElem.textContent = `All Printings (${currentPrintsData.length} editions) // Surveillance: Any Version`;

        // Enable all finish options
        Array.from(finishSelect.options).forEach(opt => {
            opt.disabled = false;
            if (opt.value === "any") opt.textContent = "Any Finish (Cheapest / In Stock)";
            else if (opt.value === "nonfoil") opt.textContent = "Non-foil";
            else if (opt.value === "foil") opt.textContent = "Foil";
            else if (opt.value === "etched") opt.textContent = "Etched Foil";
        });

        const lowest = getLowestPriceAcrossPrints(currentPrintsData, selectedFinish);
        if (priceElem) {
            priceElem.textContent = lowest !== null ? `TCGPLAYER MARKET TELEMETRY: $${lowest.toFixed(2)} (Lowest Print)` : "TCGPLAYER MARKET TELEMETRY: Market Active";
        }

        updatePriceIntelPresets(lowest);

    } else {
        // Specific Print Mode
        const printObj = currentPrintsData.find(p => p.id === selectedValue);
        if (!printObj) return;

        if (scopeIndicator) {
            scopeIndicator.textContent = `[ 🎯 ${printObj.set_code.toUpperCase()} #${printObj.collector_number} ]`;
            scopeIndicator.className = "text-[10px] font-mono text-[#2DD4BF] font-bold uppercase tracking-wider";
        }

        if (imgElem) {
            imgElem.src = printObj.image_uri || "";
            imgElem.alt = printObj.name;
        }
        if (titleElem) titleElem.textContent = printObj.name;
        if (metaElem) metaElem.textContent = `${printObj.set_name} (${printObj.set_code.toUpperCase()}) #${printObj.collector_number} // ${printObj.rarity.toUpperCase()}`;

        // Update finish dropdown availability for specific print
        const availableFinishes = printObj.finishes || ["nonfoil"];
        Array.from(finishSelect.options).forEach(opt => {
            if (opt.value === "any" || availableFinishes.includes(opt.value)) {
                opt.disabled = false;
                if (opt.value === "any") opt.textContent = "Any Finish (Cheapest / In Stock)";
                else if (opt.value === "nonfoil") opt.textContent = "Non-foil";
                else if (opt.value === "foil") opt.textContent = "Foil";
                else if (opt.value === "etched") opt.textContent = "Etched Foil";
            } else {
                opt.disabled = true;
                opt.textContent = `${opt.value.toUpperCase()} (UNAVAILABLE)`;
            }
        });

        if (finishSelect.value !== "any" && !availableFinishes.includes(finishSelect.value)) {
            finishSelect.value = availableFinishes[0];
        }

        const finishVal = finishSelect.value;
        let estPrice = "N/A";
        let numericPrice = null;
        if (finishVal === "any") {
            const candidates = [printObj.prices.usd, printObj.prices.usd_foil, printObj.prices.usd_etched]
                .map(v => v ? parseFloat(v) : null)
                .filter(v => v !== null && !isNaN(v) && v > 0);
            if (candidates.length > 0) {
                numericPrice = Math.min(...candidates);
                estPrice = `$${numericPrice.toFixed(2)}`;
            }
        } else if (finishVal === "foil" && printObj.prices.usd_foil) {
            estPrice = `$${printObj.prices.usd_foil}`;
            numericPrice = parseFloat(printObj.prices.usd_foil);
        } else if (finishVal === "etched" && printObj.prices.usd_etched) {
            estPrice = `$${printObj.prices.usd_etched}`;
            numericPrice = parseFloat(printObj.prices.usd_etched);
        } else if (printObj.prices.usd) {
            estPrice = `$${printObj.prices.usd}`;
            numericPrice = parseFloat(printObj.prices.usd);
        }

        if (priceElem) priceElem.textContent = `TCGPLAYER MARKET TELEMETRY: ${estPrice}`;
        updatePriceIntelPresets(numericPrice);
    }
}

// =========================================================================
// Add Card Submit Action
// =========================================================================
async function submitAddCard() {
    if (isSubmittingAddCard) return;

    const printSelect = document.getElementById("card-print-select");
    const finishSelect = document.getElementById("card-finish-select");
    const targetPriceInput = document.getElementById("card-target-price-input");
    const notifyMMCheckbox = document.getElementById("card-notify-mm-input");
    const notifyCKCheckbox = document.getElementById("card-notify-ck-input");
    const notifySCGCheckbox = document.getElementById("card-notify-scg-input");
    const notifyCSICheckbox = document.getElementById("card-notify-csi-input");
    const notifyGSGCheckbox = document.getElementById("card-notify-gsg-input");
    const notifyTOFCheckbox = document.getElementById("card-notify-tof-input");
    const notifyMPCheckbox = document.getElementById("card-notify-mp-input");
    const tagInput = document.getElementById("card-tag-input");
    const submitBtn = document.getElementById("btn-submit-add-card");

    if (!currentPrintsData || currentPrintsData.length === 0) {
        showToast("Search and select a card first.", "error");
        return;
    }

    const selectedValue = printSelect ? printSelect.value : "any";
    const tagValue = (tagInput ? tagInput.value : "").trim() || null;
    let payload = {};

    if (selectedValue === "any") {
        const canonical = currentPrintsData[0];
        payload = {
            name: canonical.name,
            is_any_version: true,
            scryfall_id: canonical.id,
            set_code: null,
            collector_number: null,
            image_uri: canonical.image_uri,
            finish: finishSelect ? finishSelect.value : "any",
            target_price: targetPriceInput && targetPriceInput.value ? parseFloat(targetPriceInput.value) : null,
            notify_mm_stock: notifyMMCheckbox ? notifyMMCheckbox.checked : true,
            notify_ck_stock: notifyCKCheckbox ? notifyCKCheckbox.checked : true,
            notify_scg_stock: notifySCGCheckbox ? notifySCGCheckbox.checked : true,
            notify_csi_stock: notifyCSICheckbox ? notifyCSICheckbox.checked : true,
            notify_gsg_stock: notifyGSGCheckbox ? notifyGSGCheckbox.checked : true,
            notify_tof_stock: notifyTOFCheckbox ? notifyTOFCheckbox.checked : true,
            notify_mp_stock: notifyMPCheckbox ? notifyMPCheckbox.checked : true,
            tag: tagValue,
        };
    } else {
        const printObj = currentPrintsData.find(p => p.id === selectedValue);
        if (!printObj) {
            showToast("Select a valid target printing.", "error");
            return;
        }
        payload = {
            name: printObj.name,
            is_any_version: false,
            scryfall_id: printObj.id,
            set_code: printObj.set_code,
            collector_number: printObj.collector_number,
            image_uri: printObj.image_uri,
            finish: finishSelect ? finishSelect.value : "any",
            target_price: targetPriceInput && targetPriceInput.value ? parseFloat(targetPriceInput.value) : null,
            notify_mm_stock: notifyMMCheckbox ? notifyMMCheckbox.checked : true,
            notify_ck_stock: notifyCKCheckbox ? notifyCKCheckbox.checked : true,
            notify_scg_stock: notifySCGCheckbox ? notifySCGCheckbox.checked : true,
            notify_csi_stock: notifyCSICheckbox ? notifyCSICheckbox.checked : true,
            notify_gsg_stock: notifyGSGCheckbox ? notifyGSGCheckbox.checked : true,
            notify_tof_stock: notifyTOFCheckbox ? notifyTOFCheckbox.checked : true,
            notify_mp_stock: notifyMPCheckbox ? notifyMPCheckbox.checked : true,
            tag: tagValue,
        };
    }

    isSubmittingAddCard = true;
    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.innerHTML = `
            <svg class="w-3.5 h-3.5 animate-spin inline mr-1.5" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z"></path>
            </svg>
            <span>Scanning Telemetry...</span>
        `;
    }

    try {
        const res = await fetch("/api/watchlist/add", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });

        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || `Target acquired: ${payload.name}`, "success");
            closeAddCardModal();
            if (!window.location.pathname.includes("/buylist")) {
                setTimeout(() => window.location.reload(), 500);
            }
        } else {
            if (res.status === 409) {
                showToast(data.error || "This card is already on your watchlist.", "info");
            } else {
                showToast(data.error || "Failed to register target", "error");
            }
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.innerHTML = "Add to Watchlist";
            }
        }
    } catch (err) {
        console.error("Add card error:", err);
        showToast("Communication failure adding target. Please refresh to verify if it was added.", "error");
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = "Add to Watchlist";
        }
    } finally {
        isSubmittingAddCard = false;
    }
}

// =========================================================================
// Bulk Add Submit Action
// =========================================================================
async function submitBulkAdd() {
    const textarea = document.getElementById("bulk-cards-input");
    const finishSelect = document.getElementById("bulk-finish-select");
    const strategySelect = document.getElementById("bulk-target-strategy-select");
    const customTargetInput = document.getElementById("bulk-custom-target-input");
    const notifyMMCheckbox = document.getElementById("bulk-notify-mm-input");
    const notifyCKCheckbox = document.getElementById("bulk-notify-ck-input");
    const notifySCGCheckbox = document.getElementById("bulk-notify-scg-input");
    const notifyCSICheckbox = document.getElementById("bulk-notify-csi-input");
    const notifyGSGCheckbox = document.getElementById("bulk-notify-gsg-input");
    const notifyTOFCheckbox = document.getElementById("bulk-notify-tof-input");
    const notifyMPCheckbox = document.getElementById("bulk-notify-mp-input");
    const tagInput = document.getElementById("bulk-tag-input");
    const submitBtn = document.getElementById("btn-submit-bulk-add");
    const progressBox = document.getElementById("bulk-progress-box");
    const progressText = document.getElementById("bulk-progress-text");
    const progressDetail = document.getElementById("bulk-progress-detail");

    const rawText = textarea ? textarea.value : "";
    const cardNames = parseCardNamesFromText(rawText);

    if (cardNames.length === 0) {
        showToast("Enter at least one card name separated by semicolons (;).", "error");
        if (textarea) textarea.focus();
        return;
    }

    const payload = {
        card_names: cardNames,
        finish: finishSelect ? finishSelect.value : "nonfoil",
        target_strategy: strategySelect ? strategySelect.value : "none",
        target_price: (strategySelect && strategySelect.value === "custom" && customTargetInput?.value) ? parseFloat(customTargetInput.value) : null,
        notify_mm_stock: notifyMMCheckbox ? notifyMMCheckbox.checked : true,
        notify_ck_stock: notifyCKCheckbox ? notifyCKCheckbox.checked : true,
        notify_scg_stock: notifySCGCheckbox ? notifySCGCheckbox.checked : true,
        notify_csi_stock: notifyCSICheckbox ? notifyCSICheckbox.checked : true,
        notify_gsg_stock: notifyGSGCheckbox ? notifyGSGCheckbox.checked : true,
        notify_tof_stock: notifyTOFCheckbox ? notifyTOFCheckbox.checked : true,
        notify_mp_stock: notifyMPCheckbox ? notifyMPCheckbox.checked : true,
        tag: (tagInput ? tagInput.value : "").trim() || null,
    };

    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.innerHTML = `
            <svg class="w-3.5 h-3.5 animate-spin mr-1.5" fill="none" viewBox="0 0 24 24">
                <circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle>
                <path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8v8H4z"></path>
            </svg>
            <span>Processing Batch (${cardNames.length})...</span>
        `;
    }

    if (progressBox) progressBox.classList.remove("hidden");
    if (progressText) progressText.textContent = `Acquiring ${cardNames.length} Targets via Scryfall Collection...`;
    if (progressDetail) progressDetail.textContent = "Connecting to market telemetry & running real-time vendor price surveillance...";

    try {
        const res = await fetch("/api/watchlist/bulk-add", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });

        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            const added = data.added_count || 0;
            const skipped = data.skipped_count || 0;
            const failed = data.failed_count || 0;

            let toastType = "success";
            if (added === 0 && failed > 0) toastType = "error";
            else if (failed > 0 || skipped > 0) toastType = "info";

            showToast(data.message || `Successfully added ${added} targets!`, toastType);

            if (added > 0) {
                setTimeout(() => window.location.reload(), 900);
            } else {
                if (submitBtn) {
                    submitBtn.disabled = false;
                    submitBtn.innerHTML = "<span>Register Targets</span>";
                }
                if (progressBox) progressBox.classList.add("hidden");
            }
        } else {
            showToast(data.error || "Failed to process bulk acquisition.", "error");
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.innerHTML = "<span>Register Targets</span>";
            }
            if (progressBox) progressBox.classList.add("hidden");
        }
    } catch (err) {
        console.error("Bulk add error:", err);
        showToast("Communication failure during bulk acquisition.", "error");
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = "<span>Register Targets</span>";
        }
        if (progressBox) progressBox.classList.add("hidden");
    }
}

// =========================================================================
// TCGplayer Order Import & Gmail Preview Modal
// =========================================================================
let currentTcgFetchedGmailOrders = [];
let selectedGmailPreviewIndices = new Set();
let currentTcgModalMode = "gmail";

function openTcgPurchaseModal(initialMode = "gmail") {
    if (initialMode === "tracker") {
        if (window.location.pathname === "/orders") {
            if (typeof window.refreshOrdersPage === "function") window.refreshOrdersPage();
            return;
        }
        window.location.href = "/orders";
        return;
    }

    const modal = document.getElementById("modal-tcgplayer-purchase");
    if (modal) {
        modal.classList.remove("hidden");
        lockBody();
        const mappedMode = initialMode === "paste" ? "paste" : "gmail";
        switchTcgModalMode(mappedMode);
        loadTcgGmailSettingsStatus();
        loadTrackedTcgOrders(true);
        const textarea = document.getElementById("tcg-purchase-input");
        if (textarea && mappedMode === "paste") {
            if (window.matchMedia("(min-width: 768px)").matches) {
                textarea.focus();
            }
            onTcgInputChange();
        }
    }
}

function closeTcgPurchaseModal() {
    const modal = document.getElementById("modal-tcgplayer-purchase");
    if (modal) {
        modal.classList.add("hidden");
        unlockBody();
        const progressBox = document.getElementById("tcg-progress-box");
        if (progressBox) progressBox.classList.add("hidden");
        const resultsContainer = document.getElementById("tcg-results-container");
        if (resultsContainer) resultsContainer.classList.add("hidden");
        const viewTrackerBtn = document.getElementById("btn-tcg-view-tracker");
        if (viewTrackerBtn) viewTrackerBtn.classList.add("hidden");
    }
}

function switchTcgModalMode(mode) {
    currentTcgModalMode = mode === "paste" ? "paste" : "gmail";
    const gmailView = document.getElementById("tcg-mode-gmail-view");
    const pasteView = document.getElementById("tcg-mode-paste-view");
    const btnGmail = document.getElementById("btn-tcg-mode-gmail");
    const btnPaste = document.getElementById("btn-tcg-mode-paste");
    const commitBtn = document.getElementById("btn-tcg-commit-gmail");

    if (currentTcgModalMode === "paste") {
        if (gmailView) gmailView.classList.add("hidden");
        if (pasteView) pasteView.classList.remove("hidden");
        if (btnGmail) btnGmail.className = "px-2.5 py-1 text-[#94A3B8] hover:text-white font-bold uppercase transition";
        if (btnPaste) btnPaste.className = "px-2.5 py-1 bg-[#00CED1] text-slate-950 font-bold uppercase transition";
        if (commitBtn) commitBtn.classList.add("hidden");
        onTcgInputChange();
    } else {
        if (gmailView) gmailView.classList.remove("hidden");
        if (pasteView) pasteView.classList.add("hidden");
        if (btnGmail) btnGmail.className = "px-2.5 py-1 bg-[#00CED1] text-slate-950 font-bold uppercase transition";
        if (btnPaste) btnPaste.className = "px-2.5 py-1 text-[#94A3B8] hover:text-white font-bold uppercase transition";
        updateGmailCommitButtonCount();
    }
}

async function loadTcgGmailSettingsStatus() {
    const pill = document.getElementById("tcg-gmail-status-pill");
    const emailInput = document.getElementById("tcg-gmail-email-input");
    try {
        const res = await fetch("/api/watchlist/tcgplayer-email/settings");
        if (!res.ok) return;
        const data = await res.json();
        if (emailInput && data.email && !emailInput.value) {
            emailInput.value = data.email;
        }
        if (pill) {
            if (data.configured) {
                pill.textContent = `Connected (${data.email})`;
                pill.className = "ml-2 text-[10px] font-mono px-1.5 py-0.2 bg-[#10B981]/15 border border-[#10B981]/40 text-[#10B981]";
            } else {
                pill.textContent = "Setup Required";
                pill.className = "ml-2 text-[10px] font-mono px-1.5 py-0.2 bg-[#F59E0B]/15 border border-[#F59E0B]/40 text-[#F59E0B]";
            }
        }
    } catch (e) {
        console.debug("Could not check Gmail settings:", e);
    }
}

function toggleTcgGmailSettings() {
    const drawer = document.getElementById("tcg-gmail-setup-drawer");
    if (drawer) {
        drawer.classList.toggle("hidden");
    }
}

async function saveTcgGmailSettings() {
    const emailInput = document.getElementById("tcg-gmail-email-input");
    const pwInput = document.getElementById("tcg-gmail-password-input");
    const email = emailInput ? emailInput.value.trim() : "";
    const appPassword = pwInput ? pwInput.value.trim() : "";

    if (!email || !appPassword) {
        showToast("Enter both your Gmail address and 16-character Google App Password.", "error");
        return;
    }

    try {
        const res = await fetch("/api/watchlist/tcgplayer-email/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ email, app_password: appPassword }),
        });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.error || "Failed to save Gmail settings.", "error");
            return;
        }
        showToast("Gmail IMAP credentials saved!", "success");
        if (pwInput) pwInput.value = "";
        toggleTcgGmailSettings();
        loadTcgGmailSettingsStatus();
    } catch (err) {
        showToast("Network error saving Gmail settings.", "error");
    }
}

function applyWatchlistRemovalsInDom(deletedIds) {
    if (!Array.isArray(deletedIds) || deletedIds.length === 0) return;

    deletedIds.forEach(id => {
        const rowEl = document.getElementById(`card-row-${id}`);
        const compactEl = document.getElementById(`compact-card-${id}`);
        const dealCardEl = document.querySelector(`.deal-card[data-id="${id}"]`);
        [rowEl, compactEl, dealCardEl].forEach(el => {
            if (el) {
                el.style.transition = "opacity 0.25s, transform 0.25s";
                el.style.opacity = "0";
                el.style.transform = "scale(0.96)";
                setTimeout(() => {
                    if (el.parentNode) el.parentNode.removeChild(el);
                }, 260);
            }
        });
    });

    const counterEl = document.getElementById("header-assets-counter");
    if (counterEl) {
        const m = counterEl.textContent.match(/\d+/);
        if (m) {
            const nextCount = Math.max(0, parseInt(m[0], 10) - deletedIds.length);
            counterEl.textContent = `[ ${nextCount} ASSETS ]`;
        }
    }
}

async function scanTcgOrdersFromGmail() {
    const btn = document.getElementById("btn-tcg-fetch-gmail");
    const daysSelect = document.getElementById("tcg-gmail-days-select");
    const progressBox = document.getElementById("tcg-progress-box");
    const progressText = document.getElementById("tcg-progress-text");
    const resultsContainer = document.getElementById("tcg-results-container");
    const previewBox = document.getElementById("tcg-gmail-preview-box");
    const telemetryBox = document.getElementById("tcg-gmail-telemetry");
    const daysBack = daysSelect ? parseInt(daysSelect.value, 10) || 7 : 7;

    if (btn) btn.disabled = true;
    if (progressBox) progressBox.classList.remove("hidden");
    if (progressText) progressText.textContent = `Scanning Gmail (last ${daysBack} days) & deduplicating packages...`;
    if (resultsContainer) resultsContainer.classList.add("hidden");
    if (previewBox) previewBox.classList.add("hidden");
    if (telemetryBox) telemetryBox.classList.add("hidden");

    try {
        const res = await fetch("/api/watchlist/tcgplayer-email/fetch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                days_back: daysBack,
                auto_import: false,
            }),
        });
        const data = await res.json();
        if (btn) btn.disabled = false;
        if (progressBox) progressBox.classList.add("hidden");

        if (!res.ok) {
            if (data.needs_setup) {
                const drawer = document.getElementById("tcg-gmail-setup-drawer");
                if (drawer) drawer.classList.remove("hidden");
            }
            showToast(data.error || "Failed to scan TCGplayer emails.", "error");
            return;
        }

        currentTcgFetchedGmailOrders = data.orders || [];
        selectedGmailPreviewIndices = new Set();
        currentTcgFetchedGmailOrders.forEach((o, idx) => {
            if (o.sync_action !== "already_tracked") {
                selectedGmailPreviewIndices.add(idx);
            }
        });

        renderGmailScanTelemetry(data);
        renderGmailPreviewChecklist(currentTcgFetchedGmailOrders);
        updateGmailCommitButtonCount();

        if (currentTcgFetchedGmailOrders.length === 0) {
            showToast(`No TCGplayer order emails found in the last ${daysBack} days.`, "info");
        } else {
            const actionable = (data.new_orders_count || 0) + (data.shipping_updates_count || 0);
            showToast(
                actionable > 0
                    ? `Found ${actionable} new/updated package(s). Review and click Import Selected.`
                    : `All ${currentTcgFetchedGmailOrders.length} scanned package(s) are already tracked.`,
                "info"
            );
        }
    } catch (err) {
        if (btn) btn.disabled = false;
        if (progressBox) progressBox.classList.add("hidden");
        showToast("Communication error while scanning Gmail orders.", "error");
    }
}

// Keep alias for backwards compatibility
const fetchTcgOrdersFromGmail = scanTcgOrdersFromGmail;

function renderGmailScanTelemetry(data) {
    const telemetryBox = document.getElementById("tcg-gmail-telemetry");
    if (!telemetryBox) return;
    const tel = data.scan_telemetry || {};
    const scanned = tel.emails_scanned ?? 0;
    const skipped = tel.emails_skipped_non_order ?? 0;
    const newCnt = data.new_orders_count ?? 0;
    const updCnt = data.shipping_updates_count ?? 0;
    const trkCnt = data.already_tracked_count ?? 0;

    telemetryBox.innerHTML = `
        <div class="flex items-center space-x-2 flex-wrap gap-y-1">
            <span>Scanned <strong class="text-white">${scanned}</strong> email(s)</span>
            <span class="text-[#64748B]">•</span>
            <span>Skipped <strong class="text-[#94A3B8]">${skipped}</strong> promo/non-order</span>
        </div>
        <div class="flex items-center space-x-2 flex-wrap gap-y-1">
            <span class="px-1.5 py-0.2 bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/40 font-bold">${newCnt} New</span>
            <span class="px-1.5 py-0.2 bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/40 font-bold">${updCnt} Shipping Updates</span>
            <span class="px-1.5 py-0.2 bg-[#1B2230] text-[#94A3B8] border border-[#263245]">${trkCnt} Already Tracked</span>
        </div>
    `;
    telemetryBox.classList.remove("hidden");
}

function toggleGmailPreviewPackage(idx, checked) {
    if (checked) {
        selectedGmailPreviewIndices.add(idx);
    } else {
        selectedGmailPreviewIndices.delete(idx);
    }
    updateGmailCommitButtonCount();
}

function updateGmailCommitButtonCount() {
    const commitBtn = document.getElementById("btn-tcg-commit-gmail");
    if (!commitBtn) return;
    if (currentTcgModalMode !== "gmail" || currentTcgFetchedGmailOrders.length === 0) {
        commitBtn.classList.add("hidden");
        return;
    }
    commitBtn.classList.remove("hidden");
    const count = selectedGmailPreviewIndices.size;
    commitBtn.textContent = `✓ Import Selected (${count})`;
    commitBtn.disabled = count === 0;
}

function renderGmailPreviewPackageRow(o, idx, isMuted = false) {
    const checked = selectedGmailPreviewIndices.has(idx);
    const sellerName = o.seller_summary || "TCGplayer Marketplace";
    const action = o.sync_action || "new";

    let actionBadge = `<span class="text-[9px] px-1.5 py-0.2 bg-[#10B981]/20 text-[#10B981] border border-[#10B981]/40 uppercase font-bold">NEW</span>`;
    if (action === "shipping_update") {
        actionBadge = `<span class="text-[9px] px-1.5 py-0.2 bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/40 uppercase font-bold">🚚 SHIPPING UPDATE</span>`;
    } else if (action === "shipping_split") {
        actionBadge = `<span class="text-[9px] px-1.5 py-0.2 bg-[#A855F7]/20 text-[#C084FC] border border-[#A855F7]/40 uppercase font-bold">✂️ SHIPPED SPLIT</span>`;
    } else if (action === "already_tracked") {
        actionBadge = `<span class="text-[9px] px-1.5 py-0.2 bg-[#1B2230] text-[#94A3B8] border border-[#263245] uppercase font-bold">TRACKED (${escapeHtml(o.tracked_status || "ordered")})</span>`;
    }

    const updateNote = o.update_summary
        ? `<div class="text-[10px] text-[#00CED1] mt-0.5">${escapeHtml(o.update_summary)} (0 duplicate cards)</div>`
        : "";

    const wlMatches = o.watchlist_matches || [];
    const wlHtml = wlMatches.length > 0 && action !== "already_tracked"
        ? `<div class="text-[10px] text-[#FF3358] mt-0.5">Will remove from Watchlist: ${wlMatches.map(n => escapeHtml(n)).join(", ")}</div>`
        : "";

    const cardsPreview = (o.items || []).slice(0, 6).map(c =>
        `<span class="inline-block mr-2">${c.quantity || 1}x ${escapeHtml(c.card_name || c.raw_name)}</span>`
    ).join("") + ((o.items || []).length > 6 ? `<span>+${(o.items || []).length - 6} more</span>` : "");

    return `
        <label class="flex items-start justify-between gap-2 p-2.5 bg-[#10141D] border ${isMuted ? "border-[#263245] opacity-70" : "border-[#263245] hover:border-[#00CED1]/50"} text-xs font-mono cursor-pointer transition">
            <div class="flex items-start space-x-2.5 min-w-0">
                <input type="checkbox" ${checked ? "checked" : ""} onchange="toggleGmailPreviewPackage(${idx}, this.checked)"
                    class="w-4 h-4 mt-0.5 text-[#00CED1] bg-[#1B2230] border-[#263245] flex-shrink-0">
                <div class="min-w-0">
                    <div class="flex items-center space-x-1.5 flex-wrap gap-y-1">
                        ${actionBadge}
                        <span class="text-white font-bold">🏪 ${escapeHtml(sellerName)}</span>
                        <span class="text-[10px] text-[#94A3B8] bg-[#1B2230] border border-[#263245] px-1.5 py-0.2">#${escapeHtml(o.order_number)}</span>
                        <span class="text-[10px] text-[#94A3B8]">${escapeHtml(o.order_date_str || "")}</span>
                    </div>
                    ${updateNote}
                    ${wlHtml}
                    <div class="text-[10px] text-[#64748B] mt-1 truncate">${cardsPreview}</div>
                </div>
            </div>
            <span class="text-[#00CED1] font-bold flex-shrink-0 text-[11px]">${o.total_quantity} card${o.total_quantity === 1 ? "" : "s"}</span>
        </label>
    `;
}

function renderGmailPreviewChecklist(orders) {
    const box = document.getElementById("tcg-gmail-preview-box");
    const list = document.getElementById("tcg-gmail-preview-list");
    if (!box || !list) return;

    if (!orders || orders.length === 0) {
        box.classList.add("hidden");
        return;
    }

    const newRows = [];
    const updateRows = [];
    const trackedRows = [];

    orders.forEach((o, idx) => {
        if (o.sync_action === "already_tracked") trackedRows.push({ o, idx });
        else if (o.sync_action === "shipping_update" || o.sync_action === "shipping_split") updateRows.push({ o, idx });
        else newRows.push({ o, idx });
    });

    let html = "";
    if (newRows.length > 0) {
        html += `<div class="space-y-1.5">
            <div class="text-[10px] font-mono font-bold text-[#10B981] uppercase tracking-wider">New Packages (${newRows.length})</div>
            ${newRows.map(x => renderGmailPreviewPackageRow(x.o, x.idx, false)).join("")}
        </div>`;
    }
    if (updateRows.length > 0) {
        html += `<div class="space-y-1.5">
            <div class="text-[10px] font-mono font-bold text-[#00CED1] uppercase tracking-wider">Shipping &amp; Tracking Updates (${updateRows.length})</div>
            ${updateRows.map(x => renderGmailPreviewPackageRow(x.o, x.idx, false)).join("")}
        </div>`;
    }
    if (trackedRows.length > 0) {
        html += `<details class="bg-[#10141D] border border-[#263245] p-2">
            <summary class="text-[11px] font-mono text-[#94A3B8] cursor-pointer select-none font-bold uppercase">
                Already Tracked (${trackedRows.length}) — skipped by default
            </summary>
            <div class="space-y-1.5 mt-2">
                ${trackedRows.map(x => renderGmailPreviewPackageRow(x.o, x.idx, true)).join("")}
            </div>
        </details>`;
    }

    list.innerHTML = html;
    box.classList.remove("hidden");
}

async function commitSelectedGmailOrders() {
    const selectedPackages = Array.from(selectedGmailPreviewIndices)
        .map(idx => currentTcgFetchedGmailOrders[idx])
        .filter(Boolean);

    if (selectedPackages.length === 0) {
        showToast("Select at least one package to import.", "error");
        return;
    }

    const commitBtn = document.getElementById("btn-tcg-commit-gmail");
    const progressBox = document.getElementById("tcg-progress-box");
    const progressText = document.getElementById("tcg-progress-text");
    const addInventory = document.getElementById("tcg-add-inventory-check")?.checked ?? true;
    const invMode = document.getElementById("tcg-inventory-mode-select")?.value || "ordered";
    const targetBinder = document.getElementById("tcg-target-binder-input")?.value?.trim() || "Acquired";

    if (commitBtn) commitBtn.disabled = true;
    if (progressBox) progressBox.classList.remove("hidden");
    if (progressText) progressText.textContent = `Committing ${selectedPackages.length} selected package(s)...`;

    try {
        const res = await fetch("/api/orders/tcgplayer/commit-gmail", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                packages: selectedPackages,
                add_to_inventory: addInventory,
                inventory_mode: invMode,
                target_binder_name: targetBinder,
                auto_remove_watchlist: true,
            }),
        });
        const data = await safeParseJsonResponse(res);
        if (progressBox) progressBox.classList.add("hidden");
        if (commitBtn) commitBtn.disabled = false;

        if (!res.ok) {
            showToast(data.error || "Failed importing selected Gmail packages.", "error");
            return;
        }

        if (data.deleted_ids && data.deleted_ids.length > 0) {
            applyWatchlistRemovalsInDom(data.deleted_ids);
        }

        // Mark committed packages as already_tracked in current preview state
        selectedGmailPreviewIndices.forEach(idx => {
            if (currentTcgFetchedGmailOrders[idx]) {
                currentTcgFetchedGmailOrders[idx].sync_action = "already_tracked";
                currentTcgFetchedGmailOrders[idx].already_tracked = true;
                currentTcgFetchedGmailOrders[idx].tracked_status = invMode === "completed" ? "completed" : "ordered";
            }
        });
        selectedGmailPreviewIndices.clear();
        renderGmailPreviewChecklist(currentTcgFetchedGmailOrders);
        updateGmailCommitButtonCount();

        renderTcgImportSummary(data);
        await loadTrackedTcgOrders(true);
        if (typeof window.refreshOrdersPage === "function") window.refreshOrdersPage();
        if (typeof loadCardsPage === "function") loadCardsPage(1);
        if (typeof loadInventoryActiveOrdersBanner === "function") loadInventoryActiveOrdersBanner();

        showToast(data.message || "Gmail orders imported!", "success");
    } catch (err) {
        if (progressBox) progressBox.classList.add("hidden");
        if (commitBtn) commitBtn.disabled = false;
        showToast("Network error committing Gmail packages.", "error");
    }
}

function onTcgInputChange() {
    const textarea = document.getElementById("tcg-purchase-input");
    const badge = document.getElementById("tcg-counter-badge");
    if (!textarea || !badge) return;

    const val = textarea.value.trim();
    if (!val) {
        badge.textContent = "[ Ready ]";
        badge.className = "text-[11px] font-mono text-[#94A3B8] font-bold bg-[#10141D] px-2 py-0.5 border border-[#263245]";
        return;
    }
    const lines = val.split(/\r?\n/).filter(l => {
        const s = l.trim().toLowerCase();
        return s && !s.startsWith("qty") && !s.startsWith("order #") && !s.startsWith("===");
    });
    const count = lines.length;
    badge.textContent = `[ ${count} Line${count === 1 ? "" : "s"} ]`;
    badge.className = "text-[11px] font-mono text-[#00CED1] font-bold bg-[#10141D] px-2 py-0.5 border border-[#00CED1]/40";
}

const debouncedOnTcgInputChange = appDebounce(onTcgInputChange, 150);

async function importTcgPurchaseOrder() {
    const textarea = document.getElementById("tcg-purchase-input");
    const text = textarea ? textarea.value.trim() : "";
    if (!text) {
        showToast("Paste a TCGplayer purchase manifest first.", "error");
        return;
    }

    const importBtn = document.getElementById("btn-tcg-import");
    const progressBox = document.getElementById("tcg-progress-box");
    const progressText = document.getElementById("tcg-progress-text");
    const resultsContainer = document.getElementById("tcg-results-container");
    const addInventory = document.getElementById("tcg-add-inventory-check")?.checked ?? true;
    const invMode = document.getElementById("tcg-inventory-mode-select")?.value || "ordered";
    const targetBinder = document.getElementById("tcg-target-binder-input")?.value?.trim() || "Acquired";

    if (importBtn) importBtn.disabled = true;
    if (progressBox) progressBox.classList.remove("hidden");
    if (progressText) progressText.textContent = "Importing order & removing matched cards from watchlist...";
    if (resultsContainer) resultsContainer.classList.add("hidden");

    try {
        const res = await fetch("/api/orders/tcgplayer/import", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                raw_text: text,
                add_to_inventory: addInventory,
                track_order: addInventory,
                inventory_mode: invMode,
                target_binder_name: targetBinder,
                order_metadata: { source: "manual_paste" },
            }),
        });
        const data = await safeParseJsonResponse(res);

        if (progressBox) progressBox.classList.add("hidden");
        if (importBtn) importBtn.disabled = false;

        if (!res.ok) {
            showToast(data.error || "Failed to import TCGplayer order.", "error");
            return;
        }

        if (data.deleted_ids && data.deleted_ids.length > 0) {
            applyWatchlistRemovalsInDom(data.deleted_ids);
        }

        renderTcgImportSummary(data);
        await loadTrackedTcgOrders(true);
        if (typeof window.refreshOrdersPage === "function") window.refreshOrdersPage();
        if (typeof loadCardsPage === "function") loadCardsPage(1);
        if (typeof loadInventoryActiveOrdersBanner === "function") loadInventoryActiveOrdersBanner();

        showToast(data.message || "Order imported and watchlist reconciled.", "success");
    } catch (err) {
        console.error("TCGplayer import error:", err);
        showToast("Communication failure during order import.", "error");
        if (progressBox) progressBox.classList.add("hidden");
        if (importBtn) importBtn.disabled = false;
    }
}

function renderTcgImportSummary(data) {
    const resultsContainer = document.getElementById("tcg-results-container");
    const summaryBanner = document.getElementById("tcg-import-summary-banner");
    const ordersContainer = document.getElementById("tcg-subview-orders");
    const viewTrackerBtn = document.getElementById("btn-tcg-view-tracker");
    if (!resultsContainer || !summaryBanner) return;

    const deletedNames = data.deleted_names || [];
    const deletedCount = data.deleted_count ?? deletedNames.length;
    const invAdded = data.inventory_added_count || 0;
    const binderName = data.binder_name || "Ordered";
    const orderGroups = data.order_groups || [];

    const removedChips = deletedNames.length > 0
        ? `<div class="flex flex-wrap gap-1.5 pt-1">
                ${deletedNames.map(n => `<span class="px-2 py-0.5 bg-[#DC143C]/15 text-[#FF3358] border border-[#DC143C]/40 text-[10px] font-bold">✕ ${escapeHtml(n)}</span>`).join("")}
           </div>`
        : `<div class="text-[11px] text-[#94A3B8]">No matching cards were found on your active watchlist.</div>`;

    summaryBanner.innerHTML = `
        <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 border-b border-[#263245] pb-2">
            <div class="flex items-center space-x-2">
                <span class="w-2 h-2 rounded-full bg-[#10B981] inline-block"></span>
                <span class="font-bold text-white uppercase">Sync Complete</span>
            </div>
            <div class="flex items-center space-x-2 flex-wrap gap-y-1 text-[11px]">
                <span class="px-2 py-0.5 bg-[#DC143C]/20 text-[#FF3358] border border-[#DC143C]/40 font-bold">${deletedCount} Removed from Watchlist</span>
                <span class="px-2 py-0.5 bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/40 font-bold">${invAdded} Logged to "${escapeHtml(binderName)}"</span>
            </div>
        </div>
        ${removedChips}
    `;

    if (ordersContainer) {
        if (orderGroups.length === 0) {
            ordersContainer.innerHTML = "";
        } else {
            ordersContainer.innerHTML = orderGroups.map((pkg, idx) => {
                const ordLabel = pkg.order_number ? `#${escapeHtml(pkg.order_number)}` : `Package #${idx + 1}`;
                const sellerLabel = pkg.seller || "TCGplayer Marketplace";
                const dateLabel = pkg.order_date ? `<span class="text-[10px] text-[#94A3B8]">${escapeHtml(pkg.order_date)}</span>` : "";
                const pkgCardsHtml = (pkg.cards || []).map(c => `
                    <div class="p-1.5 bg-[#1B2230] border border-[#263245] flex items-center justify-between gap-2 text-xs font-mono">
                        <div class="flex items-center space-x-1.5 flex-wrap">
                            <span class="text-[#10B981] font-bold">${c.quantity || 1}x</span>
                            <span class="text-white font-bold">${escapeHtml(c.card_name || c.raw_name)}</span>
                            <span class="text-[10px] text-[#94A3B8]">${escapeHtml(c.set_name || "")}${c.condition ? " • " + escapeHtml(c.condition) : ""}</span>
                        </div>
                    </div>
                `).join("");

                return `
                    <div class="bg-[#10141D] border border-[#00CED1]/40 p-3 space-y-2">
                        <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-1.5 border-b border-[#263245] pb-2 font-mono">
                            <div class="flex items-center space-x-2 flex-wrap gap-y-1">
                                <span class="text-xs font-bold text-white bg-[#1B2230] border border-[#263245] px-2 py-0.5">${ordLabel}</span>
                                <span class="text-xs font-bold text-[#00CED1] bg-[#00CED1]/15 border border-[#00CED1]/40 px-2 py-0.5">🏪 ${escapeHtml(sellerLabel)}</span>
                                ${dateLabel}
                            </div>
                            <span class="px-2 py-0.5 bg-[#1B2230] border border-[#263245] text-white text-[11px] font-bold">
                                ${pkg.total_quantity} Card${pkg.total_quantity === 1 ? "" : "s"}
                            </span>
                        </div>
                        <div class="space-y-1 max-h-36 overflow-y-auto pr-1">
                            ${pkgCardsHtml}
                        </div>
                    </div>
                `;
            }).join("");
        }
    }

    if (viewTrackerBtn) {
        viewTrackerBtn.classList.remove("hidden");
    }
    resultsContainer.classList.remove("hidden");
}

async function loadTrackedTcgOrders(badgeOnly = true) {
    const badge = document.getElementById("tcg-active-orders-badge");
    try {
        const res = await fetch("/api/orders/tcgplayer?status=active");
        if (!res.ok) return;
        const data = await res.json();
        if (badge) {
            badge.textContent = data.active_orders_count || 0;
        }
    } catch (e) {
        console.debug("Failed to load active TCGplayer order badge:", e);
    }
}

// =========================================================================
// Edit Target Price & Alert Settings Submit Action
// =========================================================================
async function submitEditTarget() {
    const itemId = document.getElementById("edit-target-item-id").value;
    const targetPriceVal = document.getElementById("edit-target-price-input").value;
    const mmAlertChecked = document.getElementById("edit-target-mm-alert")?.checked ?? true;
    const ckAlertChecked = document.getElementById("edit-target-ck-alert")?.checked ?? true;
    const scgAlertChecked = document.getElementById("edit-target-scg-alert")?.checked ?? true;
    const csiAlertChecked = document.getElementById("edit-target-csi-alert")?.checked ?? true;
    const gsgAlertChecked = document.getElementById("edit-target-gsg-alert")?.checked ?? true;
    const tofAlertChecked = document.getElementById("edit-target-tof-alert")?.checked ?? true;
    const mpAlertChecked = document.getElementById("edit-target-mp-alert")?.checked ?? true;
    const finishVal = document.getElementById("edit-target-finish-select")?.value || "any";
    const tagInput = document.getElementById("edit-target-tag-input");
    const tagVal = (tagInput ? tagInput.value : "").trim();

    const submitBtn = document.getElementById("btn-edit-target-submit");
    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.innerHTML = `<span>Saving...</span>`;
    }

    try {
        const res = await fetch(`/api/watchlist/update-target/${itemId}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                target_price: targetPriceVal ? parseFloat(targetPriceVal) : null,
                notify_mm_stock: mmAlertChecked,
                notify_ck_stock: ckAlertChecked,
                notify_scg_stock: scgAlertChecked,
                notify_csi_stock: csiAlertChecked,
                notify_gsg_stock: gsgAlertChecked,
                notify_tof_stock: tofAlertChecked,
                notify_mp_stock: mpAlertChecked,
                finish: finishVal,
                tag: tagVal,
            }),
        });

        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast("Target configuration committed.", "success");
            closeEditTargetModal();
            if (data.card) {
                updateCardInRegistryDom(data.card);
            }
        } else {
            showToast(data.error || "Failed to reconfigure threshold", "error");
        }
    } catch (err) {
        console.error("Update target error:", err);
        showToast("Communication error updating target", "error");
    } finally {
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = `<span>Commit</span>`;
        }
    }
}

/**
 * Updates a card's DOM representations across Grid, Compact, and Swipe views,
 * updates telemetry KPIs, and synchronizes tags in real-time without page reload.
 */
function buildSupplyLiquidityBadgeHtml(liq) {
    if (!liq || !liq.label || liq.status === "unknown") return "";
    const tip = escapeHtml(liq.tooltip || "");
    const count = `${liq.in_stock_count}/${liq.tracked_store_count}`;
    if (liq.status === "scarce") {
        return `<span class="bg-[#EF4444]/15 text-[#FCA5A5] border border-[#EF4444]/50 text-[10px] px-2 py-0.5 font-mono uppercase font-bold tracking-wider" title="${tip}">🔥 ${escapeHtml(liq.label)} (${count})</span>`;
    }
    if (liq.status === "limited") {
        return `<span class="bg-[#F59E0B]/15 text-[#FCD34D] border border-[#F59E0B]/50 text-[10px] px-2 py-0.5 font-mono uppercase font-bold tracking-wider" title="${tip}">⚡ ${escapeHtml(liq.label)} (${count})</span>`;
    }
    if (liq.status === "easy") {
        return `<span class="bg-[#10B981]/15 text-[#6EE7B7] border border-[#10B981]/40 text-[10px] px-2 py-0.5 font-mono uppercase font-bold tracking-wider" title="${tip}">✓ ${escapeHtml(liq.label)} (${count})</span>`;
    }
    if (liq.status === "out_of_stock") {
        return `<span class="bg-[#334155]/40 text-[#94A3B8] border border-[#475569]/60 text-[10px] px-2 py-0.5 font-mono uppercase font-bold tracking-wider" title="${tip}">Out (${count})</span>`;
    }
    return "";
}

function updateCardInRegistryDom(card) {
    if (!card || !card.id) return;
    syncCardInJsonCaches(card);
    const cid = card.id;

    const safeName = (card.name || "").replace(/'/g, "\\'");
    const targetArg = card.target_price !== null && card.target_price !== undefined ? card.target_price : "null";
    const safeTag = (card.tag || "").replace(/'/g, "\\'");
    const safeFinish = (card.finish || "any").toLowerCase().trim();
    const editOnclickStr = `openEditTargetModal(${cid}, '${safeName}', ${targetArg}, ${card.notify_mm_stock ? 'true' : 'false'}, ${card.is_any_version ? 'true' : 'false'}, '${safeTag}', '${safeFinish}', ${card.notify_ck_stock ? 'true' : 'false'}, ${card.notify_scg_stock ? 'true' : 'false'}, ${card.notify_csi_stock ? 'true' : 'false'}, ${card.notify_gsg_stock ? 'true' : 'false'}, ${card.notify_tof_stock ? 'true' : 'false'}, ${card.notify_mp_stock ? 'true' : 'false'})`;

    // 1. GRID VIEW UPDATES
    const gridRow = document.getElementById(`card-row-${cid}`);
    if (gridRow) {
        gridRow.dataset.tag = (card.tag || "").toLowerCase().trim();
        gridRow.dataset.cardFinish = safeFinish;
        gridRow.dataset.isDeal = card.is_deal ? "true" : "false";
        gridRow.dataset.mmStock = card.mm_in_stock ? "true" : "false";
        gridRow.dataset.ckStock = card.ck_in_stock ? "true" : "false";
        gridRow.dataset.scgStock = card.scg_in_stock ? "true" : "false";
        gridRow.dataset.csiStock = card.csi_in_stock ? "true" : "false";
        gridRow.dataset.gsgStock = card.gsg_in_stock ? "true" : "false";
        gridRow.dataset.tofStock = card.tof_in_stock ? "true" : "false";
        gridRow.dataset.mpStock = card.mp_in_stock ? "true" : "false";
        if (card.supply_liquidity && card.supply_liquidity.status) {
            gridRow.dataset.supplyStatus = card.supply_liquidity.status;
            const gridSupplyBadge = document.getElementById(`card-supply-badge-${cid}`);
            if (gridSupplyBadge) {
                gridSupplyBadge.innerHTML = buildSupplyLiquidityBadgeHtml(card.supply_liquidity);
            }
        }
        if (card.in_binder !== undefined) {
            gridRow.dataset.inBinder = card.in_binder ? "true" : "false";
            gridRow.dataset.binderCount = card.binder_count || 0;
        }

        // Update binder badge
        const gridBinderWrapper = document.getElementById(`card-binder-wrapper-${cid}`);
        if (gridBinderWrapper && card.in_binder !== undefined) {
            if (card.in_binder) {
                const bNames = card.binder_names && card.binder_names.length ? `: ${card.binder_names.join(', ')}` : '';
                const qtyLabel = card.binder_count === 1 ? 'copy' : 'copies';
                gridBinderWrapper.innerHTML = `<a href="/inventory?q=${encodeURIComponent(card.name)}" 
                    class="bg-[#10B981]/20 hover:bg-[#10B981]/35 text-[#10B981] hover:text-white border border-[#10B981]/50 text-[10px] px-2 py-0.5 font-mono uppercase font-bold tracking-wider transition flex items-center space-x-1"
                    title="Owned in Collection / Binder${bNames} (${card.binder_count} ${qtyLabel}). Click to inspect in Binder.">
                    <span>💼</span>
                    <span>IN BINDER (${card.binder_count})</span>
                </a>`;
            } else {
                gridBinderWrapper.innerHTML = '';
            }
        }

        // Update finish badge if present
        const finishBadge = gridRow.querySelector("[data-card-finish-badge]") || gridRow.querySelector(".font-mono.uppercase.font-semibold");
        if (finishBadge) {
            finishBadge.textContent = safeFinish.toUpperCase();
        }

        if (card.is_deal) {
            gridRow.classList.remove("border-[#263245]", "hover:border-[#3D4F6B]");
            gridRow.classList.add("border-[#DC143C]", "bg-[#DC143C]/5");
        } else {
            gridRow.classList.remove("border-[#DC143C]", "bg-[#DC143C]/5");
            gridRow.classList.add("border-[#263245]", "hover:border-[#3D4F6B]");
        }

        // Tag wrapper
        const gridTagWrapper = document.getElementById(`card-tag-wrapper-${cid}`);
        if (gridTagWrapper) {
            if (card.tag) {
                gridTagWrapper.innerHTML = `<button onclick="filterByTag('${safeTag}')" 
                    class="bg-[#9333EA]/20 hover:bg-[#9333EA]/35 text-[#C084FC] hover:text-white border border-[#9333EA]/50 text-[10px] px-2 py-0.5 font-mono uppercase font-bold tracking-wider transition flex items-center space-x-1"
                    title="Filter by tag: ${card.tag}">
                    <span>🏷️ ${card.tag}</span>
                </button>`;
            } else {
                gridTagWrapper.innerHTML = `<button onclick="${editOnclickStr}"
                    class="bg-[#10141D] hover:bg-[#222B3D] text-[#64748B] hover:text-[#C084FC] border border-[#263245] hover:border-[#9333EA]/50 text-[10px] px-1.5 py-0.5 font-mono uppercase transition"
                    title="Assign Tag / Deck">
                    + Tag
                </button>`;
            }
        }

        // Target value
        const gridTargetVal = document.getElementById(`card-target-val-${cid}`);
        if (gridTargetVal) {
            gridTargetVal.innerHTML = card.target_price !== null && card.target_price !== undefined
                ? `$${card.target_price.toFixed(2)}`
                : `<span class="text-[#64748B] italic text-xs font-normal">None</span>`;
        }

        // Lowest live price color
        const gridLowestVal = document.getElementById(`card-lowest-val-${cid}`);
        if (gridLowestVal) {
            if (card.is_deal) {
                gridLowestVal.classList.add("text-[#FF3358]");
                gridLowestVal.classList.remove("text-[#00CED1]");
            } else {
                gridLowestVal.classList.add("text-[#00CED1]");
                gridLowestVal.classList.remove("text-[#FF3358]");
            }
        }

        // Deal banner & proximity bar
        const gridDealBanner = document.getElementById(`card-deal-banner-container-${cid}`);
        if (gridDealBanner) {
            if (card.is_deal) {
                const savingsTxt = card.savings_amount ? card.savings_amount.toFixed(2) : "0.00";
                const percentTxt = card.savings_percent !== undefined ? card.savings_percent : 0;
                gridDealBanner.innerHTML = `<div class="bg-[#DC143C]/20 border border-[#DC143C] text-[#FF3358] text-xs px-3 py-1.5 flex items-center justify-between font-mono font-bold">
                    <span>[!] TARGET ACQUIRED</span>
                    <span>-$${savingsTxt} (${percentTxt}% OFF)</span>
                </div>`;
            } else if (card.target_price && card.lowest_price) {
                const diff = (card.lowest_price - card.target_price).toFixed(2);
                const proxRatio = Math.min(99, Math.max(8, Math.round((card.target_price / card.lowest_price) * 100)));
                const barColor = proxRatio >= 85 ? "bg-[#F59E0B]" : "bg-[#00CED1]/60";
                gridDealBanner.innerHTML = `<div class="bg-[#10141D] text-[#94A3B8] text-xs px-2.5 py-1.5 border border-[#263245] font-mono space-y-1">
                    <div class="flex items-center justify-between text-[11px]">
                        <span class="text-[#64748B] uppercase">Proximity (${proxRatio}%)</span>
                        <span>+$${diff} above threshold</span>
                    </div>
                    <div class="w-full h-1 bg-[#1B2230] overflow-hidden">
                        <div class="h-full ${barColor}" style="width: ${proxRatio}%"></div>
                    </div>
                </div>`;
            } else {
                gridDealBanner.innerHTML = "";
            }
        }

        // Update sort dataset attributes
        gridRow.dataset.target = card.target_price || 0;
        if (card.lowest_price !== undefined && card.lowest_price !== null) {
            gridRow.dataset.price = card.lowest_price;
        }
        gridRow.dataset.savingsPct = card.savings_percent || 0;

        // Edit button onclick
        const gridEditBtn = document.getElementById(`card-edit-btn-${cid}`);
        if (gridEditBtn) gridEditBtn.setAttribute("onclick", editOnclickStr);
    }

    // Also update Deal Card elements if on Deals page
    const dealCard = document.getElementById(`deal-card-${cid}`);
    if (dealCard) {
        dealCard.dataset.tag = (card.tag || "").toLowerCase().trim();
        dealCard.dataset.cardFinish = safeFinish;
        dealCard.dataset.target = card.target_price || 0;
        const finishBadge = dealCard.querySelector("[data-card-finish-badge]");
        if (finishBadge) finishBadge.textContent = safeFinish.toUpperCase();
    }
    ["card-target-price-", "compact-target-price-", "swipe-target-price-"].forEach(prefix => {
        const el = document.getElementById(`${prefix}${cid}`);
        if (el && card.target_price !== null && card.target_price !== undefined) {
            el.textContent = `$${card.target_price.toFixed(2)}`;
        }
    });

    // 2. COMPACT / LIST VIEW UPDATES
    const compactCard = document.getElementById(`compact-card-${cid}`);
    if (compactCard) {
        compactCard.dataset.tag = (card.tag || "").toLowerCase().trim();
        compactCard.dataset.cardFinish = safeFinish;
        compactCard.dataset.isDeal = card.is_deal ? "true" : "false";
        if (card.in_binder !== undefined) {
            compactCard.dataset.inBinder = card.in_binder ? "true" : "false";
            compactCard.dataset.binderCount = card.binder_count || 0;
        }

        // Update binder badge
        const compactBinderWrapper = document.getElementById(`compact-binder-wrapper-${cid}`);
        if (compactBinderWrapper && card.in_binder !== undefined) {
            if (card.in_binder) {
                const bNames = card.binder_names && card.binder_names.length ? `: ${card.binder_names.join(', ')}` : '';
                const qtyLabel = card.binder_count === 1 ? 'copy' : 'copies';
                compactBinderWrapper.innerHTML = `<a href="/inventory?q=${encodeURIComponent(card.name)}" 
                    class="text-[#10B981] hover:text-white bg-[#10B981]/20 hover:bg-[#10B981]/35 border border-[#10B981]/50 px-1.5 py-0.2 uppercase text-[10px] font-bold flex items-center space-x-0.5 transition"
                    title="Owned in Collection / Binder${bNames} (${card.binder_count} ${qtyLabel}). Click to inspect in Binder.">
                    <span>💼</span>
                    <span>IN BINDER (${card.binder_count})</span>
                </a>`;
            } else {
                compactBinderWrapper.innerHTML = '';
            }
        }

        if (card.is_deal) {
            compactCard.classList.add("is-deal");
        } else {
            compactCard.classList.remove("is-deal");
        }

        // Deal badge
        const compactDealBadge = document.getElementById(`compact-deal-badge-${cid}`);
        if (compactDealBadge) {
            if (card.is_deal) {
                compactDealBadge.classList.remove("hidden");
            } else {
                compactDealBadge.classList.add("hidden");
            }
        }

        // Tag wrapper
        const compactTagWrapper = document.getElementById(`compact-tag-wrapper-${cid}`);
        if (compactTagWrapper) {
            if (card.tag) {
                compactTagWrapper.innerHTML = `<span class="text-[#C084FC] bg-[#9333EA]/20 border border-[#9333EA]/40 px-1.5 py-0.2 uppercase text-[10px]">🏷️ ${card.tag}</span>`;
            } else {
                compactTagWrapper.innerHTML = "";
            }
        }

        // Target value
        const compactTargetVal = document.getElementById(`compact-target-val-${cid}`);
        if (compactTargetVal) {
            compactTargetVal.textContent = card.target_price !== null && card.target_price !== undefined
                ? `$${card.target_price.toFixed(2)}`
                : "--";
        }

        // Lowest price color
        const compactLowestVal = document.getElementById(`compact-lowest-val-${cid}`);
        if (compactLowestVal) {
            if (card.is_deal) {
                compactLowestVal.classList.add("text-[#FF3358]");
                compactLowestVal.classList.remove("text-[#00CED1]");
            } else {
                compactLowestVal.classList.add("text-[#00CED1]");
                compactLowestVal.classList.remove("text-[#FF3358]");
            }
        }

        // Edit button
        const compactEditBtn = document.getElementById(`compact-edit-btn-${cid}`);
        if (compactEditBtn) compactEditBtn.setAttribute("onclick", editOnclickStr);
    }

    // 3. SWIPE VIEW UPDATES
    const swipeSlide = document.getElementById(`swipe-card-slide-${cid}`);
    if (swipeSlide) {
        swipeSlide.dataset.tag = (card.tag || "").toLowerCase().trim();
        swipeSlide.dataset.cardFinish = safeFinish;
        swipeSlide.dataset.isDeal = card.is_deal ? "true" : "false";
        if (card.in_binder !== undefined) {
            swipeSlide.dataset.inBinder = card.in_binder ? "true" : "false";
            swipeSlide.dataset.binderCount = card.binder_count || 0;
        }

        // Update binder badge
        const swipeBinderWrapper = document.getElementById(`swipe-binder-wrapper-${cid}`);
        if (swipeBinderWrapper && card.in_binder !== undefined) {
            if (card.in_binder) {
                const bNames = card.binder_names && card.binder_names.length ? `: ${card.binder_names.join(', ')}` : '';
                const qtyLabel = card.binder_count === 1 ? 'copy' : 'copies';
                swipeBinderWrapper.innerHTML = `<a href="/inventory?q=${encodeURIComponent(card.name)}" 
                    class="bg-[#10B981]/20 hover:bg-[#10B981]/35 text-[#10B981] hover:text-white border border-[#10B981]/50 text-xs px-2 py-0.5 font-mono uppercase font-bold flex items-center space-x-1 transition"
                    title="Owned in Collection / Binder${bNames} (${card.binder_count} ${qtyLabel}). Click to inspect in Binder.">
                    <span>💼</span>
                    <span>IN BINDER (${card.binder_count})</span>
                </a>`;
            } else {
                swipeBinderWrapper.innerHTML = '';
            }
        }

        const swipeBox = document.getElementById(`swipe-card-box-${cid}`);
        if (swipeBox) {
            if (card.is_deal) {
                swipeBox.classList.remove("border-[#263245]");
                swipeBox.classList.add("border-[#DC143C]", "bg-[#DC143C]/5");
            } else {
                swipeBox.classList.remove("border-[#DC143C]", "bg-[#DC143C]/5");
                swipeBox.classList.add("border-[#263245]");
            }
        }

        const swipeTagWrapper = document.getElementById(`swipe-tag-wrapper-${cid}`);
        if (swipeTagWrapper) {
            if (card.tag) {
                swipeTagWrapper.innerHTML = `<span class="bg-[#9333EA]/20 text-[#C084FC] border border-[#9333EA]/50 text-xs px-2 py-0.5 font-mono uppercase font-bold">🏷️ ${card.tag}</span>`;
            } else {
                swipeTagWrapper.innerHTML = "";
            }
        }

        const swipeTargetVal = document.getElementById(`swipe-target-val-${cid}`);
        if (swipeTargetVal) {
            swipeTargetVal.textContent = card.target_price !== null && card.target_price !== undefined
                ? `$${card.target_price.toFixed(2)}`
                : "None";
        }

        const swipeLowestVal = document.getElementById(`swipe-lowest-val-${cid}`);
        if (swipeLowestVal) {
            if (card.is_deal) {
                swipeLowestVal.classList.add("text-[#FF3358]");
                swipeLowestVal.classList.remove("text-[#00CED1]");
            } else {
                swipeLowestVal.classList.add("text-[#00CED1]");
                swipeLowestVal.classList.remove("text-[#FF3358]");
            }
        }

        const swipeDealBanner = document.getElementById(`swipe-deal-banner-container-${cid}`);
        if (swipeDealBanner) {
            if (card.is_deal) {
                const savingsTxt = card.savings_amount ? card.savings_amount.toFixed(2) : "0.00";
                const percentTxt = card.savings_percent !== undefined ? card.savings_percent : 0;
                swipeDealBanner.innerHTML = `<div class="mt-3 bg-[#DC143C]/20 border border-[#DC143C] text-[#FF3358] text-xs px-3 py-2 flex items-center justify-between font-mono font-bold">
                    <span>[!] TARGET ACQUIRED</span>
                    <span>-$${savingsTxt} (${percentTxt}% OFF)</span>
                </div>`;
            } else {
                swipeDealBanner.innerHTML = "";
            }
        }

        const swipeEditBtn = document.getElementById(`swipe-edit-btn-${cid}`);
        if (swipeEditBtn) swipeEditBtn.setAttribute("onclick", editOnclickStr);
    }

    // 4. MM & CK ALERT BUTTONS & STATUS
    const mmStatus = document.getElementById(`mm-alert-status-${cid}`);
    if (mmStatus) {
        mmStatus.textContent = card.notify_mm_stock ? "ON" : "OFF";
    }
    const mmBtn = document.getElementById(`mm-alert-btn-${cid}`);
    if (mmBtn) {
        if (card.notify_mm_stock) {
            mmBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#00CED1]/15 text-[#00CED1] border-[#00CED1]/50 hover:bg-[#00CED1]/25";
        } else {
            mmBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    const ckStatus = document.getElementById(`ck-alert-status-${cid}`);
    if (ckStatus) {
        ckStatus.textContent = card.notify_ck_stock ? "ON" : "OFF";
    }
    const ckBtn = document.getElementById(`ck-alert-btn-${cid}`);
    if (ckBtn) {
        if (card.notify_ck_stock) {
            ckBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#8B5CF6]/15 text-[#C4B5FD] border-[#8B5CF6]/50 hover:bg-[#8B5CF6]/25";
        } else {
            ckBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    const scgStatus = document.getElementById(`scg-alert-status-${cid}`);
    if (scgStatus) {
        scgStatus.textContent = card.notify_scg_stock ? "ON" : "OFF";
    }
    const scgBtn = document.getElementById(`scg-alert-btn-${cid}`);
    if (scgBtn) {
        if (card.notify_scg_stock) {
            scgBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#F59E0B]/15 text-[#FCD34D] border-[#F59E0B]/50 hover:bg-[#F59E0B]/25";
        } else {
            scgBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    const csiStatus = document.getElementById(`csi-alert-status-${cid}`);
    if (csiStatus) {
        csiStatus.textContent = card.notify_csi_stock ? "ON" : "OFF";
    }
    const csiBtn = document.getElementById(`csi-alert-btn-${cid}`);
    if (csiBtn) {
        if (card.notify_csi_stock) {
            csiBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#38BDF8]/15 text-[#7DD3FC] border-[#38BDF8]/50 hover:bg-[#38BDF8]/25";
        } else {
            csiBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    const gsgStatus = document.getElementById(`gsg-alert-status-${cid}`);
    if (gsgStatus) {
        gsgStatus.textContent = card.notify_gsg_stock ? "ON" : "OFF";
    }
    const gsgBtn = document.getElementById(`gsg-alert-btn-${cid}`);
    if (gsgBtn) {
        if (card.notify_gsg_stock) {
            gsgBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#EC4899]/15 text-[#F472B6] border-[#EC4899]/50 hover:bg-[#EC4899]/25";
        } else {
            gsgBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    const tofStatus = document.getElementById(`tof-alert-status-${cid}`);
    if (tofStatus) {
        tofStatus.textContent = card.notify_tof_stock ? "ON" : "OFF";
    }
    const tofBtn = document.getElementById(`tof-alert-btn-${cid}`);
    if (tofBtn) {
        if (card.notify_tof_stock) {
            tofBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#84CC16]/15 text-[#BEF264] border-[#84CC16]/50 hover:bg-[#84CC16]/25";
        } else {
            tofBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    const mpStatus = document.getElementById(`mp-alert-status-${cid}`);
    if (mpStatus) {
        mpStatus.textContent = card.notify_mp_stock ? "ON" : "OFF";
    }
    const mpBtn = document.getElementById(`mp-alert-btn-${cid}`);
    if (mpBtn) {
        if (card.notify_mp_stock) {
            mpBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#F97316]/15 text-[#FDBA74] border-[#F97316]/50 hover:bg-[#F97316]/25";
        } else {
            mpBtn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
        }
    }

    // 5. IN-PERSON ART GRID UPDATES
    const inpersonArt = document.getElementById(`inperson-art-card-${cid}`);
    if (inpersonArt) {
        inpersonArt.dataset.tag = (card.tag || "").toLowerCase().trim();
        inpersonArt.dataset.cardFinish = safeFinish;
        inpersonArt.dataset.isDeal = card.is_deal ? "true" : "false";
        inpersonArt.dataset.target = card.target_price || 0;
        if (card.lowest_price !== undefined && card.lowest_price !== null) {
            inpersonArt.dataset.price = card.lowest_price;
        }
        if (card.in_binder !== undefined) {
            inpersonArt.dataset.inBinder = card.in_binder ? "true" : "false";
            inpersonArt.dataset.binderCount = card.binder_count || 0;
        }
        if (card.is_deal) {
            inpersonArt.classList.add("border-[#DC143C]", "bg-[#DC143C]/5");
            inpersonArt.classList.remove("border-[#263245]");
        } else {
            inpersonArt.classList.remove("border-[#DC143C]", "bg-[#DC143C]/5");
            inpersonArt.classList.add("border-[#263245]");
        }
    }

    // 6. IN-PERSON CHECKLIST UPDATES
    const inpersonCheck = document.getElementById(`inperson-check-row-${cid}`);
    if (inpersonCheck) {
        inpersonCheck.dataset.tag = (card.tag || "").toLowerCase().trim();
        inpersonCheck.dataset.cardFinish = safeFinish;
        inpersonCheck.dataset.isDeal = card.is_deal ? "true" : "false";
        inpersonCheck.dataset.target = card.target_price || 0;
        if (card.lowest_price !== undefined && card.lowest_price !== null) {
            inpersonCheck.dataset.price = card.lowest_price;
        }
        if (card.in_binder !== undefined) {
            inpersonCheck.dataset.inBinder = card.in_binder ? "true" : "false";
            inpersonCheck.dataset.binderCount = card.binder_count || 0;
        }
    }

    // 7. UPDATE TELEMETRY KPIS
    updateRegistryKpis();

    // 8. UPDATE TAG PILLS & DROPDOWN
    refreshRegistryTagsDom();

    // 9. RE-APPLY ACTIVE CLIENT-SIDE FILTERS
    if (typeof filterWatchlist === "function") {
        filterWatchlist();
    }
}

/**
 * Dynamically recalculates telemetry KPIs (Active Deals and Target Portfolio)
 * from live cards currently present in the DOM.
 */
function updateRegistryKpis() {
    const allGridCards = document.querySelectorAll("#watchlist-grid .watchlist-card");
    let dealsCount = 0;
    let targetSum = 0;
    allGridCards.forEach(c => {
        if (c.dataset.isDeal === "true") dealsCount++;
        const cardId = c.id.replace("card-row-", "");
        const targetValSpan = document.getElementById(`card-target-val-${cardId}`);
        if (targetValSpan) {
            const txt = targetValSpan.textContent.replace("$", "").trim();
            const val = parseFloat(txt);
            if (!isNaN(val)) targetSum += val;
        }
    });

    const dealsCountElem = document.getElementById("kpi-deals-count");
    const dealsBoxElem = document.getElementById("kpi-deals-box");
    const dealsTitleElem = document.getElementById("kpi-deals-title");
    const dealsBadgeElem = document.getElementById("kpi-deals-badge");
    if (dealsCountElem) {
        dealsCountElem.textContent = dealsCount;
        if (dealsCount > 0) {
            dealsCountElem.classList.add("text-[#FF3358]");
            dealsCountElem.classList.remove("text-white");
            if (dealsBoxElem) {
                dealsBoxElem.classList.add("border-[#DC143C]", "bg-[#DC143C]/10");
                dealsBoxElem.classList.remove("border-[#263245]");
            }
            if (dealsTitleElem) {
                dealsTitleElem.classList.add("text-[#FF3358]");
                dealsTitleElem.classList.remove("text-[#94A3B8]");
            }
            if (dealsBadgeElem) {
                dealsBadgeElem.classList.add("text-[#FF3358]", "font-bold", "animate-tactical-pulse");
                dealsBadgeElem.classList.remove("text-[#94A3B8]");
            }
        } else {
            dealsCountElem.classList.remove("text-[#FF3358]");
            dealsCountElem.classList.add("text-white");
            if (dealsBoxElem) {
                dealsBoxElem.classList.remove("border-[#DC143C]", "bg-[#DC143C]/10");
                dealsBoxElem.classList.add("border-[#263245]");
            }
            if (dealsTitleElem) {
                dealsTitleElem.classList.remove("text-[#FF3358]");
                dealsTitleElem.classList.add("text-[#94A3B8]");
            }
            if (dealsBadgeElem) {
                dealsBadgeElem.classList.remove("text-[#FF3358]", "font-bold", "animate-tactical-pulse");
                dealsBadgeElem.classList.add("text-[#94A3B8]");
            }
        }
    }

    const targetPortfolioElem = document.getElementById("kpi-target-portfolio");
    if (targetPortfolioElem) {
        targetPortfolioElem.textContent = `$${targetSum.toFixed(2)}`;
    }
    const monitoredCountElem = document.getElementById("kpi-monitored-count");
    if (monitoredCountElem) {
        monitoredCountElem.textContent = allGridCards.length;
    }
    const activeTabCountElem = document.getElementById("active-tab-count");
    if (activeTabCountElem) {
        activeTabCountElem.textContent = allGridCards.length;
    }
}

/**
 * Synchronizes tag filter dropdown, quick filter pills bar, and autocomplete datalist
 * based on all active tags present across loaded cards.
 */
function refreshRegistryTagsDom() {
    const tagDropdown = document.getElementById("watchlist-filter-tag");
    const pillsBar = document.getElementById("watchlist-tag-pills-bar");
    if (!tagDropdown && !pillsBar) return;

    const cards = document.querySelectorAll("#watchlist-grid .watchlist-card");
    const tagMap = new Map();
    const tagCounts = {};
    cards.forEach(c => {
        const rawTag = (c.dataset.tag || "").trim();
        if (rawTag) {
            const lower = rawTag.toLowerCase();
            tagCounts[lower] = (tagCounts[lower] || 0) + 1;
            if (!tagMap.has(lower)) {
                const badge = c.querySelector(`[id^="card-tag-wrapper-"] button span`);
                const badgeText = badge ? badge.textContent.replace("🏷️", "").trim() : rawTag;
                tagMap.set(lower, badgeText || rawTag);
            }
        }
    });

    const sortedTagKeys = Array.from(tagMap.keys()).sort();
    const currentDropdownVal = (tagDropdown ? tagDropdown.value : "all").toLowerCase();

    if (tagDropdown) {
        let opts = `<option value="all">ALL TAGS</option>`;
        sortedTagKeys.forEach(k => {
            const disp = tagMap.get(k);
            opts += `<option value="${k}" ${currentDropdownVal === k ? 'selected' : ''}>🏷️ ${disp}</option>`;
        });
        opts += `<option value="__untagged__" ${currentDropdownVal === '__untagged__' ? 'selected' : ''}>[ UNTAGGED ]</option>`;
        tagDropdown.innerHTML = opts;
    }

    if (pillsBar) {
        let pillsHtml = `<span class="text-[10px] font-mono text-[#64748B] uppercase font-bold mr-1 flex-shrink-0">TAGS:</span>`;
        pillsHtml += `<button onclick="filterByTag('all')" class="tag-pill tag-pill-btn ${(!currentDropdownVal || currentDropdownVal === 'all') ? 'active' : ''} flex-shrink-0" data-tag="all">ALL (${cards.length})</button>`;
        sortedTagKeys.forEach(k => {
            const disp = tagMap.get(k);
            const isActive = currentDropdownVal === k;
            pillsHtml += `<button onclick="filterByTag('${disp.replace(/'/g, "\\'")}')" class="tag-pill tag-pill-btn ${isActive ? 'active' : ''} flex-shrink-0" data-tag="${k}">🏷️ ${disp} (${tagCounts[k]})</button>`;
        });
        pillsHtml += `<button onclick="filterByTag('__untagged__')" class="tag-pill tag-pill-btn ${currentDropdownVal === '__untagged__' ? 'active' : ''} flex-shrink-0" data-tag="__untagged__">UNTAGGED</button>`;
        pillsBar.innerHTML = pillsHtml;
    }

    const datalist = document.getElementById("user-tags-datalist");
    if (datalist && sortedTagKeys.length > 0) {
        datalist.innerHTML = sortedTagKeys.map(k => `<option value="${tagMap.get(k)}">`).join("");
    }
    updateBuyoutTagButton(currentDropdownVal);
}

// =========================================================================
// Toggle Mighty Meeple Stock Alert (Per Card)
// =========================================================================
async function toggleMightyMeepleAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-mm-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`mm-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`mm-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_mm_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_mm_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#00CED1]/15 text-[#00CED1] border-[#00CED1]/50 hover:bg-[#00CED1]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle Mighty Meeple alert", "error");
        }
    } catch (err) {
        console.error("Error toggling MM alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Toggle Card Kingdom Stock Alert (Per Card)
// =========================================================================
async function toggleCardKingdomAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-ck-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`ck-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`ck-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_ck_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_ck_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#8B5CF6]/15 text-[#C4B5FD] border-[#8B5CF6]/50 hover:bg-[#8B5CF6]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle Card Kingdom alert", "error");
        }
    } catch (err) {
        console.error("Error toggling CK alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Toggle Star City Games Stock Alert (Per Card)
// =========================================================================
async function toggleStarCityGamesAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-scg-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`scg-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`scg-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_scg_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_scg_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#F59E0B]/15 text-[#FCD34D] border-[#F59E0B]/50 hover:bg-[#F59E0B]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle Star City Games alert", "error");
        }
    } catch (err) {
        console.error("Error toggling SCG alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Toggle CoolStuffInc Stock Alert (Per Card)
// =========================================================================
async function toggleCoolStuffIncAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-csi-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`csi-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`csi-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_csi_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_csi_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#38BDF8]/15 text-[#7DD3FC] border-[#38BDF8]/50 hover:bg-[#38BDF8]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle CoolStuffInc alert", "error");
        }
    } catch (err) {
        console.error("Error toggling CSI alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Toggle Get Some Game Stock Alert (Per Card)
// =========================================================================
async function toggleGetSomeGameAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-gsg-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`gsg-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`gsg-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_gsg_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_gsg_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#EC4899]/15 text-[#F472B6] border-[#EC4899]/50 hover:bg-[#EC4899]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle Get Some Game alert", "error");
        }
    } catch (err) {
        console.error("Error toggling GSG alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Toggle Twist of Fate Games Stock Alert (Per Card)
// =========================================================================
async function toggleTwistOfFateAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-tof-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`tof-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`tof-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_tof_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_tof_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#84CC16]/15 text-[#BEF264] border-[#84CC16]/50 hover:bg-[#84CC16]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle Twist of Fate Games alert", "error");
        }
    } catch (err) {
        console.error("Error toggling TOF alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Toggle ManaPool Stock Alert (Per Card)
// =========================================================================
async function toggleManaPoolAlert(itemId) {
    try {
        const res = await fetch(`/api/watchlist/toggle-mp-alert/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
            const btn = document.getElementById(`mp-alert-btn-${itemId}`);
            const statusSpan = document.getElementById(`mp-alert-status-${itemId}`);
            if (statusSpan) {
                statusSpan.textContent = data.notify_mp_stock ? "ON" : "OFF";
            }
            if (btn) {
                if (data.notify_mp_stock) {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#F97316]/15 text-[#FDBA74] border-[#F97316]/50 hover:bg-[#F97316]/25";
                } else {
                    btn.className = "px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border transition flex items-center space-x-1 bg-[#10141D] text-[#64748B] border-[#263245] hover:text-[#94A3B8]";
                }
            }
        } else {
            showToast(data.error || "Failed to toggle ManaPool alert", "error");
        }
    } catch (err) {
        console.error("Error toggling MP alert:", err);
        showToast("Communication error toggling alert", "error");
    }
}

// =========================================================================
// Refresh Single Card & Refresh All
// =========================================================================
async function triggerRefreshCard(itemId) {
    const icon = document.querySelector(`.refresh-icon-${itemId}`);
    if (icon) icon.classList.add("animate-spin-custom");

    try {
        const res = await fetch(`/api/watchlist/refresh/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || "Target price intel refreshed", "success");
            if (data.card && document.getElementById(`card-row-${itemId}`)) {
                updateCardInRegistryDom(data.card);
            } else {
                setTimeout(() => window.location.reload(), 350);
            }
        } else {
            showToast(data.error || "Failed to refresh target intel", "error");
        }
    } catch (err) {
        console.error("Refresh error:", err);
        showToast("Failed to refresh card telemetry", "error");
    } finally {
        if (icon) icon.classList.remove("animate-spin-custom");
    }
}

async function triggerRefreshAll() {
    const icon = document.getElementById("refresh-all-icon");
    const btn = document.getElementById("btn-refresh-all");
    if (icon) icon.classList.add("animate-spin-custom");
    if (btn) btn.disabled = true;

    showToast("Starting full watchlist price surveillance...", "info");

    try {
        const idsRes = await fetch("/api/watchlist/ids");
        const idsData = await safeParseJsonResponse(idsRes);
        if (!idsRes.ok || !Array.isArray(idsData.item_ids)) {
            showToast(idsData.error || "Failed to load watchlist targets", "error");
            return;
        }

        const itemIds = idsData.item_ids;
        if (itemIds.length === 0) {
            showToast("No watchlist targets to refresh.", "info");
            return;
        }

        const batchSize = 5;
        let completed = 0;
        for (let i = 0; i < itemIds.length; i += batchSize) {
            const chunk = itemIds.slice(i, i + batchSize);
            const isLast = (i + batchSize) >= itemIds.length;
            if (btn) {
                btn.title = `Polling ${completed} / ${itemIds.length} targets...`;
            }
            const res = await fetch("/api/watchlist/refresh-batch", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ item_ids: chunk, finalize: isLast }),
            });
            const data = await safeParseJsonResponse(res);
            if (!res.ok) {
                showToast(data.error || `Batch poll failed at ${completed}/${itemIds.length}`, "error");
                return;
            }
            completed += chunk.length;
            if (!isLast && (completed % 15 === 0 || completed === chunk.length)) {
                showToast(`Scanned ${completed} / ${itemIds.length} targets...`, "info");
            }
        }

        showToast(`Successfully refreshed all ${itemIds.length} targets`, "success");
        setTimeout(() => window.location.reload(), 600);
    } catch (err) {
        console.error("Refresh all error:", err);
        showToast("Surveillance poll failure", "error");
    } finally {
        if (icon) icon.classList.remove("animate-spin-custom");
        if (btn) {
            btn.disabled = false;
            btn.title = "Poll Watchlist Prices";
        }
    }
}

// =========================================================================
// Delete Card Action
// =========================================================================
function removeCardsFromDomInPlace(cardIds) {
    removeCardsFromJsonCaches(cardIds);
    cardIds.forEach(id => {
        selectedCardIds.delete(Number(id));
        const idsToRemove = [
            `card-row-${id}`,
            `compact-card-${id}`,
            `swipe-card-slide-${id}`,
            `inperson-art-card-${id}`,
            `inperson-check-row-${id}`,
            `deal-card-${id}`,
            `compact-deal-${id}`,
            `swipe-deal-${id}`
        ];
        idsToRemove.forEach(domId => {
            const el = document.getElementById(domId);
            if (el) el.remove();
        });
    });

    const remainingRegistry = document.querySelectorAll("#watchlist-grid .watchlist-card").length;
    const remainingDeals = document.querySelectorAll("#deals-grid .deal-card").length;
    if ((document.getElementById("watchlist-grid") && remainingRegistry === 0) ||
        (document.getElementById("deals-grid") && remainingDeals === 0)) {
        window.location.reload();
        return;
    }

    if (document.getElementById("watchlist-grid")) {
        updateRegistryKpis();
        refreshRegistryTagsDom();
        filterWatchlist();
        if (typeof updateInPersonGroupHeadersVisibility === "function") {
            updateInPersonGroupHeadersVisibility();
        }
    }
    if (document.getElementById("deals-grid")) {
        filterDeals();
    }
}

async function deleteCard(itemId, cardName) {
    if (!confirm(`Inactivate "${cardName}"?\nIt will stop being monitored and move to Inactive history so you can still view its prior settings & prices or reactivate it later.`)) {
        return;
    }

    try {
        const res = await fetch(`/api/watchlist/delete/${itemId}`, { method: "DELETE" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || `Target ${cardName} inactivated`, "success");
            if (data.card) {
                prependInactiveWatchlistCards([data.card]);
            }
            const elem = document.getElementById(`card-row-${itemId}`) || document.getElementById(`deal-card-${itemId}`);
            const compactElem = document.getElementById(`compact-card-${itemId}`) || document.getElementById(`compact-deal-${itemId}`);
            [elem, compactElem].forEach(el => {
                if (el) {
                    el.style.transition = "opacity 0.2s, transform 0.2s";
                    el.style.opacity = "0";
                    el.style.transform = "scale(0.96)";
                }
            });
            setTimeout(() => removeCardsFromDomInPlace([itemId]), 220);
        } else {
            showToast(data.error || "Failed to inactivate target", "error");
        }
    } catch (err) {
        console.error("Inactivate error:", err);
        showToast("Error inactivating target", "error");
    }
}

// =========================================================================
// Multi-Card Target Selection & Bulk Operations Engine
// =========================================================================
let selectedCardIds = new Set();
let bulkSelectModeActive = false;

function toggleBulkSelectMode() {
    bulkSelectModeActive = !bulkSelectModeActive;
    const btn = document.getElementById("btn-toggle-select-mode");
    const label = document.getElementById("btn-select-mode-text");
    if (btn) {
        if (bulkSelectModeActive) {
            btn.classList.add("active");
            if (label) label.textContent = "Exit Select";
        } else {
            btn.classList.remove("active");
            if (label) label.textContent = "Select";
            clearCardSelection();
        }
    }
    updateBulkActionBar();
}

function handleCardSelectChange(cardId, isChecked) {
    cardId = Number(cardId);
    if (isChecked) {
        selectedCardIds.add(cardId);
    } else {
        selectedCardIds.delete(cardId);
    }
    syncCardSelectionUI(cardId);
    updateBulkActionBar();
}

function toggleSingleCardSelection(cardId) {
    cardId = Number(cardId);
    const isSelected = selectedCardIds.has(cardId);
    handleCardSelectChange(cardId, !isSelected);
}

function syncCardSelectionUI(cardId) {
    const isSelected = selectedCardIds.has(cardId);

    // Synchronize checkboxes
    const chkGrid = document.getElementById(`chk-grid-${cardId}`);
    if (chkGrid) chkGrid.checked = isSelected;
    const chkCompact = document.getElementById(`chk-compact-${cardId}`);
    if (chkCompact) chkCompact.checked = isSelected;

    // Synchronize button labels & styling across Grid, Compact, Swipe
    const labels = document.querySelectorAll(`.btn-select-label-${cardId}`);
    labels.forEach(lbl => {
        lbl.textContent = isSelected ? "✓ Selected" : "Select";
        const btn = lbl.closest("button");
        if (btn) {
            if (isSelected) {
                btn.classList.add("text-[#00CED1]");
                btn.classList.remove("text-[#94A3B8]");
            } else {
                btn.classList.remove("text-[#00CED1]");
                btn.classList.add("text-[#94A3B8]");
            }
        }
    });

    // Synchronize visual card container highlights
    const gridCard = document.getElementById(`card-row-${cardId}`);
    if (gridCard) {
        if (isSelected) gridCard.classList.add("is-selected");
        else gridCard.classList.remove("is-selected");
    }

    const compactCard = document.getElementById(`compact-card-${cardId}`);
    if (compactCard) {
        if (isSelected) compactCard.classList.add("is-selected");
        else compactCard.classList.remove("is-selected");
    }
}

function getCurrentlyVisibleCardIds() {
    const gridCards = document.querySelectorAll("#watchlist-grid .watchlist-card");
    const visibleIds = [];
    if (gridCards.length > 0) {
        gridCards.forEach(card => {
            if (!card.classList.contains("hidden")) {
                const id = Number(card.id.replace("card-row-", ""));
                if (id) visibleIds.push(id);
            }
        });
    } else {
        const compactCards = document.querySelectorAll("#watchlist-compact .compact-card");
        compactCards.forEach(card => {
            if (!card.classList.contains("hidden")) {
                const id = Number(card.id.replace("compact-card-", ""));
                if (id) visibleIds.push(id);
            }
        });
    }
    return visibleIds;
}

function updateBulkActionBar() {
    const bar = document.getElementById("watchlist-bulk-bar");
    const badge = document.getElementById("bulk-selected-count-badge");
    const count = selectedCardIds.size;

    if (badge) {
        badge.textContent = `[ ${count} TARGET${count === 1 ? '' : 'S'} SELECTED ]`;
    }

    if (bar) {
        if (count > 0) {
            bar.classList.remove("hidden");
        } else {
            bar.classList.add("hidden");
        }
    }

    const selectAllBtn = document.getElementById("btn-bulk-select-all");
    if (selectAllBtn) {
        const visibleCards = getCurrentlyVisibleCardIds();
        const allVisibleSelected = visibleCards.length > 0 && visibleCards.every(id => selectedCardIds.has(id));
        selectAllBtn.textContent = allVisibleSelected ? "Deselect All" : "Select All";
    }
}

function selectAllVisibleCards() {
    const visibleIds = getCurrentlyVisibleCardIds();
    const allVisibleSelected = visibleIds.length > 0 && visibleIds.every(id => selectedCardIds.has(id));

    if (allVisibleSelected) {
        visibleIds.forEach(id => {
            selectedCardIds.delete(id);
            syncCardSelectionUI(id);
        });
    } else {
        visibleIds.forEach(id => {
            selectedCardIds.add(id);
            syncCardSelectionUI(id);
        });
    }
    updateBulkActionBar();
}

function clearCardSelection() {
    const prevSelected = Array.from(selectedCardIds);
    selectedCardIds.clear();
    prevSelected.forEach(id => syncCardSelectionUI(id));
    updateBulkActionBar();
}

function openDealFinderWithSelectedAnchors() {
    const ids = Array.from(selectedCardIds).filter(id => {
        const row = document.getElementById(`card-row-${id}`);
        if (row && row.dataset.isSealed === "true") return false;
        return true;
    });
    if (ids.length === 0) {
        showToast("Select at least one single card to use as a Deal Finder anchor.", "warning");
        return;
    }
    const query = ids.length === 1
        ? `anchor_id=${encodeURIComponent(ids[0])}`
        : `anchor_ids=${ids.map(id => encodeURIComponent(id)).join(",")}`;
    window.location.href = `/deals?${query}#lots`;
}

async function executeBulkTerminate() {
    const count = selectedCardIds.size;
    if (count === 0) {
        showToast("No targets selected.", "error");
        return;
    }

    if (!confirm(`Inactivate ${count} target(s)?\nThey will stop being monitored and move to Inactive history so you can still view them or reactivate them later.`)) {
        return;
    }

    const cardIds = Array.from(selectedCardIds);
    try {
        const res = await fetch("/api/watchlist/bulk-delete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ card_ids: cardIds }),
        });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || `Inactivated ${count} targets.`, "success");
            if (Array.isArray(data.cards)) {
                prependInactiveWatchlistCards(data.cards);
            }
            cardIds.forEach(id => {
                const elem = document.getElementById(`card-row-${id}`);
                const compactElem = document.getElementById(`compact-card-${id}`);
                [elem, compactElem].forEach(el => {
                    if (el) {
                        el.style.transition = "opacity 0.2s, transform 0.2s";
                        el.style.opacity = "0";
                        el.style.transform = "scale(0.96)";
                    }
                });
            });
            clearCardSelection();
            setTimeout(() => removeCardsFromDomInPlace(cardIds), 220);
        } else {
            showToast(data.error || "Failed to remove targets.", "error");
        }
    } catch (err) {
        console.error("Bulk delete error:", err);
        showToast("Network error removing targets.", "error");
    }
}

function openBulkTagModal() {
    const count = selectedCardIds.size;
    if (count === 0) {
        showToast("No targets selected for tagging.", "error");
        return;
    }
    const modal = document.getElementById("modal-bulk-tag");
    const countLabel = document.getElementById("bulk-tag-count-label");
    const input = document.getElementById("bulk-assign-tag-input");

    if (countLabel) {
        countLabel.textContent = `${count} Target${count === 1 ? '' : 's'} Selected`;
    }
    if (input) {
        input.value = "";
        input.placeholder = "e.g. Atraxa Commander, Modern Burn, Sideboard...";
    }
    if (modal) {
        modal.classList.remove("hidden");
        lockBody();
        if (input) input.focus();
    }
}

function closeBulkTagModal() {
    const modal = document.getElementById("modal-bulk-tag");
    if (modal) {
        modal.classList.add("hidden");
        unlockBody();
    }
}

function clearBulkTagInput() {
    const input = document.getElementById("bulk-assign-tag-input");
    if (input) {
        input.value = "";
        input.placeholder = "[ TAGS WILL BE CLEARED / STRIPPED ]";
        input.focus();
    }
}

async function submitBulkTag() {
    const count = selectedCardIds.size;
    if (count === 0) {
        showToast("No targets selected.", "error");
        return;
    }
    const input = document.getElementById("bulk-assign-tag-input");
    const tag = input ? input.value.trim() : "";
    const cardIds = Array.from(selectedCardIds);

    const submitBtn = document.getElementById("btn-submit-bulk-tag");
    if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "Applying...";
    }

    try {
        const res = await fetch("/api/watchlist/bulk-tag", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ card_ids: cardIds, tag: tag }),
        });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || `Updated tags for ${count} targets.`, "success");
            if (Array.isArray(data.cards)) {
                data.cards.forEach(c => updateCardInRegistryDom(c));
            }
            closeBulkTagModal();
            clearCardSelection();
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.textContent = "Apply Tags";
            }
        } else {
            showToast(data.error || "Failed to update tags.", "error");
            if (submitBtn) {
                submitBtn.disabled = false;
                submitBtn.textContent = "Apply Tags";
            }
        }
    } catch (err) {
        console.error("Bulk tag error:", err);
        showToast("Network error updating tags.", "error");
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = "Apply Tags";
        }
    }
}

// =========================================================================
// View Mode Switching, Lazy Secondary Hydration & Swipe Deck Touch Engine
// =========================================================================
window.__watchlistItemsCache = null;
window.__dealsItemsCache = null;
let watchlistCompactHydrated = false;
let watchlistSwipeHydrated = false;
let inPersonArtHydrated = false;
let inPersonChecklistHydrated = false;
let dealsCompactHydrated = false;
let dealsSwipeHydrated = false;

function getWatchlistItemsData() {
    if (Array.isArray(window.__watchlistItemsCache)) return window.__watchlistItemsCache;
    const el = document.getElementById("watchlist-items-json");
    if (!el) return [];
    try {
        window.__watchlistItemsCache = JSON.parse(el.textContent || "[]");
    } catch (_) {
        window.__watchlistItemsCache = [];
    }
    return window.__watchlistItemsCache;
}

function getDealsItemsData() {
    if (Array.isArray(window.__dealsItemsCache)) return window.__dealsItemsCache;
    const el = document.getElementById("deals-items-json");
    if (!el) return [];
    try {
        window.__dealsItemsCache = JSON.parse(el.textContent || "[]");
    } catch (_) {
        window.__dealsItemsCache = [];
    }
    return window.__dealsItemsCache;
}

function syncCardInJsonCaches(card) {
    if (!card || !card.id) return;
    const patch = (arr) => {
        if (!Array.isArray(arr)) return;
        const idx = arr.findIndex(x => Number(x.id) === Number(card.id));
        if (idx !== -1) {
            arr[idx] = { ...arr[idx], ...card };
        }
    };
    patch(window.__watchlistItemsCache);
    patch(window.__dealsItemsCache);
}

function removeCardsFromJsonCaches(cardIds) {
    if (!Array.isArray(cardIds) || cardIds.length === 0) return;
    const dead = new Set(cardIds.map(Number));
    if (Array.isArray(window.__watchlistItemsCache)) {
        window.__watchlistItemsCache = window.__watchlistItemsCache.filter(x => !dead.has(Number(x.id)));
    }
    if (Array.isArray(window.__dealsItemsCache)) {
        window.__dealsItemsCache = window.__dealsItemsCache.filter(x => !dead.has(Number(x.id)));
    }
}

function escapeSingleJsQuote(str) {
    return String(str || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

function buildEditTargetOnclick(item) {
    const tVal = (item.target_price !== null && item.target_price !== undefined) ? item.target_price : "null";
    return `openEditTargetModal(${item.id}, '${escapeHtml(escapeSingleJsQuote(item.name))}', ${tVal}, ${item.notify_mm_stock ? "true" : "false"}, ${item.is_any_version ? "true" : "false"}, '${escapeHtml(escapeSingleJsQuote(item.tag || ""))}', '${escapeHtml(escapeSingleJsQuote((item.finish || "any").toLowerCase()))}', ${item.notify_ck_stock ? "true" : "false"}, ${item.notify_scg_stock ? "true" : "false"}, ${item.notify_csi_stock ? "true" : "false"}, ${item.notify_gsg_stock ? "true" : "false"}, ${item.notify_tof_stock ? "true" : "false"}, ${item.notify_mp_stock ? "true" : "false"})`;
}

function buildWatchlistCommonAttrs(item, idx, includeInPerson = false) {
    const low = (item.lowest_price !== null && item.lowest_price !== undefined) ? item.lowest_price : 999999;
    const tgt = (item.target_price !== null && item.target_price !== undefined) ? item.target_price : 0;
    const savPct = (item.savings_percent !== null && item.savings_percent !== undefined) ? item.savings_percent : -999;
    let s = `data-name="${escapeHtml((item.name || "").toLowerCase())}"
            data-set="${escapeHtml((item.set_code || "").toLowerCase())}"
            data-tag="${escapeHtml((item.tag || "").toLowerCase())}"
            data-card-finish="${escapeHtml((item.finish || "any").toLowerCase())}"
            data-is-deal="${item.is_deal ? "true" : "false"}"
            data-in-stock="${(item.lowest_price !== null && item.lowest_price !== undefined) ? "true" : "false"}"
            data-mm-stock="${item.mm_in_stock ? "true" : "false"}"
            data-ck-stock="${item.ck_in_stock ? "true" : "false"}"
            data-scg-stock="${item.scg_in_stock ? "true" : "false"}"
            data-csi-stock="${item.csi_in_stock ? "true" : "false"}"
            data-gsg-stock="${item.gsg_in_stock ? "true" : "false"}"
            data-tof-stock="${item.tof_in_stock ? "true" : "false"}"
            data-mp-stock="${item.mp_in_stock ? "true" : "false"}"
            data-supply-status="${escapeHtml((item.supply_liquidity && item.supply_liquidity.status) || "unknown")}"
            data-is-any="${item.is_any_version ? "true" : "false"}"
            data-is-sealed="${item.is_sealed ? "true" : "false"}"
            data-in-binder="${item.in_binder ? "true" : "false"}"
            data-binder-count="${item.binder_count || 0}"
            data-price="${low}"
            data-target="${tgt}"
            data-savings-pct="${savPct}"
            data-order="${idx}"`;
    if (includeInPerson) {
        s += `
            data-color-bucket="${escapeHtml((item.color_bucket || "colorless").toLowerCase())}"
            data-primary-type="${escapeHtml((item.primary_card_type || "other").toLowerCase())}"
            data-mana-cost="${escapeHtml(item.mana_cost || "")}"
            data-cmc="${item.cmc || 0}"`;
    }
    return s;
}

function buildBinderLinkHtml(item, isCompact = false) {
    if (!item.in_binder) return "";
    const bNames = Array.isArray(item.binder_names) && item.binder_names.length ? `: ${escapeHtml(item.binder_names.join(", "))}` : "";
    const qtyLabel = item.binder_count === 1 ? "copy" : "copies";
    const cls = isCompact
        ? "text-[#10B981] hover:text-white bg-[#10B981]/20 hover:bg-[#10B981]/35 border border-[#10B981]/50 px-1.5 py-0.2 uppercase text-[10px] font-bold flex items-center space-x-0.5 transition"
        : "bg-[#10B981]/20 hover:bg-[#10B981]/35 text-[#10B981] hover:text-white border border-[#10B981]/50 text-xs px-2 py-0.5 font-mono uppercase font-bold flex items-center space-x-1 transition";
    return `<a href="/inventory?q=${encodeURIComponent(item.name || "")}" class="${cls}" title="Owned in Collection / Binder${bNames} (${item.binder_count} ${qtyLabel}). Click to inspect in Binder."><span>💼</span><span>IN BINDER (${item.binder_count})</span></a>`;
}

function hydrateWatchlistCompactIfNeeded() {
    const container = document.getElementById("watchlist-compact");
    if (!container || watchlistCompactHydrated || container.children.length > 0) return;
    const items = getWatchlistItemsData();
    watchlistCompactHydrated = true;
    container.innerHTML = items.map((item, idx) => {
        const best = item.best_vendor_obj;
        const isSelected = selectedCardIds.has(Number(item.id));
        const hasLow = item.lowest_price !== null && item.lowest_price !== undefined;
        const thumbHtml = item.image_uri
            ? `<div class="relative group flex-shrink-0 cursor-pointer" onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri)}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to enlarge ${escapeHtml(item.name)}">
                <img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-10 h-14 object-cover border border-[#263245] bg-[#10141D] card-thumbnail-interactive">
               </div>`
            : `<div class="w-10 h-14 border border-[#263245] bg-[#10141D] flex items-center justify-center text-[9px] text-[#64748B] flex-shrink-0 uppercase font-mono">NO ART</div>`;
        const setHtml = (item.set_code && item.set_code.toUpperCase() !== "ANY")
            ? `<span class="text-[#94A3B8] bg-[#10141D] px-1.5 py-0.2 border border-[#263245] uppercase text-[10px]">${escapeHtml(item.set_code)}</span>`
            : `<span class="text-[#94A3B8] bg-[#3D4F6B]/30 px-1.5 py-0.2 border border-[#3D4F6B] uppercase text-[10px]">ANY</span>`;
        const buyBtn = (best && best.product_url)
            ? `<a href="${escapeHtml(best.product_url)}" target="_blank" rel="noopener" class="btn-crimson px-2.5 py-1 text-[11px] uppercase font-bold" title="Buy on ${escapeHtml(best.vendor_name)} ($${Number(best.price).toFixed(2)})">Buy $${Number(best.price).toFixed(2)}</a>`
            : "";
        const anchorBtn = !item.is_sealed
            ? `<a href="/deals?anchor_id=${item.id}#lots" class="btn-bridge px-2 py-1 text-[11px] text-[#00CED1] hover:text-white uppercase font-bold" title="Open Deal Finder with ${escapeHtml(item.name)} as anchor card">🎯 Anchor</a>`
            : "";
        return `<div class="watchlist-card compact-card ${item.is_deal ? "is-deal" : ""} ${isSelected ? "is-selected" : ""} flex flex-col sm:flex-row sm:items-center justify-between gap-3 font-mono"
            ${buildWatchlistCommonAttrs(item, idx, true)} id="compact-card-${item.id}">
            <div class="flex items-center space-x-2.5 sm:space-x-3 min-w-0 flex-1">
                <input type="checkbox" class="card-select-checkbox w-4 h-4 text-[#00CED1] rounded-none bg-[#10141D] border-[#263245] focus:ring-0 cursor-pointer flex-shrink-0" data-card-id="${item.id}" id="chk-compact-${item.id}" ${isSelected ? "checked" : ""} onchange="handleCardSelectChange(${item.id}, this.checked)" title="Select ${escapeHtml(item.name)}">
                ${thumbHtml}
                <div class="min-w-0 flex-1">
                    <div class="flex items-center space-x-2">
                        <h4 class="font-heading font-bold text-sm text-white truncate">${escapeHtml(item.name)}</h4>
                        <span id="compact-deal-badge-${item.id}" class="${item.is_deal ? "" : "hidden "}bg-[#DC143C] text-white text-[9px] px-1 py-0.2 uppercase font-bold flex-shrink-0 animate-tactical-pulse">DEAL</span>
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5 mt-1 text-[11px]">
                        ${setHtml}
                        <span class="text-[#00CED1] uppercase text-[10px]">${escapeHtml(item.finish || "nonfoil")}</span>
                        <span id="compact-tag-wrapper-${item.id}" class="inline-flex items-center">${item.tag ? `<span class="text-[#C084FC] bg-[#9333EA]/20 border border-[#9333EA]/40 px-1.5 py-0.2 uppercase text-[10px]">🏷️ ${escapeHtml(item.tag)}</span>` : ""}</span>
                        <div id="compact-binder-wrapper-${item.id}" class="inline-flex items-center">${buildBinderLinkHtml(item, true)}</div>
                        ${item.mm_in_stock ? `<span class="text-[#00CED1] border border-[#00CED1]/50 bg-[#00CED1]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">MM In-Stock</span>` : ""}
                        ${item.ck_in_stock ? `<span class="text-[#C4B5FD] border border-[#8B5CF6]/50 bg-[#8B5CF6]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">CK In-Stock</span>` : ""}
                        ${item.scg_in_stock ? `<span class="text-[#FCD34D] border border-[#F59E0B]/50 bg-[#F59E0B]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">SCG In-Stock</span>` : ""}
                        ${item.csi_in_stock ? `<span class="text-[#7DD3FC] border border-[#38BDF8]/50 bg-[#38BDF8]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">CSI In-Stock</span>` : ""}
                        ${item.gsg_in_stock ? `<span class="text-[#F472B6] border border-[#EC4899]/50 bg-[#EC4899]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">GSG In-Stock</span>` : ""}
                        ${item.tof_in_stock ? `<span class="text-[#BEF264] border border-[#84CC16]/50 bg-[#84CC16]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">TOF In-Stock</span>` : ""}
                        ${item.mp_in_stock ? `<span class="text-[#FDBA74] border border-[#F97316]/50 bg-[#F97316]/10 px-1.5 py-0.2 text-[10px] uppercase font-bold">MP In-Stock</span>` : ""}
                    </div>
                </div>
            </div>
            <div class="flex items-center justify-between sm:justify-end gap-3 pt-2 sm:pt-0 border-t sm:border-t-0 border-[#263245]/60">
                <div class="text-right">
                    <div class="text-[10px] text-[#94A3B8] uppercase">Target / Lowest</div>
                    <div class="text-xs font-bold">
                        <span id="compact-target-val-${item.id}" class="text-[#94A3B8]">${item.target_price ? `$${Number(item.target_price).toFixed(2)}` : "--"}</span>
                        <span class="text-[#64748B]"> / </span>
                        ${hasLow ? `<span id="compact-lowest-val-${item.id}" class="${item.is_deal ? "text-[#FF3358]" : "text-[#00CED1]"}" data-lowest="${item.lowest_price}">$${Number(item.lowest_price).toFixed(2)}</span>` : `<span id="compact-lowest-val-${item.id}" class="text-[#FF3358] text-[11px] uppercase" data-lowest="">OOS</span>`}
                    </div>
                </div>
                <div class="flex items-center flex-wrap gap-1.5">
                    <button type="button" onclick="toggleSingleCardSelection(${item.id})" id="btn-select-compact-${item.id}" class="btn-bridge px-2 py-1 text-[11px] ${isSelected ? "text-[#00CED1]" : "text-[#94A3B8]"} hover:text-[#00CED1]" title="Toggle Target Selection"><span class="btn-select-label-${item.id}">${isSelected ? "✓ Selected" : "Select"}</span></button>
                    ${anchorBtn}
                    ${buyBtn}
                    <button id="compact-edit-btn-${item.id}" onclick="${buildEditTargetOnclick(item)}" class="btn-bridge px-2 py-1 text-[11px] text-[#00CED1] hover:text-white" title="Edit Target & Tag">Edit</button>
                    <button onclick="triggerRefreshCard(${item.id})" class="btn-bridge px-2 py-1 text-[11px] text-[#94A3B8] hover:text-white" title="Poll Price"><svg class="w-3 h-3 text-[#00CED1] refresh-icon-${item.id}" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"></path></svg></button>
                </div>
            </div>
        </div>`;
    }).join("");
    sortWatchlist();
    filterWatchlist();
}

function buildSwipeVendorRow(label, vp, isEbay = false) {
    let valHtml = `<span class="text-[#64748B]">N/A</span>`;
    if (vp && vp.price > 0) {
        if (isEbay) {
            valHtml = `<span class="font-bold text-white">$${Number(vp.price).toFixed(2)}</span>` + (vp.product_url ? ` <a href="${escapeHtml(vp.product_url)}" target="_blank" rel="noopener" class="text-[#00CED1] hover:text-white underline font-bold">Lowest Listing &rarr;</a>` : "");
        } else {
            valHtml = `<span class="font-bold text-white">$${Number(vp.price).toFixed(2)}</span>` +
                (label !== "TCGplayer" ? ` <span class="font-bold ${vp.in_stock ? "text-[#00CED1]" : "text-[#FF3358]"}">(${vp.in_stock ? "In Stock" : "Out"})</span>` : "") +
                (vp.product_url ? ` <a href="${escapeHtml(vp.product_url)}" target="_blank" rel="noopener" class="text-[#00CED1] hover:text-white underline font-bold">Buy &rarr;</a>` : "");
        }
    }
    const sellerKeyHtml = (label === "TCGplayer" && vp && vp.seller_key)
        ? renderTcgSellerKeyBadge(vp.seller_key, "TCGplayer", { compact: true }) +
          `<a href="/deals?seller=${encodeURIComponent(vp.seller_key)}&autorun=1#scout" class="px-1.5 py-0.2 bg-[#10B981]/15 hover:bg-[#10B981] text-[#10B981] hover:text-[#10141D] border border-[#10B981]/40 text-[9px] font-bold uppercase transition" title="Open Seller Scout for seller ${escapeHtml(vp.seller_key)}">🎯 Scout</a>`
        : "";
    return `<div class="flex items-center justify-between gap-2 text-xs bg-[#10141D] p-2.5 border border-[#263245]"><div class="flex items-center gap-1.5 min-w-0 flex-wrap"><span class="text-[#94A3B8]">${label}</span>${sellerKeyHtml}</div><div class="flex items-center space-x-2 flex-shrink-0">${valHtml}</div></div>`;
}

function hydrateWatchlistSwipeIfNeeded() {
    const track = document.getElementById("registry-swipe-track");
    if (!track || watchlistSwipeHydrated || track.children.length > 0) return;
    const items = getWatchlistItemsData();
    watchlistSwipeHydrated = true;
    track.innerHTML = items.map((item, idx) => {
        const isSelected = selectedCardIds.has(Number(item.id));
        const hasLow = item.lowest_price !== null && item.lowest_price !== undefined;
        const vps = Array.isArray(item.vendor_prices) ? item.vendor_prices : [];
        const findVp = (name) => vps.find(v => v.vendor_name === name);
        const thumbHtml = item.image_uri
            ? `<div class="relative group flex-shrink-0 cursor-pointer" onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri)}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to enlarge ${escapeHtml(item.name)}"><img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-20 h-28 object-cover border border-[#263245] bg-[#10141D] card-thumbnail-interactive"></div>`
            : `<div class="w-20 h-28 border border-[#263245] bg-[#10141D] flex items-center justify-center text-xs text-[#64748B] flex-shrink-0 uppercase font-mono">NO ART</div>`;
        const dealBanner = item.is_deal
            ? `<div class="mt-3 bg-[#DC143C]/20 border border-[#DC143C] text-[#FF3358] text-xs px-3 py-2 flex items-center justify-between font-mono font-bold"><span>[!] TARGET ACQUIRED</span><span>-$${Number(item.savings_amount || 0).toFixed(2)} (${item.savings_percent || 0}% OFF)</span></div>`
            : "";
        return `<div class="swipe-card-slide watchlist-card" id="swipe-card-slide-${item.id}" ${buildWatchlistCommonAttrs(item, idx, true)} data-index="${idx}">
            <div id="swipe-card-box-${item.id}" class="bg-[#1B2230] border ${item.is_deal ? "border-[#DC143C] bg-[#DC143C]/5" : "border-[#263245]"} p-4 sm:p-6 max-w-xl mx-auto flex flex-col justify-between">
                <div>
                    <div class="flex items-start space-x-4">${thumbHtml}
                        <div class="flex-1 min-w-0">
                            <h4 class="text-lg font-heading font-black text-white truncate tracking-wide">${escapeHtml(item.name)}</h4>
                            <div class="flex flex-wrap gap-1.5 mt-2 items-center">
                                ${item.set_code && item.set_code.toUpperCase() !== "ANY" ? `<span class="bg-[#10141D] text-[#94A3B8] border border-[#263245] text-xs px-2 py-0.5 font-mono uppercase">${escapeHtml(item.set_code)} #${escapeHtml(item.collector_number || "?")}</span>` : `<span class="bg-[#3D4F6B]/30 text-[#94A3B8] border border-[#3D4F6B] text-xs px-2 py-0.5 font-mono uppercase font-semibold">ANY VERSION</span>`}
                                <span class="bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/40 text-xs px-2 py-0.5 font-mono uppercase">${escapeHtml(item.finish || "nonfoil")}</span>
                                <div id="swipe-supply-badge-${item.id}" class="inline-flex items-center">${buildSupplyLiquidityBadgeHtml(item.supply_liquidity)}</div>
                                <div id="swipe-binder-wrapper-${item.id}" class="inline-flex items-center">${buildBinderLinkHtml(item, false)}</div>
                                <span id="swipe-tag-wrapper-${item.id}" class="inline-flex items-center">${item.tag ? `<span class="bg-[#9333EA]/20 text-[#C084FC] border border-[#9333EA]/50 text-xs px-2 py-0.5 font-mono uppercase font-bold">🏷️ ${escapeHtml(item.tag)}</span>` : ""}</span>
                            </div>
                            <div class="mt-3 grid grid-cols-2 gap-2 text-xs font-mono bg-[#10141D] p-2.5 border border-[#263245]">
                                <div><div class="text-[#94A3B8] text-[10px] uppercase">Target</div><div id="swipe-target-val-${item.id}" class="text-sm font-bold text-white mt-0.5">${item.target_price ? `$${Number(item.target_price).toFixed(2)}` : "None"}</div></div>
                                <div><div class="text-[#94A3B8] text-[10px] uppercase">Lowest Live</div><div id="swipe-lowest-val-${item.id}" class="text-sm font-bold ${item.is_deal ? "text-[#FF3358]" : "text-[#00CED1]"} mt-0.5" data-lowest="${hasLow ? item.lowest_price : ""}">${hasLow ? `$${Number(item.lowest_price).toFixed(2)}` : "Out of Stock"}</div></div>
                            </div>
                        </div>
                    </div>
                    <div id="swipe-deal-banner-container-${item.id}">${dealBanner}</div>
                    <div class="mt-3.5 pt-3 border-t border-[#263245] space-y-2 font-mono">
                        <div class="text-xs font-bold text-[#94A3B8] uppercase tracking-wider">Vendor Intelligence Matrix</div>
                        ${buildSwipeVendorRow("TCGplayer", findVp("TCGplayer"))}
                        ${buildSwipeVendorRow("Mighty Meeple", findVp("Mighty Meeple"))}
                        ${buildSwipeVendorRow("Get Some Game", findVp("Get Some Game"))}
                        ${buildSwipeVendorRow("Twist of Fate Games", findVp("Twist of Fate Games"))}
                        ${buildSwipeVendorRow("ManaPool", findVp("ManaPool"))}
                        ${vps.filter(v => (v.vendor_name || "").startsWith("Shop · ")).map(v => buildSwipeVendorRow(v.vendor_name, v)).join("")}
                        ${buildSwipeVendorRow("Card Kingdom", findVp("Card Kingdom"))}
                        ${buildSwipeVendorRow("Star City Games", findVp("Star City Games"))}
                        ${buildSwipeVendorRow("CoolStuffInc", findVp("CoolStuffInc"))}
                        ${buildSwipeVendorRow("eBay", findVp("eBay"), true)}
                    </div>
                </div>
                <div class="mt-4 pt-3 border-t border-[#263245] flex items-center justify-between font-mono text-xs flex-wrap gap-2">
                    <button onclick="triggerRefreshCard(${item.id})" class="btn-bridge px-3 py-1.5 text-xs text-[#94A3B8] hover:text-white flex items-center space-x-1.5 uppercase font-medium"><svg class="w-3.5 h-3.5 text-[#00CED1] refresh-icon-${item.id}" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"></path></svg><span>Poll</span></button>
                    <div class="flex items-center flex-wrap gap-1.5">
                        ${!item.is_sealed ? `<a href="/deals?anchor_id=${item.id}#lots" class="btn-bridge px-2.5 py-1.5 text-xs text-[#00CED1] hover:text-white uppercase font-bold" title="Open Deal Finder with ${escapeHtml(item.name)} as anchor card">🎯 Deal Anchor</a>` : ""}
                        <button type="button" onclick="toggleSingleCardSelection(${item.id})" id="btn-select-swipe-${item.id}" class="btn-bridge px-2.5 py-1.5 text-xs ${isSelected ? "text-[#00CED1]" : "text-[#94A3B8]"} hover:text-[#00CED1] uppercase font-bold"><span class="btn-select-label-${item.id}">${isSelected ? "✓ Selected" : "Select"}</span></button>
                        <button id="swipe-edit-btn-${item.id}" onclick="${buildEditTargetOnclick(item)}" class="btn-bridge px-3 py-1.5 text-[#00CED1] hover:text-white uppercase font-bold">Edit Target</button>
                        <button onclick="deleteCard(${item.id}, '${escapeHtml(escapeSingleJsQuote(item.name))}')" class="btn-bridge px-2.5 py-1.5 text-[#DC143C] hover:text-[#FF3358] uppercase font-bold">Inactivate</button>
                    </div>
                </div>
            </div>
        </div>`;
    }).join("");
    sortWatchlist();
    filterWatchlist();
}

function hydrateInPersonArtIfNeeded() {
    const grid = document.getElementById("inperson-art-grid");
    if (!grid || inPersonArtHydrated || grid.children.length > 0) return;
    const items = getWatchlistItemsData();
    inPersonArtHydrated = true;
    grid.innerHTML = items.map((item, idx) => {
        const hasLow = item.lowest_price !== null && item.lowest_price !== undefined;
        const finishLower = (item.finish || "").toLowerCase();
        return `<div class="watchlist-card inperson-card bg-[#1B2230] border ${item.is_deal ? "border-[#DC143C] bg-[#DC143C]/5" : "border-[#263245] hover:border-[#00CED1]"} p-2 flex flex-col justify-between transition-colors relative"
            ${buildWatchlistCommonAttrs(item, idx, true)} id="inperson-art-card-${item.id}">
            <div class="relative group cursor-pointer w-full aspect-[5/7] bg-[#10141D] border border-[#263245] overflow-hidden flex items-center justify-center flex-shrink-0"
                 onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri || "")}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to inspect ${escapeHtml(item.name)}">
                ${item.image_uri ? `<img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-full h-full object-cover card-thumbnail-interactive">` : `<div class="text-[10px] text-[#64748B] font-mono uppercase text-center p-2">NO ART</div>`}
                ${item.mana_cost ? `<div class="absolute top-1 left-1 bg-[#10141D]/90 border border-[#263245] px-1 py-0.2 text-[9px] font-mono text-white pointer-events-none">${escapeHtml(item.mana_cost)}</div>` : ""}
                <div class="absolute top-1 right-1 flex flex-col items-end gap-0.5 pointer-events-none">
                    ${(finishLower === "foil" || finishLower === "etched") ? `<span class="bg-[#F59E0B] text-black font-mono font-bold text-[8px] px-1 py-0.2 uppercase">★ ${escapeHtml(item.finish)}</span>` : ""}
                    ${item.set_code && item.set_code.toUpperCase() !== "ANY" ? `<span class="bg-[#10141D]/90 text-[#94A3B8] border border-[#263245] text-[8px] px-1 py-0.2 font-mono uppercase font-bold">${escapeHtml(item.set_code)}</span>` : `<span class="bg-[#3D4F6B]/80 text-white text-[8px] px-1 py-0.2 font-mono uppercase font-bold">ANY</span>`}
                </div>
                ${item.in_binder ? `<div class="absolute bottom-1 left-1 right-1 bg-[#10B981]/90 text-slate-950 font-mono font-black text-[9px] px-1 py-0.5 text-center uppercase tracking-wider truncate shadow-md pointer-events-none">💼 IN BINDER (${item.binder_count})</div>` : ""}
            </div>
            <div class="mt-1.5 flex-1 flex flex-col justify-between space-y-1.5">
                <div>
                    <h4 class="font-heading font-bold text-xs sm:text-sm text-white truncate" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</h4>
                    <div class="flex items-center gap-1 text-[10px] font-mono text-[#94A3B8] truncate mt-0.5">
                        <span class="truncate">${escapeHtml(item.short_type_line || "")}</span>
                        ${item.tag ? `<span class="text-[#C084FC] truncate">&bull; ${escapeHtml(item.tag)}</span>` : ""}
                    </div>
                </div>
                <div class="bg-[#10141D] border border-[#263245] p-1.5 font-mono text-[11px] space-y-0.5">
                    <div class="flex items-center justify-between"><span class="text-[#94A3B8] text-[9px] uppercase">Target:</span><span class="font-bold text-white text-xs">${item.target_price ? `$${Number(item.target_price).toFixed(2)}` : "--"}</span></div>
                    <div class="flex items-center justify-between"><span class="text-[#94A3B8] text-[9px] uppercase">Market:</span><span class="font-bold text-xs ${item.is_deal ? "text-[#FF3358]" : "text-[#00CED1]"}">${hasLow ? `$${Number(item.lowest_price).toFixed(2)}` : `<span class="text-[#FF3358] text-[9px]">OOS</span>`}</span></div>
                    ${item.mm_in_stock && item.mm_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#10B981] font-bold border-t border-[#263245]/60 pt-0.5"><span>MM Stock:</span><span>$${Number(item.mm_stock_price).toFixed(2)}</span></div>` : ""}
                    ${item.ck_in_stock && item.ck_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#C4B5FD] font-bold border-t border-[#263245]/60 pt-0.5"><span>CK Stock:</span><span>$${Number(item.ck_stock_price).toFixed(2)}</span></div>` : ""}
                    ${item.scg_in_stock && item.scg_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#FCD34D] font-bold border-t border-[#263245]/60 pt-0.5"><span>SCG Stock:</span><span>$${Number(item.scg_stock_price).toFixed(2)}</span></div>` : ""}
                    ${item.csi_in_stock && item.csi_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#7DD3FC] font-bold border-t border-[#263245]/60 pt-0.5"><span>CSI Stock:</span><span>$${Number(item.csi_stock_price).toFixed(2)}</span></div>` : ""}
                    ${item.gsg_in_stock && item.gsg_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#F472B6] font-bold border-t border-[#263245]/60 pt-0.5"><span>GSG Stock:</span><span>$${Number(item.gsg_stock_price).toFixed(2)}</span></div>` : ""}
                    ${item.tof_in_stock && item.tof_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#BEF264] font-bold border-t border-[#263245]/60 pt-0.5"><span>TOF Stock:</span><span>$${Number(item.tof_stock_price).toFixed(2)}</span></div>` : ""}
                    ${item.mp_in_stock && item.mp_stock_price ? `<div class="flex items-center justify-between text-[9px] text-[#FDBA74] font-bold border-t border-[#263245]/60 pt-0.5"><span>MP Stock:</span><span>$${Number(item.mp_stock_price).toFixed(2)}</span></div>` : ""}
                </div>
                <div class="font-mono text-xs pt-1">
                    <button type="button" data-item-id="${item.id}" data-card-name="${escapeHtml(item.name)}" data-target-price="${item.target_price !== null && item.target_price !== undefined ? item.target_price : ""}" data-lowest-price="${hasLow ? item.lowest_price : ""}" data-set-code="${escapeHtml(item.set_code || "")}" data-collector-number="${escapeHtml(item.collector_number || "")}" data-finish="${escapeHtml(item.finish || "nonfoil")}" data-image-uri="${escapeHtml(item.image_uri || "")}" onclick="openAcquireCardModalFromBtn(this)" class="w-full btn-teal py-1.5 text-[11px] font-bold uppercase flex items-center justify-center space-x-1" title="Mark as Acquired in person"><span>✓ Acquired</span></button>
                </div>
            </div>
        </div>`;
    }).join("");
    sortWatchlist();
    filterWatchlist();
}

function hydrateInPersonChecklistIfNeeded() {
    const list = document.getElementById("inperson-checklist");
    if (!list || inPersonChecklistHydrated || list.children.length > 0) return;
    const items = getWatchlistItemsData();
    inPersonChecklistHydrated = true;
    const pipStyle = (b) => {
        if (b === "W") return ["text-[#FFFBD5] border-[#FFFBD5]/40", "W"];
        if (b === "U") return ["text-[#00CED1] border-[#00CED1]/40", "U"];
        if (b === "B") return ["text-[#C084FC] border-[#C084FC]/40", "B"];
        if (b === "R") return ["text-[#FF5555] border-[#FF5555]/40", "R"];
        if (b === "G") return ["text-[#10B981] border-[#10B981]/40", "G"];
        if (b === "Multicolor") return ["text-[#F59E0B] border-[#F59E0B]/40", "M"];
        if (b === "Land") return ["text-[#E2E8F0] border-[#E2E8F0]/40", "L"];
        return ["text-[#94A3B8] border-[#94A3B8]/40", "C"];
    };
    list.innerHTML = items.map((item, idx) => {
        const hasLow = item.lowest_price !== null && item.lowest_price !== undefined;
        const [pipCls, pipChar] = pipStyle(item.color_bucket);
        return `<div class="watchlist-card inperson-checklist-row p-2 sm:p-2.5 flex items-center justify-between gap-2.5 hover:bg-[#222B3D]/70 transition font-mono"
            ${buildWatchlistCommonAttrs(item, idx, true)} id="inperson-check-row-${item.id}">
            <div class="flex items-center space-x-2.5 min-w-0 flex-1">
                <span class="w-6 h-6 flex items-center justify-center border border-[#263245] bg-[#10141D] text-[10px] font-bold flex-shrink-0 ${pipCls}">${pipChar}</span>
                ${item.image_uri ? `<div class="w-8 h-11 bg-black border border-[#263245] overflow-hidden flex-shrink-0 cursor-pointer" onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri)}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to enlarge ${escapeHtml(item.name)}"><img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-full h-full object-cover card-thumbnail-interactive"></div>` : `<div class="w-8 h-11 bg-[#10141D] border border-[#263245] flex items-center justify-center text-[8px] text-[#64748B] flex-shrink-0">NO ART</div>`}
                <div class="min-w-0 flex-1">
                    <div class="flex items-center space-x-2">
                        <h4 class="font-heading font-bold text-xs sm:text-sm text-white truncate">${escapeHtml(item.name)}</h4>
                        ${item.is_deal ? `<span class="bg-[#DC143C] text-white text-[8px] px-1 py-0.2 uppercase font-bold flex-shrink-0">DEAL</span>` : ""}
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5 mt-0.5 text-[10px] text-[#94A3B8]">
                        <span class="bg-[#10141D] border border-[#263245] px-1 py-0.2 text-[#00CED1] uppercase font-bold">${escapeHtml(item.set_code || "ANY")}</span>
                        <span class="uppercase">${escapeHtml(item.finish || "nonfoil")}</span>
                        <span class="text-[#64748B] truncate">&bull; ${escapeHtml(item.short_type_line || "")}</span>
                        ${item.tag ? `<span class="text-[#C084FC] bg-[#9333EA]/20 px-1 py-0.2 uppercase">🏷️ ${escapeHtml(item.tag)}</span>` : ""}
                        ${item.in_binder ? `<span class="text-[#10B981] bg-[#10B981]/20 border border-[#10B981]/40 px-1 py-0.2 font-bold uppercase">💼 IN BINDER (${item.binder_count})</span>` : ""}
                    </div>
                </div>
            </div>
            <div class="flex items-center space-x-2.5 sm:space-x-3.5 flex-shrink-0">
                <div class="text-right">
                    <div class="text-[9px] text-[#94A3B8] uppercase">Tgt / Mkt</div>
                    <div class="text-xs font-bold"><span class="text-white">${item.target_price ? `$${Number(item.target_price).toFixed(2)}` : "--"}</span><span class="text-[#64748B]"> / </span><span class="${item.is_deal ? "text-[#FF3358]" : "text-[#00CED1]"}">${hasLow ? `$${Number(item.lowest_price).toFixed(2)}` : "OOS"}</span></div>
                </div>
                <button type="button" data-item-id="${item.id}" data-card-name="${escapeHtml(item.name)}" data-target-price="${item.target_price !== null && item.target_price !== undefined ? item.target_price : ""}" data-lowest-price="${hasLow ? item.lowest_price : ""}" data-set-code="${escapeHtml(item.set_code || "")}" data-collector-number="${escapeHtml(item.collector_number || "")}" data-finish="${escapeHtml(item.finish || "nonfoil")}" data-image-uri="${escapeHtml(item.image_uri || "")}" onclick="openAcquireCardModalFromBtn(this)" class="btn-teal px-2.5 py-1.5 text-[11px] font-bold uppercase" title="Acquire card in person">✓ Got It</button>
            </div>
        </div>`;
    }).join("");
    sortWatchlist();
    filterWatchlist();
}

function hydrateDealsCompactIfNeeded() {
    const container = document.getElementById("deals-compact");
    if (!container || dealsCompactHydrated || container.children.length > 0) return;
    const items = getDealsItemsData();
    dealsCompactHydrated = true;
    container.innerHTML = items.map((item, idx) => {
        const best = item.best_vendor_obj;
        const low = (item.lowest_price !== null && item.lowest_price !== undefined) ? item.lowest_price : 999999;
        const thumbHtml = item.image_uri
            ? `<div class="relative group flex-shrink-0 cursor-pointer" onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri)}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to enlarge ${escapeHtml(item.name)}"><img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-10 h-14 object-cover border border-[#263245] bg-[#10141D] card-thumbnail-interactive"></div>`
            : `<div class="w-10 h-14 border border-[#263245] bg-[#10141D] flex items-center justify-center text-[9px] text-[#64748B] flex-shrink-0 uppercase font-mono">NO ART</div>`;
        return `<div class="deal-card compact-card is-deal flex flex-col sm:flex-row sm:items-center justify-between gap-3 font-mono"
            data-name="${escapeHtml((item.name || "").toLowerCase())}" data-set="${escapeHtml((item.set_code || "").toLowerCase())}" data-tag="${escapeHtml((item.tag || "").toLowerCase())}" data-card-finish="${escapeHtml(item.finish || "any")}" data-in-binder="${item.in_binder ? "true" : "false"}" data-binder-count="${item.binder_count || 0}" data-price="${low}" data-target="${item.target_price || 0}" data-savings-pct="${item.savings_percent || 0}" data-savings-amt="${item.savings_amount || 0}" data-order="${idx}" id="compact-deal-${item.id}">
            <div class="flex items-center space-x-3 min-w-0 flex-1">${thumbHtml}
                <div class="min-w-0 flex-1">
                    <div class="flex items-center space-x-2"><h4 class="font-heading font-bold text-sm text-white truncate">${escapeHtml(item.name)}</h4><span class="bg-[#DC143C] text-white text-[9px] px-1 py-0.2 uppercase font-bold flex-shrink-0">-${item.savings_percent || 0}%</span></div>
                    <div class="flex flex-wrap items-center gap-1.5 mt-1 text-[11px]">
                        ${item.set_code && item.set_code.toUpperCase() !== "ANY" ? `<span class="text-[#94A3B8] bg-[#10141D] px-1.5 py-0.2 border border-[#263245] uppercase text-[10px]">${escapeHtml(item.set_code)}</span>` : `<span class="text-[#94A3B8] bg-[#3D4F6B]/30 px-1.5 py-0.2 border border-[#3D4F6B] uppercase text-[10px]">ANY</span>`}
                        <span class="text-[#00CED1] uppercase text-[10px]">${escapeHtml(item.finish || "nonfoil")}</span>
                        <div id="compact-deal-binder-wrapper-${item.id}" class="inline-flex items-center">${buildBinderLinkHtml(item, true)}</div>
                        ${item.tag ? `<span class="text-[#C084FC] bg-[#9333EA]/20 border border-[#9333EA]/40 px-1.5 py-0.2 uppercase text-[10px]">🏷️ ${escapeHtml(item.tag)}</span>` : ""}
                        <span class="text-[#FF3358] font-bold text-[10px]">SAVE $${Number(item.savings_amount || 0).toFixed(2)}</span>
                    </div>
                </div>
            </div>
            <div class="flex items-center justify-between sm:justify-end gap-3 pt-2 sm:pt-0 border-t sm:border-t-0 border-[#263245]/60">
                <div class="text-right"><div class="text-[10px] text-[#94A3B8] uppercase">Target / Deal</div><div class="text-xs font-bold"><span class="text-[#94A3B8]" id="compact-target-price-${item.id}">$${Number(item.target_price || 0).toFixed(2)}</span><span class="text-[#64748B]"> / </span><span class="text-[#FF3358]">$${Number(item.lowest_price || 0).toFixed(2)}</span></div></div>
                <div class="flex items-center space-x-1.5">
                    ${!item.is_sealed ? `<button type="button" onclick="openLotFinderWithAnchors(${item.id})" class="btn-bridge px-2 py-1.5 text-[#00CED1] hover:text-white text-[10px] uppercase font-bold" title="Open Seller Lot Finder with ${escapeHtml(item.name)} as anchor card">🎯 ANCHOR</button>` : ""}
                    ${best && best.product_url ? `<a href="${escapeHtml(best.product_url)}" target="_blank" rel="noopener" class="btn-crimson px-3 py-1.5 text-xs uppercase font-bold flex-shrink-0" title="Acquire on ${escapeHtml(best.vendor_name)}">Buy $${Number(best.price).toFixed(2)} &rarr;</a>` : ""}
                    <button onclick="${buildEditTargetOnclick(item)}" class="btn-bridge p-1.5 text-[#00CED1] hover:text-white text-[10px] uppercase font-bold" title="Edit Target">EDIT</button>
                </div>
            </div>
        </div>`;
    }).join("");
    sortDeals();
    filterDeals();
}

function hydrateDealsSwipeIfNeeded() {
    const track = document.getElementById("deals-swipe-track");
    if (!track || dealsSwipeHydrated || track.children.length > 0) return;
    const items = getDealsItemsData();
    dealsSwipeHydrated = true;
    track.innerHTML = items.map((item, idx) => {
        const best = item.best_vendor_obj;
        const low = (item.lowest_price !== null && item.lowest_price !== undefined) ? item.lowest_price : 999999;
        const thumbHtml = item.image_uri
            ? `<div class="relative group flex-shrink-0 cursor-pointer" onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri)}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to enlarge ${escapeHtml(item.name)}"><img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-20 h-28 object-cover border border-[#263245] bg-[#10141D] card-thumbnail-interactive"></div>`
            : `<div class="w-20 h-28 border border-[#263245] bg-[#10141D] flex items-center justify-center text-xs text-[#64748B] flex-shrink-0 uppercase font-mono">NO ART</div>`;
        const vendorBox = best
            ? `<div class="mt-3 bg-[#10141D] p-3.5 border border-[#263245] font-mono">
                <div class="text-xs text-[#00CED1] uppercase font-bold tracking-wider">Optimal Acquisition Source</div>
                <div class="flex items-center justify-between gap-2 mt-2"><div class="text-sm font-bold text-white flex items-center gap-1.5 flex-wrap"><span>${escapeHtml(best.vendor_name)}</span>${best.seller_key ? renderTcgSellerKeyBadge(best.seller_key, best.vendor_name, { compact: true }) + `<button type="button" onclick="if (typeof openSellerInScout === 'function') openSellerInScout('${escapeHtml(escapeSingleJsQuote(best.seller_key))}', '${escapeHtml(escapeSingleJsQuote(best.vendor_name))}', 'Priority Deals', true)" class="px-1.5 py-0.2 bg-[#10B981]/15 hover:bg-[#10B981] text-[#10B981] hover:text-[#10141D] border border-[#10B981]/40 text-[9px] font-bold uppercase transition" title="Run Seller Scout on seller ${escapeHtml(best.seller_key)}">🎯 Scout</button>` : ""}<span class="text-xs text-[#94A3B8] font-normal">(${escapeHtml(best.condition || "NM")})</span></div><span class="text-sm font-bold text-[#00CED1]">$${Number(best.price).toFixed(2)}</span></div>
                ${best.product_url ? `<a href="${escapeHtml(best.product_url)}" target="_blank" rel="noopener" class="btn-crimson mt-3 block w-full text-center py-2.5 text-xs uppercase font-bold tracking-wider">Execute Acquisition on ${escapeHtml(best.vendor_name)} &rarr;</a>` : ""}
              </div>`
            : "";
        return `<div class="swipe-card-slide deal-card" data-name="${escapeHtml((item.name || "").toLowerCase())}" data-set="${escapeHtml((item.set_code || "").toLowerCase())}" data-tag="${escapeHtml((item.tag || "").toLowerCase())}" data-card-finish="${escapeHtml(item.finish || "any")}" data-in-binder="${item.in_binder ? "true" : "false"}" data-binder-count="${item.binder_count || 0}" data-price="${low}" data-target="${item.target_price || 0}" data-savings-pct="${item.savings_percent || 0}" data-savings-amt="${item.savings_amount || 0}" data-order="${idx}" data-index="${idx}" id="swipe-deal-${item.id}">
            <div class="bg-[#1B2230] border border-[#DC143C] bg-[#DC143C]/5 p-4 sm:p-6 max-w-xl mx-auto flex flex-col justify-between">
                <div>
                    <div class="flex items-start space-x-4">${thumbHtml}
                        <div class="flex-1 min-w-0">
                            <h4 class="text-lg font-heading font-black text-white truncate tracking-wide">${escapeHtml(item.name)}</h4>
                            <div class="flex flex-wrap gap-1.5 mt-2 items-center">
                                ${item.set_code && item.set_code.toUpperCase() !== "ANY" ? `<span class="bg-[#10141D] text-[#94A3B8] border border-[#263245] text-xs px-2 py-0.5 font-mono uppercase">${escapeHtml(item.set_code)} #${escapeHtml(item.collector_number || "?")}</span>` : `<span class="bg-[#3D4F6B]/30 text-[#94A3B8] border border-[#3D4F6B] text-xs px-2 py-0.5 font-mono uppercase font-semibold">ANY VERSION</span>`}
                                <span class="bg-[#00CED1]/15 text-[#00CED1] border border-[#00CED1]/40 text-xs px-2 py-0.5 font-mono uppercase">${escapeHtml(item.finish || "nonfoil")}</span>
                                <div id="swipe-supply-badge-${item.id}" class="inline-flex items-center">${buildSupplyLiquidityBadgeHtml(item.supply_liquidity)}</div>
                                <div id="swipe-deal-binder-wrapper-${item.id}" class="inline-flex items-center">${buildBinderLinkHtml(item, false)}</div>
                                ${item.tag ? `<span class="bg-[#9333EA]/20 text-[#C084FC] border border-[#9333EA]/50 text-xs px-2 py-0.5 font-mono uppercase font-bold">🏷️ ${escapeHtml(item.tag)}</span>` : ""}
                            </div>
                            <div class="mt-2.5 bg-[#DC143C]/20 border border-[#DC143C] px-3 py-1.5 text-xs text-[#FF3358] font-mono font-bold"><div class="flex items-center justify-between"><span>SAVE $${Number(item.savings_amount || 0).toFixed(2)}</span><span>${item.savings_percent || 0}% OFF</span></div></div>
                        </div>
                    </div>
                    <div class="mt-3.5 grid grid-cols-2 gap-2 text-xs font-mono bg-[#10141D] p-3 border border-[#263245]">
                        <div><div class="text-[#94A3B8] text-[10px] uppercase">Target Threshold</div><div class="flex items-center space-x-1.5 mt-0.5"><span class="text-base font-bold text-white" id="swipe-target-price-${item.id}">$${Number(item.target_price || 0).toFixed(2)}</span><button onclick="${buildEditTargetOnclick(item)}" class="text-[#00CED1] hover:text-white text-[11px] uppercase font-bold">[EDIT]</button></div></div>
                        <div><div class="text-[#94A3B8] text-[10px] uppercase">Live Deal Price</div><div class="text-base font-bold text-[#FF3358] mt-0.5">$${Number(item.lowest_price || 0).toFixed(2)}</div></div>
                    </div>
                    ${vendorBox}
                </div>
                <div class="mt-4 pt-3 border-t border-[#263245] flex items-center justify-between font-mono text-xs">
                    <button onclick="triggerRefreshCard(${item.id})" class="btn-bridge px-3 py-1.5 text-xs text-[#94A3B8] hover:text-white flex items-center space-x-1.5 uppercase font-medium"><svg class="w-3.5 h-3.5 text-[#00CED1] refresh-icon-${item.id}" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"></path></svg><span>Poll Prices</span></button>
                    <div class="flex items-center flex-wrap gap-3">
                        ${!item.is_sealed ? `<button type="button" onclick="openLotFinderWithAnchors(${item.id})" class="text-[#00CED1] hover:text-white uppercase font-medium" title="Open Seller Lot Finder with ${escapeHtml(item.name)} as anchor card">🎯 Lot Anchor</button>` : ""}
                        <button onclick="${buildEditTargetOnclick(item)}" class="text-[#00CED1] hover:text-white uppercase font-medium">Edit Target</button>
                        <button onclick="deleteCard(${item.id}, '${escapeHtml(escapeSingleJsQuote(item.name))}')" class="text-[#64748B] hover:text-[#FF3358] uppercase font-medium">Inactivate</button>
                    </div>
                </div>
            </div>
        </div>`;
    }).join("");
    sortDeals();
    filterDeals();
}

function hydrateSwipeTemplatesIfNeeded() {
    hydrateWatchlistSwipeIfNeeded();
    hydrateDealsSwipeIfNeeded();
}

let activeInPersonSubView = localStorage.getItem("chimaera_inperson_subview") || "art";
let activeInPersonGroupBy = localStorage.getItem("chimaera_inperson_groupby") || "color";
let activeInPersonColor = "all";
let activeInPersonType = "all";
let isInPersonFocus = localStorage.getItem("chimaera_inperson_focus") === "true";

function setViewMode(mode) {
    if (typeof watchlistStatusTab !== "undefined" && watchlistStatusTab === "inactive") {
        setWatchlistStatusTab("active");
    }
    activeViewMode = mode;
    localStorage.setItem("chimaera_view_mode", mode);

    if (mode === "compact") {
        hydrateWatchlistCompactIfNeeded();
        hydrateDealsCompactIfNeeded();
    } else if (mode === "swipe") {
        hydrateSwipeTemplatesIfNeeded();
    } else if (mode === "inperson") {
        if (activeInPersonSubView === "checklist") {
            hydrateInPersonChecklistIfNeeded();
        } else {
            hydrateInPersonArtIfNeeded();
        }
    }

    // Update buttons
    const btns = {
        grid: document.getElementById("btn-view-grid"),
        compact: document.getElementById("btn-view-compact"),
        swipe: document.getElementById("btn-view-swipe"),
        inperson: document.getElementById("btn-view-inperson")
    };
    Object.keys(btns).forEach(k => {
        if (btns[k]) {
            if (k === mode) btns[k].classList.add("active");
            else btns[k].classList.remove("active");
        }
    });

    // Update Registry Containers if present
    const rGrid = document.getElementById("watchlist-grid");
    const rCompact = document.getElementById("watchlist-compact");
    const rSwipe = document.getElementById("watchlist-swipe");
    const rInPerson = document.getElementById("watchlist-inperson");
    const inPersonControls = document.getElementById("inperson-controls-bar");

    if (rGrid || rCompact || rSwipe || rInPerson) {
        if (rGrid) rGrid.classList.add("hidden");
        if (rCompact) rCompact.classList.add("hidden");
        if (rSwipe) rSwipe.classList.add("hidden");
        if (rInPerson) rInPerson.classList.add("hidden");

        if (mode === "compact" && rCompact) {
            rCompact.classList.remove("hidden");
        } else if (mode === "swipe" && rSwipe) {
            rSwipe.classList.remove("hidden");
            updateSwipeDeckPosition("registry-swipe-track");
        } else if (mode === "inperson" && rInPerson) {
            rInPerson.classList.remove("hidden");
            applyInPersonSubView();
            renderInPersonGroups();
            updateInPersonGroupHeadersVisibility();
        } else if (rGrid) {
            rGrid.classList.remove("hidden");
        }
    }

    // Toggle In-Person Controls Sub-Toolbar & Focus styling
    if (inPersonControls) {
        if (mode === "inperson") {
            inPersonControls.classList.remove("hidden");
            applyInPersonFocusMode();
        } else {
            inPersonControls.classList.add("hidden");
            document.body.classList.remove("inperson-focus-mode");
        }
    }

    // Update Deals Containers if present
    const dGrid = document.getElementById("deals-grid");
    const dCompact = document.getElementById("deals-compact");
    const dSwipe = document.getElementById("deals-swipe");

    if (dGrid || dCompact || dSwipe) {
        if (dGrid) dGrid.classList.add("hidden");
        if (dCompact) dCompact.classList.add("hidden");
        if (dSwipe) dSwipe.classList.add("hidden");

        if (mode === "compact" && dCompact) {
            dCompact.classList.remove("hidden");
        } else if (mode === "swipe" && dSwipe) {
            dSwipe.classList.remove("hidden");
            updateSwipeDeckPosition("deals-swipe-track");
        } else if (dGrid) {
            dGrid.classList.remove("hidden");
        }
    }
}

// =========================================================================
// In-Person Specialized Watchlist Sub-Views, Filtering & Grouping
// =========================================================================
function setInPersonSubView(subView) {
    activeInPersonSubView = subView || "art";
    localStorage.setItem("chimaera_inperson_subview", activeInPersonSubView);
    if (activeInPersonSubView === "checklist") {
        hydrateInPersonChecklistIfNeeded();
    } else {
        hydrateInPersonArtIfNeeded();
    }
    applyInPersonSubView();
    renderInPersonGroups();
    updateInPersonGroupHeadersVisibility();
}

function applyInPersonSubView() {
    const artBtn = document.getElementById("btn-inperson-sub-art");
    const checkBtn = document.getElementById("btn-inperson-sub-checklist");
    const artGrid = document.getElementById("inperson-art-grid");
    const checklist = document.getElementById("inperson-checklist");

    if (artBtn && checkBtn) {
        if (activeInPersonSubView === "checklist") {
            checkBtn.classList.add("active");
            artBtn.classList.remove("active");
        } else {
            artBtn.classList.add("active");
            checkBtn.classList.remove("active");
        }
    }

    if (artGrid && checklist) {
        if (activeInPersonSubView === "checklist") {
            if (activeViewMode === "inperson") hydrateInPersonChecklistIfNeeded();
            artGrid.classList.add("hidden");
            checklist.classList.remove("hidden");
        } else {
            if (activeViewMode === "inperson") hydrateInPersonArtIfNeeded();
            checklist.classList.add("hidden");
            artGrid.classList.remove("hidden");
        }
    }
}

function toggleInPersonFocusMode() {
    isInPersonFocus = !isInPersonFocus;
    localStorage.setItem("chimaera_inperson_focus", isInPersonFocus ? "true" : "false");
    applyInPersonFocusMode();
}

function applyInPersonFocusMode() {
    const focusBtn = document.getElementById("btn-inperson-focus");
    const focusLabel = document.getElementById("focus-btn-label");
    if (activeViewMode === "inperson" && isInPersonFocus) {
        document.body.classList.add("inperson-focus-mode");
        if (focusLabel) focusLabel.textContent = "Focus: ON";
        if (focusBtn) {
            focusBtn.classList.add("border-[#00CED1]", "text-[#00CED1]", "bg-[#00CED1]/10");
        }
    } else {
        document.body.classList.remove("inperson-focus-mode");
        if (focusLabel) focusLabel.textContent = "Focus: OFF";
        if (focusBtn) {
            focusBtn.classList.remove("border-[#00CED1]", "text-[#00CED1]", "bg-[#00CED1]/10");
        }
    }
}

function setInPersonGroupBy(mode) {
    activeInPersonGroupBy = mode || "color";
    localStorage.setItem("chimaera_inperson_groupby", activeInPersonGroupBy);
    const select = document.getElementById("inperson-group-select");
    if (select && select.value !== activeInPersonGroupBy) {
        select.value = activeInPersonGroupBy;
    }
    renderInPersonGroups();
    updateInPersonGroupHeadersVisibility();
}

function filterInPersonColor(color) {
    activeInPersonColor = (color || "all").toLowerCase();
    const pills = document.querySelectorAll(".inperson-color-pill");
    pills.forEach(p => {
        if ((p.dataset.color || "").toLowerCase() === activeInPersonColor) {
            p.classList.add("active");
        } else {
            p.classList.remove("active");
        }
    });
    filterWatchlist();
}

function filterInPersonType(type) {
    activeInPersonType = (type || "all").toLowerCase();
    const pills = document.querySelectorAll(".inperson-type-pill");
    pills.forEach(p => {
        if ((p.dataset.type || "").toLowerCase() === activeInPersonType) {
            p.classList.add("active");
        } else {
            p.classList.remove("active");
        }
    });
    filterWatchlist();
}

function renderInPersonGroups() {
    const containers = [
        { el: document.getElementById("inperson-art-grid"), isGrid: true },
        { el: document.getElementById("inperson-checklist"), isGrid: false }
    ];

    containers.forEach(({ el, isGrid }) => {
        if (!el || el.children.length === 0) return;

        // Remove existing headers
        el.querySelectorAll(".inperson-group-header").forEach(h => h.remove());

        if (activeInPersonGroupBy === "none") {
            return;
        }

        const cards = Array.from(el.children).filter(c => c.classList.contains("watchlist-card"));
        if (cards.length === 0) return;

        // Bucketing definition
        let groupOrder = [];
        let groupLabels = {};
        let groupIcons = {};

        if (activeInPersonGroupBy === "color") {
            groupOrder = ["w", "u", "b", "r", "g", "multicolor", "colorless", "land", "other"];
            groupLabels = {
                w: "White (W)",
                u: "Blue (U)",
                b: "Black (B)",
                r: "Red (R)",
                g: "Green (G)",
                multicolor: "Multicolor",
                colorless: "Colorless / Artifacts",
                land: "Lands",
                other: "Other"
            };
            groupIcons = {
                w: "☀️",
                u: "💧",
                b: "💀",
                r: "🔥",
                g: "🌲",
                multicolor: "🌈",
                colorless: "⚙️",
                land: "🏔️",
                other: "🃏"
            };
        } else if (activeInPersonGroupBy === "type") {
            groupOrder = ["creature", "instant", "sorcery", "artifact", "enchantment", "planeswalker", "land", "other"];
            groupLabels = {
                creature: "Creatures",
                instant: "Instants",
                sorcery: "Sorceries",
                artifact: "Artifacts",
                enchantment: "Enchantments",
                planeswalker: "Planeswalkers",
                land: "Lands",
                other: "Other Types"
            };
            groupIcons = {
                creature: "⚔️",
                instant: "⚡",
                sorcery: "📜",
                artifact: "🛡️",
                enchantment: "✨",
                planeswalker: "👑",
                land: "🏔️",
                other: "🃏"
            };
        } else if (activeInPersonGroupBy === "tag") {
            const rawTags = new Set();
            cards.forEach(c => {
                const t = (c.dataset.tag || "").toLowerCase().trim();
                if (t) rawTags.add(t);
            });
            groupOrder = Array.from(rawTags).sort();
            groupOrder.push("__untagged__");
            groupOrder.forEach(t => {
                if (t === "__untagged__") {
                    groupLabels[t] = "Untagged Targets";
                    groupIcons[t] = "📋";
                } else {
                    groupLabels[t] = t.toUpperCase();
                    groupIcons[t] = "🏷️";
                }
            });
        } else if (activeInPersonGroupBy === "alpha") {
            groupOrder = "ABCDEFGHIJKLMNOPQRSTUVWXYZ#".split("");
            groupOrder.forEach(letter => {
                groupLabels[letter] = letter;
                groupIcons[letter] = "🔤";
            });
        }

        // Map cards to group keys
        const buckets = {};
        groupOrder.forEach(k => { buckets[k] = []; });

        cards.forEach(card => {
            let key = "other";
            if (activeInPersonGroupBy === "color") {
                key = (card.dataset.colorBucket || "colorless").toLowerCase();
                if (!buckets[key]) key = "other";
            } else if (activeInPersonGroupBy === "type") {
                key = (card.dataset.primaryType || "other").toLowerCase();
                if (!buckets[key]) key = "other";
            } else if (activeInPersonGroupBy === "tag") {
                key = (card.dataset.tag || "").toLowerCase().trim();
                if (!key) key = "__untagged__";
                if (!buckets[key]) {
                    buckets[key] = [];
                    groupOrder.push(key);
                    groupLabels[key] = key.toUpperCase();
                    groupIcons[key] = "🏷️";
                }
            } else if (activeInPersonGroupBy === "alpha") {
                const firstChar = (card.dataset.name || "")[0]?.toUpperCase() || "#";
                key = /^[A-Z]$/.test(firstChar) ? firstChar : "#";
            }
            if (buckets[key]) {
                buckets[key].push(card);
            }
        });

        // Re-append to container grouped in a single DocumentFragment
        const frag = document.createDocumentFragment();
        groupOrder.forEach(k => {
            const groupCards = buckets[k];
            if (!groupCards || groupCards.length === 0) return;

            const icon = groupIcons[k] || "❖";
            const label = groupLabels[k] || k.toUpperCase();

            const header = document.createElement("div");
            header.className = isGrid
                ? "col-span-full inperson-group-header bg-[#10141D] border-l-4 border-[#00CED1] px-3 py-1.5 flex items-center justify-between font-mono text-xs my-1"
                : "inperson-group-header bg-[#10141D] border-l-4 border-[#00CED1] px-3 py-1.5 flex items-center justify-between font-mono text-xs";
            header.dataset.groupKey = k;
            header.innerHTML = `
                <span class="font-bold text-[#00CED1] tracking-wider uppercase">${icon} ${label}</span>
                <span class="text-[#94A3B8] text-[10px] uppercase font-bold group-count-badge">${groupCards.length} TARGET${groupCards.length === 1 ? '' : 'S'}</span>
            `;

            frag.appendChild(header);
            groupCards.forEach(c => frag.appendChild(c));
        });
        el.appendChild(frag);
    });
}

function updateInPersonGroupHeadersVisibility() {
    const containers = [
        document.getElementById("inperson-art-grid"),
        document.getElementById("inperson-checklist")
    ];
    containers.forEach(container => {
        if (!container || container.children.length === 0) return;
        const headers = container.querySelectorAll(".inperson-group-header");
        headers.forEach(header => {
            let nextEl = header.nextElementSibling;
            let visibleCount = 0;
            while (nextEl && !nextEl.classList.contains("inperson-group-header")) {
                if (nextEl.classList.contains("watchlist-card") && !nextEl.classList.contains("hidden")) {
                    visibleCount++;
                }
                nextEl = nextEl.nextElementSibling;
            }
            if (visibleCount === 0) {
                header.classList.add("hidden");
            } else {
                header.classList.remove("hidden");
                const badge = header.querySelector(".group-count-badge");
                if (badge) {
                    badge.textContent = `${visibleCount} TARGET${visibleCount === 1 ? '' : 'S'}`;
                }
            }
        });
    });
}

// =========================================================================
// In-Person Target Acquisition Modal Controls
// =========================================================================
function openAcquireCardModalFromBtn(btn) {
    if (!btn) return;
    const id = btn.getAttribute("data-item-id");
    const name = btn.getAttribute("data-card-name") || "";
    const rawTarget = btn.getAttribute("data-target-price");
    const rawLowest = btn.getAttribute("data-lowest-price");
    const targetPrice = (rawTarget !== null && rawTarget !== "") ? parseFloat(rawTarget) : null;
    const lowestPrice = (rawLowest !== null && rawLowest !== "") ? parseFloat(rawLowest) : null;
    const setCode = btn.getAttribute("data-set-code") || "";
    const collectorNumber = btn.getAttribute("data-collector-number") || "";
    const finish = btn.getAttribute("data-finish") || "nonfoil";
    const imageUri = btn.getAttribute("data-image-uri") || "";
    openAcquireCardModal(id, name, targetPrice, lowestPrice, setCode, collectorNumber, finish, imageUri);
}

function openAcquireCardModal(id, name, targetPrice, lowestPrice, setCode, collectorNumber, finish, imageUri) {
    const modal = document.getElementById("modal-inperson-acquire");
    if (!modal) return;

    const idInput = document.getElementById("acquire-modal-item-id");
    if (idInput) idInput.value = id;

    const nameEl = document.getElementById("acquire-modal-card-name");
    if (nameEl) nameEl.textContent = name;

    const setUpper = (setCode && setCode.toUpperCase() !== "ANY") ? setCode.toUpperCase() : "ANY";
    const numStr = collectorNumber ? ` #${collectorNumber}` : "";
    const finishUpper = finish ? finish.toUpperCase() : "NONFOIL";
    const metaEl = document.getElementById("acquire-modal-card-meta");
    if (metaEl) metaEl.textContent = `${setUpper}${numStr} • ${finishUpper}`;

    const tgtEl = document.getElementById("acquire-modal-card-target");
    if (tgtEl) {
        tgtEl.textContent = (targetPrice !== null && targetPrice !== undefined && targetPrice > 0)
            ? `$${parseFloat(targetPrice).toFixed(2)}`
            : "--";
    }

    const mktEl = document.getElementById("acquire-modal-card-market");
    if (mktEl) {
        mktEl.textContent = (lowestPrice !== null && lowestPrice !== undefined && lowestPrice < 999999)
            ? `$${parseFloat(lowestPrice).toFixed(2)}`
            : "OOS";
    }

    const imgEl = document.getElementById("acquire-modal-card-img");
    if (imgEl) {
        imgEl.src = imageUri || "";
        imgEl.alt = name;
    }

    const priceInput = document.getElementById("acquire-price-paid-input");
    if (priceInput) {
        const defaultPrice = (targetPrice !== null && targetPrice !== undefined && targetPrice > 0)
            ? targetPrice
            : ((lowestPrice !== null && lowestPrice !== undefined && lowestPrice < 999999) ? lowestPrice : "");
        priceInput.value = defaultPrice ? parseFloat(defaultPrice).toFixed(2) : "";
    }

    const binderInput = document.getElementById("acquire-binder-name-input");
    if (binderInput) binderInput.value = "In-Person Pickup";

    const condSelect = document.getElementById("acquire-condition-select");
    if (condSelect) condSelect.value = "Near Mint";

    const check = document.getElementById("acquire-add-inventory-check");
    if (check) {
        check.checked = true;
        toggleAcquireInventoryFields(true);
    }

    const wasHidden = modal.classList.contains("hidden");
    modal.classList.remove("hidden");
    if (wasHidden) lockBody();
    isSubmittingAcquireCard = false;
}

function closeAcquireCardModal() {
    const modal = document.getElementById("modal-inperson-acquire");
    if (modal) {
        const wasVisible = !modal.classList.contains("hidden");
        modal.classList.add("hidden");
        if (wasVisible) unlockBody();
    }
    isSubmittingAcquireCard = false;
}

function handleInPersonAcquireBackdropClick(event) {
    if (event.target.id === "modal-inperson-acquire") {
        closeAcquireCardModal();
    }
}

function toggleAcquireInventoryFields(checked) {
    const fields = document.getElementById("acquire-inventory-fields");
    if (fields) {
        if (checked) {
            fields.classList.remove("opacity-40", "pointer-events-none");
        } else {
            fields.classList.add("opacity-40", "pointer-events-none");
        }
    }
}

async function submitAcquireCard() {
    if (isSubmittingAcquireCard) return;
    const itemId = document.getElementById("acquire-modal-item-id")?.value;
    if (!itemId) return;

    isSubmittingAcquireCard = true;
    const btn = document.getElementById("btn-submit-acquire");
    const origHtml = btn ? btn.innerHTML : "";
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<span>⏳ Ingesting...</span>`;
    }

    const addToInventory = document.getElementById("acquire-add-inventory-check")?.checked ?? true;
    const binderName = document.getElementById("acquire-binder-name-input")?.value?.trim() || "In-Person Pickup";
    const rawPrice = document.getElementById("acquire-price-paid-input")?.value;
    const purchasePrice = rawPrice ? parseFloat(rawPrice) : null;
    const condition = document.getElementById("acquire-condition-select")?.value || "Near Mint";

    try {
        const resp = await fetch(`/api/watchlist/acquire/${itemId}`, {
            method: "POST",
            headers: {
                "Content-Type": "application/json"
            },
            body: JSON.stringify({
                add_to_inventory: addToInventory,
                binder_name: binderName,
                purchase_price: purchasePrice,
                condition: condition
            })
        });

        const data = await safeParseJsonResponse(resp);
        if (!resp.ok || !data.success) {
            throw new Error(data.error || "Failed to mark target as acquired");
        }

        closeAcquireCardModal();
        if (data.card) {
            prependInactiveWatchlistCards([data.card]);
        }
        removeCardsFromDomInPlace([itemId]);

        const cardName = data.card_name || "Target";
        const invMsg = data.inventory_item_id ? ` and added to '${binderName}'` : "";
        showToast(data.message || `Acquired "${cardName}"${invMsg}.`, "success");
    } catch (err) {
        showToast(`Acquisition failed: ${err.message}`, "error");
    } finally {
        isSubmittingAcquireCard = false;
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = origHtml;
        }
    }
}

function initSwipeDeck(trackId, wrapperId) {
    const track = document.getElementById(trackId);
    const wrapper = document.getElementById(wrapperId);
    if (!track || !wrapper) return;

    let startX = 0;
    let startY = 0;
    let isSwiping = false;

    wrapper.addEventListener("touchstart", (e) => {
        if (e.touches.length === 1) {
            startX = e.touches[0].clientX;
            startY = e.touches[0].clientY;
            isSwiping = true;
        }
    }, { passive: true });

    wrapper.addEventListener("touchend", (e) => {
        if (!isSwiping) return;
        isSwiping = false;
        const endX = e.changedTouches[0].clientX;
        const endY = e.changedTouches[0].clientY;
        const diffX = endX - startX;
        const diffY = endY - startY;

        // Horizontal swipe detected if horizontal distance exceeds vertical and is > 35px
        if (Math.abs(diffX) > Math.abs(diffY) && Math.abs(diffX) > 35) {
            if (diffX < 0) {
                swipeDeckNext(trackId);
            } else {
                swipeDeckPrev(trackId);
            }
        }
    }, { passive: true });
}

function getVisibleSlides(trackId) {
    const track = document.getElementById(trackId);
    if (!track) return [];
    const slides = Array.from(track.querySelectorAll(".swipe-card-slide"));
    return slides.filter(slide => !slide.classList.contains("hidden"));
}

function swipeDeckNext(trackId) {
    const visibleSlides = getVisibleSlides(trackId);
    if (visibleSlides.length === 0) return;

    if (!swipeTrackState[trackId]) swipeTrackState[trackId] = { index: 0 };
    let curr = swipeTrackState[trackId].index;
    if (curr < visibleSlides.length - 1) {
        swipeTrackState[trackId].index = curr + 1;
    } else {
        swipeTrackState[trackId].index = 0;
    }
    updateSwipeDeckPosition(trackId);
}

function swipeDeckPrev(trackId) {
    const visibleSlides = getVisibleSlides(trackId);
    if (visibleSlides.length === 0) return;

    if (!swipeTrackState[trackId]) swipeTrackState[trackId] = { index: 0 };
    let curr = swipeTrackState[trackId].index;
    if (curr > 0) {
        swipeTrackState[trackId].index = curr - 1;
    } else {
        swipeTrackState[trackId].index = visibleSlides.length - 1;
    }
    updateSwipeDeckPosition(trackId);
}

function updateSwipeDeckPosition(trackId) {
    const track = document.getElementById(trackId);
    if (!track) return;
    const visibleSlides = getVisibleSlides(trackId);
    const indicatorId = trackId === "registry-swipe-track" ? "registry-swipe-indicator" : "deals-swipe-indicator";
    const indicator = document.getElementById(indicatorId);

    if (visibleSlides.length === 0) {
        if (indicator) indicator.textContent = "00 / 00";
        track.style.transform = "translateX(0%)";
        return;
    }

    if (!swipeTrackState[trackId]) swipeTrackState[trackId] = { index: 0 };
    if (swipeTrackState[trackId].index >= visibleSlides.length) {
        swipeTrackState[trackId].index = 0;
    }

    const activeIndex = swipeTrackState[trackId].index;
    // Hidden slides use display: none and occupy 0 width in the flex track,
    // so activeIndex directly corresponds to the visible slide offset.
    track.style.transform = `translateX(-${activeIndex * 100}%)`;

    if (indicator) {
        const curStr = String(activeIndex + 1).padStart(2, "0");
        const totStr = String(visibleSlides.length).padStart(2, "0");
        indicator.textContent = `${curStr} / ${totStr}`;
    }
}

// =========================================================================
// Filter, Clear & Sort Watchlist Client-side (Grid, Compact, Swipe Deck)
// =========================================================================
let _watchlistFilterTimer = null;
function debouncedFilterWatchlist() {
    clearTimeout(_watchlistFilterTimer);
    _watchlistFilterTimer = setTimeout(filterWatchlist, 120);
}

let _dealsFilterTimer = null;
function debouncedFilterDeals() {
    clearTimeout(_dealsFilterTimer);
    _dealsFilterTimer = setTimeout(filterDeals, 120);
}

function clearWatchlistSearch() {
    const input = document.getElementById("watchlist-search");
    if (input) {
        input.value = "";
        filterWatchlist();
        input.focus();
    }
}

function sortWatchlist(sortMode) {
    const mode = sortMode || document.getElementById("watchlist-sort")?.value || "default";
    const containers = [
        document.getElementById("watchlist-grid"),
        document.getElementById("watchlist-compact"),
        document.getElementById("registry-swipe-track"),
        document.getElementById("inperson-art-grid"),
        document.getElementById("inperson-checklist")
    ];

    containers.forEach(container => {
        if (!container || container.children.length === 0) return;
        const items = Array.from(container.children).filter(el => el.classList.contains("watchlist-card"));
        if (items.length <= 1) return;

        items.sort((a, b) => {
            const priceA = parseFloat(a.dataset.price ?? "999999");
            const priceB = parseFloat(b.dataset.price ?? "999999");
            const targetA = parseFloat(a.dataset.target ?? "0");
            const targetB = parseFloat(b.dataset.target ?? "0");
            const savPctA = parseFloat(a.dataset.savingsPct ?? "0");
            const savPctB = parseFloat(b.dataset.savingsPct ?? "0");
            const orderA = parseInt(a.dataset.order ?? "0", 10);
            const orderB = parseInt(b.dataset.order ?? "0", 10);
            const nameA = (a.dataset.name || "").toLowerCase();
            const nameB = (b.dataset.name || "").toLowerCase();

            if (mode === "price_asc") {
                return priceA - priceB;
            }
            if (mode === "price_desc") {
                const pA = priceA >= 999999 ? -1 : priceA;
                const pB = priceB >= 999999 ? -1 : priceB;
                return pB - pA;
            }
            if (mode === "target_desc") {
                return targetB - targetA;
            }
            if (mode === "savings_pct") {
                if (savPctB !== savPctA) return savPctB - savPctA;
                return priceA - priceB;
            }
            if (mode === "proximity") {
                // Ratio of price / target (lower is closer or better deal)
                const ratioA = (targetA > 0 && priceA < 999999) ? (priceA / targetA) : 999999;
                const ratioB = (targetB > 0 && priceB < 999999) ? (priceB / targetB) : 999999;
                return ratioA - ratioB;
            }
            if (mode === "name_asc") {
                return nameA.localeCompare(nameB);
            }
            return orderA - orderB;
        });

        const frag = document.createDocumentFragment();
        items.forEach(item => frag.appendChild(item));
        container.appendChild(frag);
    });

    if (swipeTrackState["registry-swipe-track"]) {
        swipeTrackState["registry-swipe-track"].index = 0;
    }
    updateSwipeDeckPosition("registry-swipe-track");
    renderInPersonGroups();
    updateInPersonGroupHeadersVisibility();
}

function filterWatchlist() {
    if (typeof watchlistStatusTab !== "undefined" && watchlistStatusTab === "inactive") {
        renderInactiveWatchlist();
        return;
    }
    const rawSearch = document.getElementById("watchlist-search")?.value || "";
    const searchVal = rawSearch.toLowerCase().trim();
    const clearBtn = document.getElementById("btn-clear-watchlist-search");
    if (clearBtn) {
        if (rawSearch.length > 0) clearBtn.classList.remove("hidden");
        else clearBtn.classList.add("hidden");
    }
    const dealFilter = document.getElementById("watchlist-filter-deal")?.value || "all";
    const tagFilter = (document.getElementById("watchlist-filter-tag")?.value || "all").toLowerCase().trim();
    const cards = document.querySelectorAll(".watchlist-card");

    let visibleGridCount = 0;

    cards.forEach(card => {
        const name = card.dataset.name || "";
        const set = card.dataset.set || "";
        const tag = (card.dataset.tag || "").toLowerCase().trim();
        const isDeal = card.dataset.isDeal === "true";
        const inStock = card.dataset.inStock === "true";
        const mmStock = card.dataset.mmStock === "true";
        const ckStock = card.dataset.ckStock === "true";
        const scgStock = card.dataset.scgStock === "true";
        const csiStock = card.dataset.csiStock === "true";
        const gsgStock = card.dataset.gsgStock === "true";
        const tofStock = card.dataset.tofStock === "true";
        const mpStock = card.dataset.mpStock === "true";
        const supplyStatus = card.dataset.supplyStatus || "unknown";
        const isAny = card.dataset.isAny === "true";
        const isSealed = card.dataset.isSealed === "true";
        const inBinder = card.dataset.inBinder === "true";

        const matchesSearch = !searchVal || name.includes(searchVal) || set.includes(searchVal) || tag.includes(searchVal);
        let matchesDeal = true;

        if (dealFilter === "deals") {
            matchesDeal = isDeal;
        } else if (dealFilter === "sealed_only") {
            matchesDeal = isSealed;
        } else if (dealFilter === "singles_only") {
            matchesDeal = !isSealed;
        } else if (dealFilter === "in_binder") {
            matchesDeal = inBinder;
        } else if (dealFilter === "not_in_binder") {
            matchesDeal = !inBinder;
        } else if (dealFilter === "in_stock") {
            matchesDeal = inStock;
        } else if (dealFilter === "mm_in_stock") {
            matchesDeal = mmStock;
        } else if (dealFilter === "ck_in_stock") {
            matchesDeal = ckStock;
        } else if (dealFilter === "scg_in_stock") {
            matchesDeal = scgStock;
        } else if (dealFilter === "csi_in_stock") {
            matchesDeal = csiStock;
        } else if (dealFilter === "gsg_in_stock") {
            matchesDeal = gsgStock;
        } else if (dealFilter === "tof_in_stock") {
            matchesDeal = tofStock;
        } else if (dealFilter === "mp_in_stock") {
            matchesDeal = mpStock;
        } else if (dealFilter === "scarce_supply") {
            matchesDeal = (supplyStatus === "scarce");
        } else if (dealFilter === "limited_or_scarce") {
            matchesDeal = (supplyStatus === "scarce" || supplyStatus === "limited");
        } else if (dealFilter === "any_version") {
            matchesDeal = isAny;
        } else if (dealFilter === "specific_print") {
            matchesDeal = !isAny;
        }

        let matchesTag = true;
        if (tagFilter === "__untagged__") {
            matchesTag = !tag;
        } else if (tagFilter !== "all" && tagFilter !== "") {
            matchesTag = (tag === tagFilter);
        }

        let matchesInPersonColor = true;
        if (activeInPersonColor && activeInPersonColor !== "all") {
            const cardColor = (card.dataset.colorBucket || "colorless").toLowerCase();
            matchesInPersonColor = (cardColor === activeInPersonColor);
        }

        let matchesInPersonType = true;
        if (activeInPersonType && activeInPersonType !== "all") {
            const cardType = (card.dataset.primaryType || "other").toLowerCase();
            matchesInPersonType = (cardType === activeInPersonType);
        }

        if (matchesSearch && matchesDeal && matchesTag && matchesInPersonColor && matchesInPersonType) {
            card.classList.remove("hidden");
            if (card.closest("#watchlist-grid") || (activeViewMode === "inperson" && (card.closest("#inperson-art-grid") || card.closest("#inperson-checklist")))) visibleGridCount++;
        } else {
            card.classList.add("hidden");
        }
    });

    const headerCounter = document.getElementById("header-assets-counter");
    if (headerCounter) {
        headerCounter.textContent = `[ ${visibleGridCount} ASSETS ]`;
    }

    updateInPersonGroupHeadersVisibility();

    if (swipeTrackState["registry-swipe-track"]) {
        swipeTrackState["registry-swipe-track"].index = 0;
    }
    updateSwipeDeckPosition("registry-swipe-track");
    updateBulkActionBar();
}

// =========================================================================
// Filter, Clear & Sort Deals Client-side (Grid, Compact, Swipe Deck)
// =========================================================================
function clearDealsSearch() {
    const input = document.getElementById("deals-search");
    if (input) {
        input.value = "";
        filterDeals();
        input.focus();
    }
}

function sortDeals(sortMode) {
    const mode = sortMode || document.getElementById("deals-sort")?.value || "default";
    const containers = [
        document.getElementById("deals-grid"),
        document.getElementById("deals-compact"),
        document.getElementById("deals-swipe-track")
    ];

    containers.forEach(container => {
        if (!container || container.children.length === 0) return;
        const items = Array.from(container.children).filter(el => el.classList.contains("deal-card"));
        if (items.length <= 1) return;

        items.sort((a, b) => {
            const priceA = parseFloat(a.dataset.price ?? "999999");
            const priceB = parseFloat(b.dataset.price ?? "999999");
            const savPctA = parseFloat(a.dataset.savingsPct ?? "0");
            const savPctB = parseFloat(b.dataset.savingsPct ?? "0");
            const savAmtA = parseFloat(a.dataset.savingsAmt ?? "0");
            const savAmtB = parseFloat(b.dataset.savingsAmt ?? "0");
            const orderA = parseInt(a.dataset.order ?? "0", 10);
            const orderB = parseInt(b.dataset.order ?? "0", 10);
            const nameA = (a.dataset.name || "").toLowerCase();
            const nameB = (b.dataset.name || "").toLowerCase();

            if (mode === "savings_amt") {
                return savAmtB - savAmtA;
            }
            if (mode === "price_asc") {
                return priceA - priceB;
            }
            if (mode === "price_desc") {
                return priceB - priceA;
            }
            if (mode === "name_asc") {
                return nameA.localeCompare(nameB);
            }
            // default: biggest savings %
            if (savPctB !== savPctA) return savPctB - savPctA;
            return orderA - orderB;
        });

        const frag = document.createDocumentFragment();
        items.forEach(item => frag.appendChild(item));
        container.appendChild(frag);
    });

    if (swipeTrackState["deals-swipe-track"]) {
        swipeTrackState["deals-swipe-track"].index = 0;
    }
    updateSwipeDeckPosition("deals-swipe-track");
}

function filterDeals() {
    const rawSearch = document.getElementById("deals-search")?.value || "";
    const searchVal = rawSearch.toLowerCase().trim();
    const clearBtn = document.getElementById("btn-clear-deals-search");
    if (clearBtn) {
        if (rawSearch.length > 0) clearBtn.classList.remove("hidden");
        else clearBtn.classList.add("hidden");
    }
    const tagFilter = (document.getElementById("deals-filter-tag")?.value || "all").toLowerCase().trim();
    const dealCards = document.querySelectorAll(".deal-card");

    let visibleDealsCount = 0;

    dealCards.forEach(card => {
        const name = card.dataset.name || "";
        const set = card.dataset.set || "";
        const tag = (card.dataset.tag || "").toLowerCase().trim();

        const matchesSearch = !searchVal || name.includes(searchVal) || set.includes(searchVal) || tag.includes(searchVal);
        let matchesTag = true;
        if (tagFilter === "__untagged__") {
            matchesTag = !tag;
        } else if (tagFilter !== "all" && tagFilter !== "") {
            matchesTag = (tag === tagFilter);
        }

        if (matchesSearch && matchesTag) {
            card.classList.remove("hidden");
            if (card.closest("#deals-grid")) visibleDealsCount++;
        } else {
            card.classList.add("hidden");
        }
    });

    const headerDealsCounter = document.getElementById("header-deals-counter");
    if (headerDealsCounter) {
        headerDealsCounter.textContent = `[ ${visibleDealsCount} DEALS ]`;
    }

    if (swipeTrackState["deals-swipe-track"]) {
        swipeTrackState["deals-swipe-track"].index = 0;
    }
    updateSwipeDeckPosition("deals-swipe-track");
}

// =========================================================================
// Discord Webhook Test Action
// =========================================================================
async function testDiscordWebhook() {
    showToast("Transmitting Discord telemetry ping...", "info");
    try {
        const res = await fetch("/api/discord/test", { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message, "success");
        } else {
            showToast(data.error || "Transmission failed", "error");
        }
    } catch (err) {
        showToast("Transmission error to Discord endpoint", "error");
    }
}

// =========================================================================
// Cadence & Telemetry Settings Modal Controls
// =========================================================================
async function openCadenceModal() {
    const modal = document.getElementById("modal-cadence-settings");
    if (!modal) return;
    modal.classList.remove("hidden");
    lockBody();
    await fetchCadenceTelemetry();
}

function closeCadenceModal() {
    const modal = document.getElementById("modal-cadence-settings");
    if (modal) {
        const wasVisible = !modal.classList.contains("hidden");
        modal.classList.add("hidden");
        if (wasVisible) unlockBody();
    }
}

async function fetchCadenceTelemetry() {
    try {
        const res = await fetch("/api/settings/telemetry");
        const data = await res.json();

        // Update nav badge/label if exists
        const navLabel = document.getElementById("nav-cadence-label");
        if (navLabel) {
            const hours = data.poll_interval_hours;
            const statusTxt = data.auto_poll_enabled ? `${hours}h` : "PAUSED";
            navLabel.textContent = `Cadence: ${statusTxt}`;
        }

        // Update modal fields
        const select = document.getElementById("cadence-interval-select");
        const autoCheck = document.getElementById("cadence-auto-enabled");
        const mmCheck = document.getElementById("cadence-notify-mm");
        const ckCheck = document.getElementById("cadence-notify-ck");
        const ebaySelect = document.getElementById("cadence-ebay-mode");
        const workerStatusElem = document.getElementById("telemetry-worker-status");
        const lastPollElem = document.getElementById("telemetry-last-poll");
        const statusMsgElem = document.getElementById("telemetry-status-message");

        if (select) {
            const valStr = String(data.poll_interval_hours);
            let found = false;
            Array.from(select.options).forEach(opt => {
                if (parseFloat(opt.value) === parseFloat(valStr)) {
                    opt.selected = true;
                    found = true;
                }
            });
            if (!found) {
                const opt = document.createElement("option");
                opt.value = valStr;
                opt.textContent = `Custom (${valStr}h)`;
                opt.selected = true;
                select.appendChild(opt);
            }
        }

        if (autoCheck) {
            autoCheck.checked = Boolean(data.auto_poll_enabled);
        }

        if (mmCheck) {
            mmCheck.checked = Boolean(data.notify_mm_stock_enabled !== undefined ? data.notify_mm_stock_enabled : true);
        }

        if (ckCheck) {
            ckCheck.checked = Boolean(data.notify_ck_stock_enabled !== undefined ? data.notify_ck_stock_enabled : true);
        }

        const scgCheck = document.getElementById("cadence-notify-scg");
        if (scgCheck) {
            scgCheck.checked = Boolean(data.notify_scg_stock_enabled !== undefined ? data.notify_scg_stock_enabled : true);
        }

        const csiCheck = document.getElementById("cadence-notify-csi");
        if (csiCheck) {
            csiCheck.checked = Boolean(data.notify_csi_stock_enabled !== undefined ? data.notify_csi_stock_enabled : true);
        }

        const gsgCheck = document.getElementById("cadence-notify-gsg");
        if (gsgCheck) {
            gsgCheck.checked = Boolean(data.notify_gsg_stock_enabled !== undefined ? data.notify_gsg_stock_enabled : true);
        }

        const tofCheck = document.getElementById("cadence-notify-tof");
        if (tofCheck) {
            tofCheck.checked = Boolean(data.notify_tof_stock_enabled !== undefined ? data.notify_tof_stock_enabled : true);
        }
        const mpCheck = document.getElementById("cadence-notify-mp");
        if (mpCheck) {
            mpCheck.checked = Boolean(data.notify_mp_stock_enabled !== undefined ? data.notify_mp_stock_enabled : true);
        }

        if (ebaySelect && data.ebay_link_mode) {
            ebaySelect.value = data.ebay_link_mode;
        }

        if (workerStatusElem) {
            const st = (data.worker_status || "standby").toUpperCase();
            workerStatusElem.textContent = `[ ${st} ]`;
            if (st === "RUNNING" || st === "ONLINE") {
                workerStatusElem.className = "font-bold text-[#00CED1] uppercase";
            } else if (st === "ERROR") {
                workerStatusElem.className = "font-bold text-[#FF3358] uppercase";
            } else {
                workerStatusElem.className = "font-bold text-[#94A3B8] uppercase";
            }
        }

        if (lastPollElem) {
            if (data.last_poll_time) {
                lastPollElem.textContent = formatESTDate(data.last_poll_time);
            } else {
                lastPollElem.textContent = "Never";
            }
        }

        // Render modal last 3 successful sweeps
        const modalPollsList = document.getElementById("telemetry-recent-polls-list");
        if (modalPollsList) {
            const recent = data.recent_poll_times || (data.last_poll_time ? [data.last_poll_time] : []);
            if (recent.length > 0) {
                modalPollsList.innerHTML = recent.slice(0, 3).map((t, idx) => {
                    const isFirst = idx === 0;
                    const textClass = isFirst ? "text-white font-bold" : "text-[#94A3B8]";
                    const badgeClass = isFirst ? "text-[#00CED1] font-bold" : "text-[#64748B]";
                    return `<div class="flex items-center justify-between text-[11px] bg-[#10141D] px-2 py-1 border border-[#263245]">
                        <span class="${badgeClass}">#${idx + 1}</span>
                        <span class="${textClass}">${formatESTDate(t)}</span>
                    </div>`;
                }).join("");
            } else {
                modalPollsList.innerHTML = `<span class="text-[#64748B] text-[11px]">Awaiting initial sync</span>`;
            }
        }

        // Render index.html registry-last-scans-container if present
        const regScansContainer = document.getElementById("registry-last-scans-container");
        if (regScansContainer) {
            const recent = data.recent_poll_times || (data.last_poll_time ? [data.last_poll_time] : []);
            if (recent.length > 0) {
                regScansContainer.innerHTML = recent.slice(0, 3).map((t, idx) => {
                    const isFirst = idx === 0;
                    const visClass = isFirst ? "inline-flex" : "sweep-history-extra";
                    const borderClass = isFirst ? "border-[#00CED1]/50 text-white font-bold" : "border-[#263245] text-[#94A3B8]";
                    const badgeClass = isFirst ? "text-[#00CED1]" : "text-[#64748B]";
                    return `<span class="${visClass} items-center space-x-1 bg-[#1B2230] border ${borderClass} px-2 py-0.5 text-[10px]">
                        <span class="${badgeClass} font-bold">#${idx + 1}:</span>
                        <span>${formatESTDate(t)}</span>
                    </span>`;
                }).join("");
            } else {
                regScansContainer.innerHTML = `<span class="text-[#94A3B8] italic">Awaiting initial sync</span>`;
            }
        }

        const webhookInput = document.getElementById("user-discord-webhook-input");
        const routingBadge = document.getElementById("webhook-routing-badge");

        if (webhookInput) {
            webhookInput.value = data.user_discord_webhook_url || "";
        }
        if (routingBadge) {
            if (data.user_discord_webhook_url) {
                routingBadge.textContent = "Personal Channel";
                routingBadge.className = "text-[9px] font-mono px-1.5 py-0.2 bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/40 uppercase font-bold";
            } else if (data.global_discord_webhook_set) {
                routingBadge.textContent = "Default / Fallback";
                routingBadge.className = "text-[9px] font-mono px-1.5 py-0.2 bg-[#263245] text-[#94A3B8] uppercase font-bold";
            } else {
                routingBadge.textContent = "Unconfigured";
                routingBadge.className = "text-[9px] font-mono px-1.5 py-0.2 bg-[#DC143C]/20 text-[#FF3358] uppercase font-bold";
            }
        }

        if (statusMsgElem) {
            statusMsgElem.textContent = data.last_poll_status || "Surveillance nominal.";
        }

    } catch (err) {
        console.error("Error loading telemetry:", err);
    }
}

async function testUserDiscordWebhook() {
    const input = document.getElementById("user-discord-webhook-input");
    const btn = document.getElementById("btn-test-user-webhook");
    const url = input ? input.value.trim() : "";

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<span>⏳ Verifying...</span>`;
    }

    try {
        const payload = url ? { webhook_url: url } : {};
        const res = await fetch("/api/discord/test", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || "Test webhook delivered successfully!", "success");
        } else {
            showToast(data.error || "Discord webhook verification failed.", "error");
        }
    } catch (err) {
        console.error("Test webhook error:", err);
        showToast("Connection to server failed during webhook test.", "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = `<span>🔔 Test Webhook</span>`;
        }
    }
}

async function saveCadenceSettings() {
    const select = document.getElementById("cadence-interval-select");
    const autoCheck = document.getElementById("cadence-auto-enabled");
    const mmCheck = document.getElementById("cadence-notify-mm");
    const ckCheck = document.getElementById("cadence-notify-ck");
    const ebaySelect = document.getElementById("cadence-ebay-mode");
    const webhookInput = document.getElementById("user-discord-webhook-input");
    const btn = document.getElementById("btn-save-cadence");

    if (btn) {
        btn.disabled = true;
        btn.textContent = "Committing...";
    }

    try {
        if (webhookInput) {
            const webhookUrl = webhookInput.value.trim();
            const whRes = await fetch("/api/user/settings/webhook", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ discord_webhook_url: webhookUrl }),
            });
            if (!whRes.ok) {
                const whData = await whRes.json();
                showToast(whData.error || "Invalid Discord webhook format", "error");
                return;
            }
        }

        const scgCheck = document.getElementById("cadence-notify-scg");
        const csiCheck = document.getElementById("cadence-notify-csi");
        const gsgCheck = document.getElementById("cadence-notify-gsg");
        const tofCheck = document.getElementById("cadence-notify-tof");
        const mpCheck = document.getElementById("cadence-notify-mp");
        const payload = {
            poll_interval_hours: select ? parseFloat(select.value) : 6.0,
            auto_poll_enabled: autoCheck ? autoCheck.checked : true,
            notify_mm_stock_enabled: mmCheck ? mmCheck.checked : true,
            notify_ck_stock_enabled: ckCheck ? ckCheck.checked : true,
            notify_scg_stock_enabled: scgCheck ? scgCheck.checked : true,
            notify_csi_stock_enabled: csiCheck ? csiCheck.checked : true,
            notify_gsg_stock_enabled: gsgCheck ? gsgCheck.checked : true,
            notify_tof_stock_enabled: tofCheck ? tofCheck.checked : true,
            notify_mp_stock_enabled: mpCheck ? mpCheck.checked : true,
            ebay_link_mode: ebaySelect ? ebaySelect.value : "direct",
        };

        const res = await fetch("/api/settings/cadence", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });

        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || "Surveillance & notification settings committed", "success");
            closeCadenceModal();
            await fetchCadenceTelemetry();
        } else {
            showToast(data.error || "Failed to update settings", "error");
        }
    } catch (err) {
        console.error("Save settings error:", err);
        showToast("Error updating settings", "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "Save Settings";
        }
    }
}

async function triggerManualSweepFromModal() {
    closeCadenceModal();
    await triggerRefreshAll();
}

// =========================================================================
// Global Initialization & Keyboard Navigation
// =========================================================================
document.addEventListener("DOMContentLoaded", () => {
    // Note: Telemetry (/api/settings/telemetry) is fetched lazily when openCadenceModal() is opened

    // Initialize Swipe Decks for touch gestures
    initSwipeDeck("registry-swipe-track", "registry-swipe-wrapper");
    initSwipeDeck("deals-swipe-track", "deals-swipe-wrapper");

    // Restore saved in-person preferences
    activeInPersonSubView = localStorage.getItem("chimaera_inperson_subview") || "art";
    activeInPersonGroupBy = localStorage.getItem("chimaera_inperson_groupby") || "color";
    const groupSelect = document.getElementById("inperson-group-select");
    if (groupSelect) groupSelect.value = activeInPersonGroupBy;
    isInPersonFocus = localStorage.getItem("chimaera_inperson_focus") === "true";
    applyInPersonSubView();
    applyInPersonFocusMode();

    // Restore saved view mode preference
    const savedMode = localStorage.getItem("chimaera_view_mode") || "grid";
    setViewMode(savedMode);

    // Apply URL query deep-links for Watchlist (/?q=<card>&tag=<tag>)
    const wlSearchInput = document.getElementById("watchlist-search");
    if (wlSearchInput && window.location && window.location.search) {
        const wlParams = new URLSearchParams(window.location.search);
        const initialTag = (wlParams.get("tag") || "").trim();
        const initialQuery = (wlParams.get("q") || wlParams.get("card") || "").trim();
        if (initialTag) {
            filterByTag(initialTag);
        }
        if (initialQuery) {
            wlSearchInput.value = initialQuery;
            filterWatchlist();
        }
    }

    // Close Logo Dropdown Menu on click outside
    document.addEventListener("click", (e) => {
        const menu = document.getElementById("logo-dropdown-menu");
        const btn = document.getElementById("btn-logo-menu");
        if (menu && btn && !menu.classList.contains("hidden")) {
            if (!menu.contains(e.target) && !btn.contains(e.target)) {
                menu.classList.add("hidden");
                const chevron = document.getElementById("logo-menu-chevron");
                if (chevron) chevron.style.transform = "rotate(0deg)";
            }
        }
    });
});

// =========================================================================
// Logo Dropdown & Mobile Tactical Command Drawer Controls
// =========================================================================
function openMobileDrawer() {
    const drawer = document.getElementById("mobile-nav-drawer");
    const backdrop = document.getElementById("mobile-nav-backdrop");
    if (!drawer || !backdrop) return;
    backdrop.classList.remove("hidden");
    requestAnimationFrame(() => {
        backdrop.classList.remove("opacity-0");
        drawer.classList.remove("-translate-x-full");
    });
    lockBody();
}

function closeMobileDrawer() {
    const drawer = document.getElementById("mobile-nav-drawer");
    const backdrop = document.getElementById("mobile-nav-backdrop");
    if (!drawer || !backdrop) return;
    drawer.classList.add("-translate-x-full");
    backdrop.classList.add("opacity-0");
    setTimeout(() => {
        backdrop.classList.add("hidden");
        unlockBody();
    }, 250);
}

function toggleMobileDrawer() {
    const drawer = document.getElementById("mobile-nav-drawer");
    if (!drawer) return;
    if (drawer.classList.contains("-translate-x-full")) {
        openMobileDrawer();
    } else {
        closeMobileDrawer();
    }
}

function toggleLogoMenu() {
    if (window.innerWidth < 768) {
        toggleMobileDrawer();
        return;
    }
    const menu = document.getElementById("logo-dropdown-menu");
    const chevron = document.getElementById("logo-menu-chevron");
    if (!menu) return;
    menu.classList.toggle("hidden");
    if (chevron) {
        if (menu.classList.contains("hidden")) {
            chevron.style.transform = "rotate(0deg)";
        } else {
            chevron.style.transform = "rotate(180deg)";
        }
    }
}

// =========================================================================
// Global Tactical Command Palette (Ctrl+K / Cmd+K)
// =========================================================================
let commandPaletteActiveIdx = 0;
let commandPaletteFilteredItems = [];
let _cpStaticCatalog = null;

function getCommandPaletteCatalog() {
    if (!_cpStaticCatalog) {
        _cpStaticCatalog = [
        // Sector Navigation
        { id: "nav-guide", category: "SECTOR NAVIGATION", title: "00 // Field Manual", subtitle: "System documentation & tactical operations guide", badge: "SECTOR 00", action: () => { window.location.href = "/system-overview"; } },
        { id: "nav-registry", category: "SECTOR NAVIGATION", title: "01 // Registry Dashboard", subtitle: "Primary card watchlist & price surveillance", badge: "SECTOR 01", action: () => { window.location.href = "/"; } },
        { id: "nav-deals", category: "SECTOR NAVIGATION", title: "02 // Priority Deals", subtitle: "Active target acquisitions at or below threshold", badge: "SECTOR 02", action: () => { window.location.href = "/deals"; } },
        { id: "nav-buylist", category: "SECTOR NAVIGATION", title: "03 // Buylist Evaluator", subtitle: "Mighty Meeple store credit & cash valuation engine", badge: "SECTOR 03", action: () => { window.location.href = "/buylist"; } },
        { id: "nav-evaluator", category: "SECTOR NAVIGATION", title: "04 // Add Evaluator", subtitle: "Evaluate cards for collection & watchlist", badge: "SECTOR 04", action: () => { window.location.href = "/add-evaluator"; } },
        { id: "nav-commander", category: "SECTOR NAVIGATION", title: "05 // Commander Hub", subtitle: "EDH decklist builder, salt analysis & mana telemetry", badge: "SECTOR 05", action: () => { window.location.href = "/commander"; } },
        { id: "nav-inventory", category: "SECTOR NAVIGATION", title: "06 // Collection Binder", subtitle: "Physical ManaBox collection & deck allocation vault", badge: "SECTOR 06", action: () => { window.location.href = "/inventory"; } },
        { id: "nav-orders", category: "SECTOR NAVIGATION", title: "06B // TCGplayer Order Tracker", subtitle: "Track shipments, carrier links & check off arriving cards", badge: "ORDERS", action: () => { window.location.href = "/orders"; } },
        { id: "nav-sealed", category: "SECTOR NAVIGATION", title: "08 // Sealed Product", subtitle: "Booster boxes, bundles & collector EV intelligence", badge: "SECTOR 08", action: () => { window.location.href = "/deals#sealed"; } },
        { id: "nav-settings", category: "SECTOR NAVIGATION", title: "09 // Settings Hub", subtitle: "Surveillance cadence, webhooks & IMAP configuration", badge: "SECTOR 09", action: () => { window.location.href = "/settings"; } },
        { id: "nav-timewalked", category: "SECTOR NAVIGATION", title: "11 // Timewalked Bracket Analyzer", subtitle: "On-Paper WotC Bracket (1-5) vs. Feels-Like Score & Itemized Receipts", badge: "SECTOR 11", action: () => { window.location.href = "/timewalked"; } },
        { id: "nav-admin", category: "SECTOR NAVIGATION", title: "07 // Admin Console", subtitle: "User management & system telemetry controls", badge: "SECTOR 07", action: () => { window.location.href = "/admin"; } },

        // Tactical Operations
        { id: "act-add-card", category: "TACTICAL ACTIONS", title: "+ Add Target Card to Watchlist", subtitle: "Open Scryfall single-card surveillance modal", badge: "ACTION", action: () => { closeCommandPalette(); openAddCardModal(); } },
        { id: "act-bulk-add", category: "TACTICAL ACTIONS", title: "+ Bulk Add Watchlist Targets", subtitle: "Import multiple cards separated by semicolons", badge: "ACTION", action: () => { closeCommandPalette(); openBulkAddModal(); } },
        { id: "act-poll-all", category: "TACTICAL ACTIONS", title: "Poll All Watchlist Prices Now", subtitle: "Execute immediate multi-vendor price scan", badge: "ACTION", action: () => { closeCommandPalette(); triggerRefreshAll(); } },
        { id: "act-cadence", category: "TACTICAL ACTIONS", title: "Configure Surveillance Cadence", subtitle: "Adjust background price polling frequency", badge: "CONFIG", action: () => { closeCommandPalette(); openCadenceModal(); } },
        { id: "act-tcg-reconcile", category: "TACTICAL ACTIONS", title: "Reconcile TCGplayer Purchase", subtitle: "De-register purchased targets & sync to binder", badge: "ACTION", action: () => { closeCommandPalette(); if (document.getElementById("modal-tcgplayer-purchase")) { openTcgPurchaseModal(); } else { window.location.href = "/?action=reconcile"; } } },
        { id: "act-view-grid", category: "TACTICAL ACTIONS", title: "Switch to Detailed Grid View", subtitle: "Set card display layout to Grid", badge: "VIEW", action: () => { closeCommandPalette(); setViewMode("grid"); } },
        { id: "act-view-list", category: "TACTICAL ACTIONS", title: "Switch to High-Density List View", subtitle: "Set card display layout to Compact List", badge: "VIEW", action: () => { closeCommandPalette(); setViewMode("compact"); } },
        { id: "act-view-swipe", category: "TACTICAL ACTIONS", title: "Switch to Swipe Deck Carousel", subtitle: "Set card display layout to Swipe Carousel", badge: "VIEW", action: () => { closeCommandPalette(); setViewMode("swipe"); } },
        { id: "act-view-inperson", category: "TACTICAL ACTIONS", title: "Switch to In-Person Surveillance View", subtitle: "Store binder & showcase layout with WUBRG grouping", badge: "VIEW", action: () => { closeCommandPalette(); setViewMode("inperson"); } },
        ];
    }
    const items = _cpStaticCatalog.slice();

    // Dynamically index cards currently on page (Registry or Deals)
    const domCards = document.querySelectorAll("#watchlist-grid .watchlist-card, #deals-grid .deal-card");
    domCards.forEach(c => {
        const rawId = c.id.replace("card-row-", "").replace("deal-card-", "");
        const titleEl = c.querySelector("h4");
        const name = titleEl ? titleEl.textContent.trim() : (c.dataset.name || "");
        const tag = c.dataset.tag ? `🏷️ ${c.dataset.tag.toUpperCase()}` : "WATCHLIST ASSET";
        if (name) {
            items.push({
                id: `card-${rawId}`,
                category: "MONITORED ASSETS ON PAGE",
                title: name,
                subtitle: `Jump to card & highlight in current view`,
                badge: tag,
                action: () => {
                    closeCommandPalette();
                    c.scrollIntoView({ behavior: "smooth", block: "center" });
                    c.classList.add("ring-2", "ring-[#00CED1]");
                    setTimeout(() => c.classList.remove("ring-2", "ring-[#00CED1]"), 2200);
                }
            });
        }
    });

    return items;
}

function openCommandPalette() {
    const modal = document.getElementById("modal-command-palette");
    const input = document.getElementById("command-palette-input");
    if (!modal) return;

    modal.classList.remove("hidden");
    lockBody();
    if (input) {
        input.value = "";
        input.focus();
    }
    filterCommandPalette("");
}

function closeCommandPalette() {
    const modal = document.getElementById("modal-command-palette");
    if (modal && !modal.classList.contains("hidden")) {
        modal.classList.add("hidden");
        unlockBody();
    }
}

function filterCommandPalette(query) {
    const q = (query || "").toLowerCase().trim();
    const catalog = getCommandPaletteCatalog();
    commandPaletteFilteredItems = catalog.filter(item => {
        if (!q) return true;
        return item.title.toLowerCase().includes(q) ||
            item.subtitle.toLowerCase().includes(q) ||
            item.category.toLowerCase().includes(q) ||
            item.badge.toLowerCase().includes(q);
    });
    commandPaletteActiveIdx = 0;
    renderCommandPaletteItems();
}

function renderCommandPaletteItems() {
    const resultsEl = document.getElementById("command-palette-results");
    if (!resultsEl) return;

    if (commandPaletteFilteredItems.length === 0) {
        resultsEl.innerHTML = `
            <div class="p-6 text-center font-mono text-xs text-[#64748B] uppercase">
                [ NO MATCHING SECTORS OR COMMANDS IDENTIFIED ]
            </div>
        `;
        return;
    }

    let html = "";
    let lastCategory = "";
    commandPaletteFilteredItems.forEach((item, idx) => {
        if (item.category !== lastCategory) {
            lastCategory = item.category;
            html += `<div class="px-3 py-1.5 text-[10px] font-mono font-bold text-[#64748B] uppercase tracking-wider bg-[#10141D]/60 border-b border-[#263245]/50">${escapeHtml(lastCategory)}</div>`;
        }
        const isActive = idx === commandPaletteActiveIdx;
        const activeClasses = isActive
            ? "bg-[#222B3D] border-l-2 border-l-[#00CED1] text-white"
            : "hover:bg-[#1B2230] text-[#F1F5F9]";
        html += `
            <div class="px-3.5 py-2.5 cursor-pointer transition flex items-center justify-between border-b border-[#263245]/40 ${activeClasses}"
                 data-cp-index="${idx}"
                 onclick="executeCommandPaletteItem(${idx})"
                 onmouseenter="setCommandPaletteActive(${idx})">
                <div class="min-w-0 pr-3">
                    <div class="text-xs font-mono font-bold ${isActive ? 'text-[#00CED1]' : 'text-white'} truncate">${escapeHtml(item.title)}</div>
                    <div class="text-[11px] font-sans text-[#94A3B8] truncate">${escapeHtml(item.subtitle)}</div>
                </div>
                <span class="text-[10px] font-mono px-2 py-0.5 border ${isActive ? 'border-[#00CED1] text-[#00CED1] bg-[#00CED1]/10' : 'border-[#263245] text-[#64748B] bg-[#10141D]'} flex-shrink-0 uppercase">${escapeHtml(item.badge)}</span>
            </div>
        `;
    });

    resultsEl.innerHTML = html;
    const activeRow = resultsEl.querySelector(`[data-cp-index="${commandPaletteActiveIdx}"]`);
    if (activeRow) {
        activeRow.scrollIntoView({ block: "nearest" });
    }
}

function setCommandPaletteActive(idx) {
    commandPaletteActiveIdx = idx;
    const resultsEl = document.getElementById("command-palette-results");
    if (!resultsEl) return;
    const rows = resultsEl.querySelectorAll("[data-cp-index]");
    rows.forEach(r => {
        const rIdx = parseInt(r.getAttribute("data-cp-index"), 10);
        if (rIdx === idx) {
            r.classList.add("bg-[#222B3D]", "border-l-2", "border-l-[#00CED1]");
            r.classList.remove("hover:bg-[#1B2230]");
        } else {
            r.classList.remove("bg-[#222B3D]", "border-l-2", "border-l-[#00CED1]");
            r.classList.add("hover:bg-[#1B2230]");
        }
    });
}

function executeCommandPaletteItem(idx) {
    const item = commandPaletteFilteredItems[idx];
    if (item && typeof item.action === "function") {
        item.action();
    }
}

document.addEventListener("DOMContentLoaded", () => {
    const cpInput = document.getElementById("command-palette-input");
    if (cpInput) {
        const debouncedFilterPalette = appDebounce((val) => filterCommandPalette(val), 150);
        cpInput.addEventListener("input", (e) => {
            debouncedFilterPalette(e.target.value);
        });
        cpInput.addEventListener("keydown", (e) => {
            if (e.key === "ArrowDown") {
                e.preventDefault();
                if (commandPaletteFilteredItems.length > 0) {
                    commandPaletteActiveIdx = (commandPaletteActiveIdx + 1) % commandPaletteFilteredItems.length;
                    renderCommandPaletteItems();
                }
            } else if (e.key === "ArrowUp") {
                e.preventDefault();
                if (commandPaletteFilteredItems.length > 0) {
                    commandPaletteActiveIdx = (commandPaletteActiveIdx - 1 + commandPaletteFilteredItems.length) % commandPaletteFilteredItems.length;
                    renderCommandPaletteItems();
                }
            } else if (e.key === "Enter") {
                e.preventDefault();
                if (commandPaletteFilteredItems.length > 0) {
                    executeCommandPaletteItem(commandPaletteActiveIdx);
                }
            }
        });
    }
});

// =========================================================================
// Inactive Watchlist History & Reactivation
// =========================================================================
let watchlistStatusTab = "active";

function getInactiveWatchlistItemsData() {
    if (Array.isArray(window.__inactiveWatchlistItemsCache)) {
        return window.__inactiveWatchlistItemsCache;
    }
    const el = document.getElementById("watchlist-inactive-items-json");
    if (!el) {
        window.__inactiveWatchlistItemsCache = [];
        return window.__inactiveWatchlistItemsCache;
    }
    try {
        window.__inactiveWatchlistItemsCache = JSON.parse(el.textContent || "[]");
    } catch (_) {
        window.__inactiveWatchlistItemsCache = [];
    }
    return window.__inactiveWatchlistItemsCache;
}

function updateInactiveCountBadge() {
    const items = getInactiveWatchlistItemsData();
    const tabCount = document.getElementById("inactive-tab-count");
    if (tabCount) tabCount.textContent = items.length;
    const panelBadge = document.getElementById("inactive-panel-count-badge");
    if (panelBadge) panelBadge.textContent = `[ ${items.length} ARCHIVED ]`;
}

function prependInactiveWatchlistCards(cards) {
    if (!Array.isArray(cards) || cards.length === 0) return;
    const existing = getInactiveWatchlistItemsData();
    const incomingIds = new Set(cards.map(c => Number(c.id)));
    window.__inactiveWatchlistItemsCache = [
        ...cards,
        ...existing.filter(it => !incomingIds.has(Number(it.id)))
    ];
    updateInactiveCountBadge();
    if (watchlistStatusTab === "inactive") {
        renderInactiveWatchlist();
    }
}

function setWatchlistStatusTab(tab) {
    watchlistStatusTab = tab === "inactive" ? "inactive" : "active";
    const btnActive = document.getElementById("btn-status-active");
    const btnInactive = document.getElementById("btn-status-inactive");
    const inactivePanel = document.getElementById("watchlist-inactive-panel");
    const emptyActive = document.getElementById("watchlist-empty-active");
    const inPersonControls = document.getElementById("inperson-controls-bar");
    const activeIds = ["watchlist-grid", "watchlist-compact", "watchlist-swipe", "watchlist-inperson"];

    if (watchlistStatusTab === "inactive") {
        if (btnActive) {
            btnActive.classList.remove("active");
            btnActive.classList.add("text-[#94A3B8]");
        }
        if (btnInactive) {
            btnInactive.classList.add("active");
            btnInactive.classList.remove("text-[#94A3B8]");
        }
        activeIds.forEach(id => document.getElementById(id)?.classList.add("hidden"));
        if (emptyActive) emptyActive.classList.add("hidden");
        if (inPersonControls) inPersonControls.classList.add("hidden");
        if (inactivePanel) inactivePanel.classList.remove("hidden");
        renderInactiveWatchlist();
    } else {
        if (btnInactive) {
            btnInactive.classList.remove("active");
            btnInactive.classList.add("text-[#94A3B8]");
        }
        if (btnActive) {
            btnActive.classList.add("active");
            btnActive.classList.remove("text-[#94A3B8]");
        }
        if (inactivePanel) inactivePanel.classList.add("hidden");
        if (emptyActive) emptyActive.classList.remove("hidden");
        if (document.getElementById("watchlist-grid") || document.getElementById("watchlist-compact")) {
            setViewMode(activeViewMode || "grid");
        }
    }
}

function _formatInactiveDate(isoStr) {
    if (!isoStr) return "--";
    try {
        const d = new Date(isoStr);
        if (isNaN(d.getTime())) return isoStr;
        return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
    } catch (_) {
        return isoStr;
    }
}

function _reasonBadgeHtml(reason) {
    const r = (reason || "removed").toLowerCase();
    const styles = {
        removed: "bg-[#64748B]/20 text-[#CBD5E1] border-[#64748B]/50",
        acquired: "bg-[#2DD4BF]/15 text-[#2DD4BF] border-[#2DD4BF]/50",
        purchased: "bg-[#00CED1]/15 text-[#00CED1] border-[#00CED1]/50",
        reconciled: "bg-[#C084FC]/15 text-[#C084FC] border-[#C084FC]/50",
    };
    const cls = styles[r] || styles.removed;
    return `<span class="px-1.5 py-0.5 text-[10px] font-mono uppercase font-bold border ${cls}">${escapeHtml(r)}</span>`;
}

function renderInactiveWatchlist() {
    const container = document.getElementById("watchlist-inactive-list");
    if (!container) return;

    const allInactive = getInactiveWatchlistItemsData();
    const searchVal = (document.getElementById("watchlist-search")?.value || "").toLowerCase().trim();
    const reasonFilter = (document.getElementById("inactive-reason-filter")?.value || "all").toLowerCase().trim();

    const filtered = allInactive.filter(item => {
        const name = (item.name || "").toLowerCase();
        const set = (item.set_code || "").toLowerCase();
        const tag = (item.tag || "").toLowerCase();
        const reason = (item.inactivated_reason || "removed").toLowerCase();
        const matchesSearch = !searchVal || name.includes(searchVal) || set.includes(searchVal) || tag.includes(searchVal);
        const matchesReason = reasonFilter === "all" || reason === reasonFilter;
        return matchesSearch && matchesReason;
    });

    updateInactiveCountBadge();
    const headerCounter = document.getElementById("header-assets-counter");
    if (headerCounter && watchlistStatusTab === "inactive") {
        headerCounter.textContent = `[ ${filtered.length} ARCHIVED ]`;
    }

    if (filtered.length === 0) {
        container.innerHTML = `<div class="col-span-full bg-[#1B2230] border border-[#263245] p-8 text-center font-mono text-xs text-[#94A3B8]">
            ${allInactive.length === 0 ? "No inactive watchlist items yet. Removed, acquired, or purchased targets will appear here." : "No inactive items match your current search or reason filter."}
        </div>`;
        return;
    }

    container.innerHTML = filtered.map(item => {
        const hasLow = item.lowest_price !== null && item.lowest_price !== undefined;
        const vps = Array.isArray(item.vendor_prices) ? item.vendor_prices.filter(v => v && v.price > 0) : [];
        const thumbHtml = item.image_uri
            ? `<div class="relative group flex-shrink-0 cursor-pointer" onclick="openCardImageOverlay(this)" data-card-image="${escapeHtml(item.image_uri)}" data-card-name="${escapeHtml(item.name)}" data-card-set="${escapeHtml((item.set_code || "").toUpperCase())}" data-card-number="${escapeHtml(item.collector_number || "")}" data-card-finish="${escapeHtml(item.finish || "")}" title="Click to enlarge ${escapeHtml(item.name)}">
                <img src="${escapeHtml(toScryfallThumb(item.image_uri))}" alt="${escapeHtml(item.name)}" loading="lazy" decoding="async" class="w-16 h-22 object-cover border border-[#263245] bg-[#10141D] opacity-85 hover:opacity-100 transition">
               </div>`
            : `<div class="w-16 h-22 border border-[#263245] bg-[#10141D] flex items-center justify-center text-[10px] text-[#64748B] flex-shrink-0 uppercase font-mono">NO ART</div>`;

        const versionBadge = (item.set_code && item.set_code.toUpperCase() !== "ANY")
            ? `<span class="bg-[#10141D] text-[#94A3B8] border border-[#263245] text-[10px] px-1.5 py-0.5 font-mono uppercase">${escapeHtml(item.set_code)} #${escapeHtml(item.collector_number || "?")}</span>`
            : `<span class="bg-[#3D4F6B]/30 text-[#94A3B8] border border-[#3D4F6B] text-[10px] px-1.5 py-0.5 font-mono uppercase">ANY VERSION</span>`;

        const vendorSnapshotHtml = vps.length > 0
            ? `<div class="mt-2.5 pt-2 border-t border-[#263245]/70 space-y-1 text-[11px] font-mono">
                <div class="text-[10px] text-[#64748B] uppercase font-bold">Last-Known Prices</div>
                ${vps.slice(0, 4).map(vp => `<div class="flex items-center justify-between gap-2 text-[#94A3B8]">
                    <div class="flex items-center gap-1.5 min-w-0 flex-wrap">
                        <span class="truncate">${escapeHtml(vp.vendor_name)}</span>
                        ${vp.seller_key ? renderTcgSellerKeyBadge(vp.seller_key, vp.vendor_name, { compact: true }) : ""}
                    </div>
                    <span class="font-bold flex-shrink-0 ${vp.in_stock ? "text-white" : "text-[#64748B]"}">$${Number(vp.price).toFixed(2)}${vp.in_stock ? "" : " (OOS)"}</span>
                </div>`).join("")}
               </div>`
            : "";

        return `<div id="inactive-card-${item.id}" class="bg-[#1B2230]/85 border border-[#263245] p-4 flex flex-col justify-between font-mono">
            <div>
                <div class="flex items-start space-x-3">
                    ${thumbHtml}
                    <div class="flex-1 min-w-0">
                        <div class="flex items-start justify-between gap-2">
                            <h4 class="font-heading font-bold text-sm text-white truncate" title="${escapeHtml(item.name)}">${escapeHtml(item.name)}</h4>
                            ${_reasonBadgeHtml(item.inactivated_reason)}
                        </div>
                        <div class="flex flex-wrap gap-1.5 mt-1.5 items-center">
                            ${versionBadge}
                            <span class="bg-[#00CED1]/10 text-[#00CED1] border border-[#00CED1]/30 text-[10px] px-1.5 py-0.5 uppercase">${escapeHtml(item.finish || "nonfoil")}</span>
                            ${item.tag ? `<span class="bg-[#9333EA]/20 text-[#C084FC] border border-[#9333EA]/40 text-[10px] px-1.5 py-0.5 uppercase">🏷️ ${escapeHtml(item.tag)}</span>` : ""}
                            ${buildBinderLinkHtml(item, true)}
                        </div>
                        <div class="mt-2 grid grid-cols-2 gap-1.5 bg-[#10141D] border border-[#263245] p-2 text-[11px]">
                            <div>
                                <div class="text-[9px] text-[#64748B] uppercase">Prior Target</div>
                                <div class="font-bold text-white">${item.target_price ? `$${Number(item.target_price).toFixed(2)}` : "None"}</div>
                            </div>
                            <div>
                                <div class="text-[9px] text-[#64748B] uppercase">Last Live Low</div>
                                <div class="font-bold text-[#00CED1]">${hasLow ? `$${Number(item.lowest_price).toFixed(2)}` : "N/A"}</div>
                            </div>
                        </div>
                    </div>
                </div>
                <div class="mt-2.5 flex items-center justify-between text-[10px] text-[#64748B]">
                    <span>Added: ${_formatInactiveDate(item.created_at)}</span>
                    <span>Inactivated: ${_formatInactiveDate(item.inactivated_at)}</span>
                </div>
                ${vendorSnapshotHtml}
            </div>
            <div class="mt-3 pt-2.5 border-t border-[#263245] flex items-center justify-end gap-2 text-xs">
                <button type="button" onclick="reactivateCard(${item.id}, '${escapeHtml(escapeSingleJsQuote(item.name))}')" class="btn-teal px-3 py-1.5 text-[11px] uppercase font-bold">
                    ↺ Reactivate
                </button>
                <button type="button" onclick="purgeInactiveCard(${item.id}, '${escapeHtml(escapeSingleJsQuote(item.name))}')" class="btn-bridge px-2.5 py-1.5 text-[11px] text-[#94A3B8] hover:text-[#FF3358] uppercase font-bold" title="Permanently delete from history">
                    Purge
                </button>
            </div>
        </div>`;
    }).join("");
}

async function reactivateCard(itemId, cardName) {
    try {
        const res = await fetch(`/api/watchlist/reactivate/${itemId}`, { method: "POST" });
        const data = await safeParseJsonResponse(res);
        if (res.ok && data.success) {
            showToast(data.message || `Reactivated "${cardName}".`, "success");
            setTimeout(() => window.location.reload(), 250);
        } else {
            showToast(data.error || "Failed to reactivate target.", "error");
        }
    } catch (err) {
        console.error("Reactivate error:", err);
        showToast("Error reactivating target.", "error");
    }
}

async function purgeInactiveCard(itemId, cardName) {
    if (!confirm(`Permanently delete "${cardName}" from Inactive history?\nThis cannot be undone.`)) {
        return;
    }
    try {
        const res = await fetch(`/api/watchlist/delete/${itemId}?permanent=1`, { method: "DELETE" });
        const data = await safeParseJsonResponse(res);
        if (res.ok) {
            showToast(data.message || `Permanently deleted "${cardName}".`, "success");
            window.__inactiveWatchlistItemsCache = getInactiveWatchlistItemsData().filter(x => Number(x.id) !== Number(itemId));
            updateInactiveCountBadge();
            renderInactiveWatchlist();
        } else {
            showToast(data.error || "Failed to purge target.", "error");
        }
    } catch (err) {
        console.error("Purge error:", err);
        showToast("Error purging target.", "error");
    }
}





