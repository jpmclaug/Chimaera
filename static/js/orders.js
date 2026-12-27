// =========================================================================
// Chimaera // TCGplayer Order & Shipment Tracker Controller
// =========================================================================

let allOrdersData = [];
let currentOrderStatusFilter = "active"; // 'active' | 'ordered' | 'shipped' | 'partial' | 'completed' | 'all'
let currentOrdersViewMode = "packages"; // 'packages' | 'grouped'
let currentOrdersSearch = "";
const expandedOrderIds = new Set();
const selectedBulkOrderIds = new Set();

function ordersStatusBadge(ord) {
    const st = ord.status || "ordered";
    if (st === "completed") {
        return `<span class="px-2 py-0.5 bg-[#10B981]/20 text-[#10B981] border border-[#10B981]/50 text-[10px] font-bold uppercase">✅ Delivered (${escapeHtml(ord.target_binder_name || "Acquired")})</span>`;
    }
    if (st === "partial") {
        return `<span class="px-2 py-0.5 bg-[#A855F7]/20 text-[#C084FC] border border-[#A855F7]/50 text-[10px] font-bold uppercase">🌓 Partial (${ord.received_quantity || 0}/${ord.total_quantity || 0})</span>`;
    }
    if (st === "shipped") {
        return `<span class="px-2 py-0.5 bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/50 text-[10px] font-bold uppercase">🚚 Shipped</span>`;
    }
    return `<span class="px-2 py-0.5 bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/50 text-[10px] font-bold uppercase">📦 Ordered</span>`;
}

function ordersTrackingChip(ord) {
    if (!ord.tracking_number && !ord.tracking_url) return "";
    const carrier = ord.carrier ? `${escapeHtml(ord.carrier)} ` : "";
    const label = ord.tracking_number
        ? `${carrier}${escapeHtml(ord.tracking_number.length > 14 ? ord.tracking_number.slice(-10) : ord.tracking_number)}`
        : `${carrier}Track Package`;
    if (ord.tracking_url) {
        return `<a href="${escapeHtml(ord.tracking_url)}" target="_blank" rel="noopener" onclick="event.stopPropagation()" class="px-2 py-0.5 bg-[#10141D] hover:bg-[#00CED1]/20 text-[#00CED1] border border-[#00CED1]/40 text-[10px] font-mono font-bold transition inline-flex items-center space-x-1" title="Track shipment: ${escapeHtml(ord.tracking_number || ord.tracking_url)}">
            <span>🔗 ${label}</span><span>↗</span>
        </a>`;
    }
    return `<span class="px-2 py-0.5 bg-[#10141D] text-[#00CED1] border border-[#00CED1]/40 text-[10px] font-mono font-bold">🔗 ${label}</span>`;
}

async function loadOrdersDashboard() {
    try {
        const res = await fetch("/api/orders/tcgplayer?status=all&limit=150");
        if (!res.ok) return;
        const data = await res.json();
        allOrdersData = data.orders || [];

        // Update KPI strip
        const setTxt = (id, val) => {
            const el = document.getElementById(id);
            if (el) el.textContent = val;
        };
        setTxt("kpi-ordered-count", data.ordered_count ?? 0);
        setTxt("kpi-shipped-count", (data.shipped_count ?? 0) + (data.partial_count ?? 0));
        setTxt("kpi-transit-cards", data.in_transit_cards_count ?? 0);
        setTxt("kpi-delivered-count", data.completed_count ?? 0);

        const valEl = document.getElementById("kpi-transit-value");
        if (valEl) {
            valEl.textContent = data.in_transit_value > 0 ? `($${Number(data.in_transit_value).toFixed(2)})` : "";
        }

        // Update tab counts
        setTxt("tab-count-active", data.active_orders_count ?? 0);
        setTxt("tab-count-ordered", data.ordered_count ?? 0);
        setTxt("tab-count-shipped", data.shipped_count ?? 0);
        setTxt("tab-count-partial", data.partial_count ?? 0);
        setTxt("tab-count-completed", data.completed_count ?? 0);
        setTxt("tab-count-all", allOrdersData.length);

        // Update duplicate badge
        const dupBadge = document.getElementById("orders-dup-badge");
        const dupBtn = document.getElementById("btn-open-dup-cleanup");
        const dupCount = (data.duplicate_groups_count || 0) + ((data.ordered_binder_excess_qty || 0) > 0 && (data.duplicate_groups_count || 0) === 0 ? 1 : 0);
        if (dupBadge) {
            if (dupCount > 0) {
                dupBadge.textContent = data.duplicate_groups_count > 0 ? data.duplicate_groups_count : "!";
                dupBadge.classList.remove("hidden");
                if (dupBtn) dupBtn.classList.add("border-[#F59E0B]/60", "text-[#F59E0B]");
            } else {
                dupBadge.classList.add("hidden");
                if (dupBtn) dupBtn.classList.remove("border-[#F59E0B]/60", "text-[#F59E0B]");
            }
        }

        // Keep global modal badge synced
        const modalBadge = document.getElementById("tcg-active-orders-badge");
        if (modalBadge) modalBadge.textContent = data.active_orders_count ?? 0;

        // Clean stale bulk selections
        const validActiveIds = new Set(allOrdersData.filter(o => o.is_in_transit).map(o => o.id));
        Array.from(selectedBulkOrderIds).forEach(id => {
            if (!validActiveIds.has(id)) selectedBulkOrderIds.delete(id);
        });
        updateBulkSelectionBar();
        renderOrdersList();
    } catch (err) {
        console.error("Failed to load orders dashboard:", err);
    }
}

window.refreshOrdersPage = loadOrdersDashboard;

function setOrderStatusFilter(status) {
    currentOrderStatusFilter = status;
    document.querySelectorAll(".orders-tab-btn").forEach(btn => {
        const isActive = btn.dataset.status === status;
        btn.className = isActive
            ? "orders-tab-btn px-2.5 py-1.5 text-[11px] font-mono font-bold uppercase bg-[#00CED1] text-slate-950 flex-shrink-0 transition"
            : "orders-tab-btn px-2.5 py-1.5 text-[11px] font-mono font-bold uppercase bg-[#10141D] text-[#94A3B8] border border-[#263245] hover:text-white flex-shrink-0 transition";
    });
    renderOrdersList();
}

function setOrdersViewMode(mode) {
    currentOrdersViewMode = mode === "grouped" ? "grouped" : "packages";
    const btnPkg = document.getElementById("btn-view-packages");
    const btnGrp = document.getElementById("btn-view-grouped");
    if (btnPkg && btnGrp) {
        if (currentOrdersViewMode === "packages") {
            btnPkg.className = "px-2.5 py-1 bg-[#222B3D] text-white font-bold uppercase transition";
            btnGrp.className = "px-2.5 py-1 text-[#94A3B8] hover:text-white font-bold uppercase transition";
        } else {
            btnPkg.className = "px-2.5 py-1 text-[#94A3B8] hover:text-white font-bold uppercase transition";
            btnGrp.className = "px-2.5 py-1 bg-[#222B3D] text-white font-bold uppercase transition";
        }
    }
    renderOrdersList();
}

function handleOrdersSearchInput() {
    const input = document.getElementById("orders-search-input");
    const clearBtn = document.getElementById("btn-orders-clear-search");
    currentOrdersSearch = (input ? input.value : "").trim().toLowerCase();
    if (clearBtn) {
        clearBtn.classList.toggle("hidden", !currentOrdersSearch);
    }
    renderOrdersList();
}

function clearOrdersSearch() {
    const input = document.getElementById("orders-search-input");
    if (input) input.value = "";
    handleOrdersSearchInput();
}

function getFilteredOrders() {
    return allOrdersData.filter(ord => {
        if (currentOrderStatusFilter === "active" && !ord.is_in_transit) return false;
        if (["ordered", "shipped", "partial", "completed"].includes(currentOrderStatusFilter) && ord.status !== currentOrderStatusFilter) {
            return false;
        }
        if (currentOrdersSearch) {
            const hay = `${ord.order_number || ""} ${ord.parent_order_number || ""} ${ord.seller_summary || ""} ${ord.tracking_number || ""} ${ord.carrier || ""}`.toLowerCase();
            const cardMatch = (ord.items || []).some(it =>
                `${it.card_name || it.raw_name || ""} ${it.set_name || ""}`.toLowerCase().includes(currentOrdersSearch)
            );
            if (!hay.includes(currentOrdersSearch) && !cardMatch) return false;
        }
        return true;
    });
}

function toggleOrderExpand(orderId) {
    if (expandedOrderIds.has(orderId)) {
        expandedOrderIds.delete(orderId);
    } else {
        expandedOrderIds.add(orderId);
    }
    renderOrdersList();
}

function toggleBulkOrderSelect(orderId, checked) {
    if (checked) {
        selectedBulkOrderIds.add(orderId);
    } else {
        selectedBulkOrderIds.delete(orderId);
    }
    updateBulkSelectionBar();
}

function clearBulkOrderSelection() {
    selectedBulkOrderIds.clear();
    updateBulkSelectionBar();
    renderOrdersList();
}

function updateBulkSelectionBar() {
    const bar = document.getElementById("orders-bulk-bar");
    const cnt = document.getElementById("orders-bulk-count");
    if (!bar || !cnt) return;
    if (selectedBulkOrderIds.size > 0) {
        cnt.textContent = `${selectedBulkOrderIds.size} selected`;
        bar.classList.remove("hidden");
    } else {
        bar.classList.add("hidden");
    }
}

function renderSinglePackageCard(ord) {
    const isExpanded = expandedOrderIds.has(ord.id);
    const isCompleted = ord.status === "completed";
    const isPartial = ord.status === "partial";
    const isShipped = ord.status === "shipped";
    const isCheckedBulk = selectedBulkOrderIds.has(ord.id);
    const totalQty = ord.total_quantity || 0;
    const recQty = ord.received_quantity || 0;
    const pct = totalQty > 0 ? Math.round((recQty / totalQty) * 100) : 0;

    let borderClass = "border-[#F59E0B]/40";
    if (isCompleted) borderClass = "border-[#263245]";
    else if (isPartial) borderClass = "border-[#A855F7]/50";
    else if (isShipped) borderClass = "border-[#00CED1]/50";

    const priceChip = ord.total_price !== null && ord.total_price !== undefined
        ? `<span class="text-[11px] font-mono text-[#10B981] font-bold">$${Number(ord.total_price).toFixed(2)}</span>`
        : "";

    const bulkCheckHtml = !isCompleted
        ? `<input type="checkbox" ${isCheckedBulk ? "checked" : ""} onclick="event.stopPropagation(); toggleBulkOrderSelect(${ord.id}, this.checked)" class="w-4 h-4 text-[#00CED1] bg-[#10141D] border-[#263245] cursor-pointer flex-shrink-0" title="Select for bulk delivery">`
        : "";

    const quickDeliverBtn = !isCompleted
        ? `<button type="button" onclick="event.stopPropagation(); completeOrderFromTracker(${ord.id})" class="px-2.5 py-1 bg-[#10B981]/15 hover:bg-[#10B981] text-[#10B981] hover:text-slate-950 border border-[#10B981]/50 text-[11px] font-mono font-bold uppercase transition flex-shrink-0">
                ✓ Deliver
           </button>`
        : "";

    const progressBarHtml = isPartial
        ? `<div class="order-progress-track mt-2"><div class="order-progress-fill" style="width: ${pct}%"></div></div>`
        : "";

    const itemsRowsHtml = (ord.items || []).map((it, idx) => {
        const qty = it.quantity || 1;
        const isRec = Boolean(it.received);
        const cardTitle = it.card_name || it.raw_name || "Unknown Card";
        const finishBadge = it.finish && it.finish !== "nonfoil"
            ? `<span class="px-1 py-0.2 bg-[#F59E0B]/15 text-[#F59E0B] border border-[#F59E0B]/40 text-[9px] uppercase font-bold">${escapeHtml(it.finish)}</span>`
            : "";
        const priceTxt = it.price !== null && it.price !== undefined
            ? `<span class="text-[#10B981] font-bold">$${Number(it.price).toFixed(2)}</span>`
            : "";
        const recBinderBadge = isRec && it.received_binder
            ? `<span class="text-[9px] px-1.5 py-0.2 bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/40">In ${escapeHtml(it.received_binder)}</span>`
            : "";

        return `
            <div class="flex items-center justify-between gap-2 py-1.5 px-2 bg-[#10141D] border border-[#263245]/70 text-xs font-mono ${isRec ? "order-item-received" : ""}">
                <div class="flex items-center space-x-2.5 min-w-0">
                    <input type="checkbox" ${isRec ? "checked" : ""} onchange="toggleCardReceived(${ord.id}, ${idx}, ${qty}, this.checked)"
                        class="w-4 h-4 text-[#10B981] bg-[#1B2230] border-[#263245] cursor-pointer flex-shrink-0" title="Mark card received into binder">
                    <span class="text-[#10B981] font-bold flex-shrink-0">${qty}x</span>
                    <div class="min-w-0">
                        <div class="flex items-center space-x-1.5 flex-wrap">
                            <a href="/inventory?q=${encodeURIComponent(cardTitle)}" class="order-item-name text-white hover:text-[#00CED1] font-bold truncate transition">${escapeHtml(cardTitle)}</a>
                            ${finishBadge}
                            ${recBinderBadge}
                        </div>
                        <div class="text-[10px] text-[#64748B] truncate">
                            ${escapeHtml(it.set_name || "MTG")}${it.condition ? " • " + escapeHtml(it.condition) : ""}
                        </div>
                    </div>
                </div>
                <div class="flex items-center space-x-2 flex-shrink-0 text-[11px]">
                    <a href="/add-evaluator?card=${encodeURIComponent(cardTitle)}" class="px-1.5 py-0.5 bg-[#1B2230] hover:bg-[#00CED1]/20 text-[#00CED1] border border-[#263245] hover:border-[#00CED1]/50 text-[10px] font-bold uppercase transition" title="Evaluate ${escapeHtml(cardTitle)} for your Commander decks">🧠 Eval</a>
                    ${priceTxt}
                </div>
            </div>
        `;
    }).join("");

    const trackingEditRow = !isCompleted
        ? `
            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 bg-[#10141D] border border-[#263245] p-2 text-[11px] font-mono">
                <div class="flex items-center space-x-2 flex-wrap gap-y-1">
                    <span class="text-[#94A3B8] uppercase font-bold">Tracking:</span>
                    ${ord.tracking_number ? ordersTrackingChip(ord) : `<span class="text-[#64748B]">None attached</span>`}
                    <button type="button" onclick="toggleInlineTrackingForm(${ord.id})" class="text-[#00CED1] hover:underline text-[10px]">
                        ${ord.tracking_number ? "Edit" : "+ Add Tracking"}
                    </button>
                </div>
                <div id="tracking-form-${ord.id}" class="hidden flex flex-wrap items-center gap-1.5">
                    <select id="track-carrier-${ord.id}" class="bg-[#1B2230] border border-[#263245] text-white px-1.5 py-1 text-[11px]">
                        <option value="USPS" ${ord.carrier === "USPS" ? "selected" : ""}>USPS</option>
                        <option value="UPS" ${ord.carrier === "UPS" ? "selected" : ""}>UPS</option>
                        <option value="FedEx" ${ord.carrier === "FedEx" ? "selected" : ""}>FedEx</option>
                        <option value="DHL" ${ord.carrier === "DHL" ? "selected" : ""}>DHL</option>
                    </select>
                    <input type="text" id="track-num-${ord.id}" value="${escapeHtml(ord.tracking_number || "")}" placeholder="Tracking #"
                        class="bg-[#1B2230] border border-[#263245] text-white px-2 py-1 text-[11px] w-40 focus:border-[#00CED1]">
                    <button type="button" onclick="saveOrderTracking(${ord.id})" class="px-2 py-1 bg-[#00CED1] text-slate-950 font-bold uppercase text-[10px]">Save</button>
                </div>
            </div>
        `
        : "";

    const expandedHtml = isExpanded
        ? `
            <div class="pt-2.5 border-t border-[#263245] space-y-2.5">
                ${trackingEditRow}
                <div class="space-y-1">
                    <div class="flex items-center justify-between text-[10px] font-mono text-[#94A3B8] uppercase">
                        <span>Arrival Checklist (check cards to move into binder)</span>
                        <span>${recQty}/${totalQty} received</span>
                    </div>
                    <div class="space-y-1">
                        ${itemsRowsHtml}
                    </div>
                </div>
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 pt-2 border-t border-[#263245]/70 font-mono text-xs">
                    <div class="flex items-center space-x-2">
                        ${!isCompleted ? `
                            <span class="text-[11px] text-[#94A3B8]">Binder:</span>
                            <input type="text" id="ord-binder-${ord.id}" list="orders-binder-datalist" value="${escapeHtml(ord.target_binder_name || "Acquired")}"
                                class="bg-[#10141D] border border-[#263245] text-white px-2 py-1 text-[11px] w-32 focus:border-[#10B981]">
                            <button type="button" onclick="completeOrderFromTracker(${ord.id})" class="px-3 py-1 bg-[#10B981] hover:bg-[#059669] text-slate-950 font-bold text-[11px] uppercase transition">
                                ✓ Mark All Delivered
                            </button>
                        ` : `<span class="text-[11px] text-[#10B981]">Delivered ${ord.completed_at ? new Date(ord.completed_at).toLocaleDateString() : ""} → ${escapeHtml(ord.target_binder_name || "Acquired")}</span>`}
                    </div>
                    <button type="button" onclick="deleteOrderFromTracker(${ord.id})" class="text-[11px] text-[#64748B] hover:text-[#FF3358] self-end sm:self-auto">
                        🗑 Delete Order
                    </button>
                </div>
            </div>
        `
        : "";

    return `
        <div class="bg-[#1B2230] border ${borderClass} p-3 transition" id="order-card-${ord.id}">
            <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 cursor-pointer select-none" onclick="toggleOrderExpand(${ord.id})">
                <div class="flex items-start sm:items-center space-x-2.5 min-w-0">
                    ${bulkCheckHtml}
                    <div class="min-w-0 flex-1">
                        <div class="flex items-center flex-wrap gap-1.5 font-mono">
                            ${ordersStatusBadge(ord)}
                            <span class="text-sm font-bold text-white truncate">🏪 ${escapeHtml(ord.seller_summary || "TCGplayer Seller")}</span>
                            <span class="text-[11px] text-[#94A3B8] bg-[#10141D] border border-[#263245] px-1.5 py-0.2">#${escapeHtml(ord.order_number)}</span>
                            ${ordersTrackingChip(ord)}
                        </div>
                        <div class="flex items-center flex-wrap gap-2 text-[11px] font-mono text-[#94A3B8] mt-1">
                            <span>📅 ${escapeHtml(ord.order_date_str || "Unknown Date")}</span>
                            <span>•</span>
                            <span class="text-white font-bold">${totalQty} card${totalQty === 1 ? "" : "s"}</span>
                            ${priceChip ? `<span>•</span>${priceChip}` : ""}
                            ${ord.source === "gmail_imap" ? `<span class="text-[10px] text-[#64748B]">• Gmail</span>` : ""}
                        </div>
                        ${progressBarHtml}
                    </div>
                </div>
                <div class="flex items-center space-x-2 self-end sm:self-center flex-shrink-0">
                    ${quickDeliverBtn}
                    <span class="text-[#94A3B8] hover:text-white p-1 inline-flex items-center" title="${isExpanded ? "Collapse" : "Expand cards"}">
                        <svg class="w-4 h-4 order-chevron ${isExpanded ? "open" : ""}" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M19 9l-7 7-7-7"></path>
                        </svg>
                    </span>
                </div>
            </div>
            ${expandedHtml}
        </div>
    `;
}

function renderOrdersList() {
    const container = document.getElementById("orders-list-container");
    if (!container) return;

    const filtered = getFilteredOrders();
    if (filtered.length === 0) {
        container.innerHTML = `
            <div class="p-8 text-center text-xs font-mono text-[#94A3B8] bg-[#1B2230] border border-[#263245] space-y-2">
                <div>No TCGplayer packages match the current filter.</div>
                <div>
                    <button type="button" onclick="openTcgPurchaseModal('gmail')" class="text-[#00CED1] hover:underline font-bold">⚡ Scan Gmail for Orders</button>
                    <span class="mx-2 text-[#64748B]">•</span>
                    <button type="button" onclick="setOrderStatusFilter('all'); clearOrdersSearch();" class="text-[#94A3B8] hover:text-white underline">Show All Orders</button>
                </div>
            </div>
        `;
        return;
    }

    if (currentOrdersViewMode === "grouped") {
        const groupsMap = new Map();
        filtered.forEach(ord => {
            const pKey = (ord.parent_order_number || ord.order_number || `ORD-${ord.id}`).toUpperCase();
            if (!groupsMap.has(pKey)) groupsMap.set(pKey, []);
            groupsMap.get(pKey).push(ord);
        });

        let html = "";
        groupsMap.forEach((pkgs, parentNum) => {
            const totalCards = pkgs.reduce((s, p) => s + (p.total_quantity || 0), 0);
            const activeCnt = pkgs.filter(p => p.is_in_transit).length;
            const dateStr = pkgs[0]?.order_date_str || "";
            html += `
                <div class="bg-[#10141D] border border-[#263245] p-3 space-y-2.5">
                    <div class="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-[#263245] font-mono text-xs">
                        <div class="flex items-center space-x-2">
                            <span class="text-[#00CED1] font-bold">ORDER #${escapeHtml(parentNum)}</span>
                            <span class="text-[#94A3B8] text-[11px]">${escapeHtml(dateStr)}</span>
                        </div>
                        <div class="flex items-center space-x-2 text-[11px]">
                            <span class="px-2 py-0.5 bg-[#1B2230] border border-[#263245] text-white">${pkgs.length} package${pkgs.length === 1 ? "" : "s"}</span>
                            <span class="px-2 py-0.5 bg-[#1B2230] border border-[#263245] text-[#10B981] font-bold">${totalCards} card${totalCards === 1 ? "" : "s"}</span>
                            ${activeCnt > 0 ? `<span class="px-2 py-0.5 bg-[#F59E0B]/15 border border-[#F59E0B]/40 text-[#F59E0B] font-bold">${activeCnt} active</span>` : ""}
                        </div>
                    </div>
                    <div class="space-y-2">
                        ${pkgs.map(p => renderSinglePackageCard(p)).join("")}
                    </div>
                </div>
            `;
        });
        container.innerHTML = html;
        return;
    }

    container.innerHTML = filtered.map(ord => renderSinglePackageCard(ord)).join("");
}

async function toggleCardReceived(orderId, itemIndex, qty, isChecked) {
    const binderInput = document.getElementById(`ord-binder-${orderId}`);
    const ord = allOrdersData.find(o => o.id === orderId);
    const binderName = (binderInput ? binderInput.value.trim() : "") || (ord?.target_binder_name) || "Acquired";

    try {
        const res = await fetch(`/api/orders/tcgplayer/${orderId}/receive-items`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                binder_name: binderName,
                items: [{ index: itemIndex, received_qty: isChecked ? qty : 0 }],
            }),
        });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.error || "Failed to update card arrival.", "error");
            await loadOrdersDashboard();
            return;
        }
        if (isChecked) {
            showToast(`Moved ${data.moved_to_binder_qty || qty} card(s) to "${binderName}"`, "success");
        } else {
            showToast(`Reverted ${data.reverted_to_ordered_qty || qty} card(s) to "Ordered"`, "info");
        }
        await loadOrdersDashboard();
    } catch (err) {
        showToast("Network error updating card receipt.", "error");
        await loadOrdersDashboard();
    }
}

async function completeOrderFromTracker(orderId) {
    const binderInput = document.getElementById(`ord-binder-${orderId}`);
    const ord = allOrdersData.find(o => o.id === orderId);
    const binderName = (binderInput ? binderInput.value.trim() : "") || (ord?.target_binder_name) || "Acquired";

    try {
        const res = await fetch(`/api/orders/tcgplayer/${orderId}/complete`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ binder_name: binderName }),
        });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.error || "Failed to complete order.", "error");
            return;
        }
        selectedBulkOrderIds.delete(orderId);
        showToast(data.message || "Order marked delivered!", "success");
        await loadOrdersDashboard();
    } catch (err) {
        showToast("Network error completing order.", "error");
    }
}

async function bulkCompleteSelectedOrders() {
    if (selectedBulkOrderIds.size === 0) return;
    const binderInput = document.getElementById("orders-bulk-binder");
    const binderName = binderInput ? binderInput.value.trim() || "Acquired" : "Acquired";

    try {
        const res = await fetch("/api/orders/tcgplayer/bulk-complete", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                order_ids: Array.from(selectedBulkOrderIds),
                binder_name: binderName,
            }),
        });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.error || "Failed bulk completion.", "error");
            return;
        }
        selectedBulkOrderIds.clear();
        showToast(data.message || "Selected orders marked delivered!", "success");
        await loadOrdersDashboard();
    } catch (err) {
        showToast("Network error during bulk completion.", "error");
    }
}

function toggleInlineTrackingForm(orderId) {
    const form = document.getElementById(`tracking-form-${orderId}`);
    if (form) form.classList.toggle("hidden");
}

async function saveOrderTracking(orderId) {
    const carrier = document.getElementById(`track-carrier-${orderId}`)?.value || "USPS";
    const trackingNumber = document.getElementById(`track-num-${orderId}`)?.value?.trim() || "";
    try {
        const res = await fetch(`/api/orders/tcgplayer/${orderId}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ carrier, tracking_number: trackingNumber }),
        });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.error || "Failed saving tracking.", "error");
            return;
        }
        showToast("Tracking info saved!", "success");
        await loadOrdersDashboard();
    } catch (err) {
        showToast("Network error saving tracking.", "error");
    }
}

async function deleteOrderFromTracker(orderId) {
    if (!confirm("Delete this order record? (Unreceived cards in transit will also be removed from your 'Ordered' binder.)")) {
        return;
    }
    try {
        const res = await fetch(`/api/orders/tcgplayer/${orderId}`, { method: "DELETE" });
        const data = await res.json();
        if (!res.ok) {
            showToast(data.error || "Failed deleting order.", "error");
            return;
        }
        selectedBulkOrderIds.delete(orderId);
        expandedOrderIds.delete(orderId);
        showToast(data.message || "Order deleted.", "success");
        await loadOrdersDashboard();
    } catch (err) {
        showToast("Network error deleting order.", "error");
    }
}

// =========================================================================
// Duplicate Cleanup & Ordered Binder Reconciliation Modal
// =========================================================================
async function openDuplicateCleanupModal() {
    const modal = document.getElementById("modal-dup-cleanup");
    const body = document.getElementById("dup-cleanup-body");
    const execBtn = document.getElementById("btn-execute-dup-cleanup");
    if (!modal || !body) return;

    modal.classList.remove("hidden");
    lockBody();
    body.innerHTML = `<div class="p-4 text-center text-[#94A3B8]">Scanning orders &amp; "Ordered" binder for duplicates...</div>`;

    try {
        const res = await fetch("/api/orders/tcgplayer/duplicates");
        const data = await res.json();
        if (!res.ok) {
            body.innerHTML = `<div class="p-3 text-[#FF3358] bg-[#10141D] border border-[#DC143C]/40">${escapeHtml(data.error || "Failed scanning duplicates.")}</div>`;
            return;
        }

        const groups = data.duplicate_groups || [];
        const hasBinderDrift = (data.ordered_binder_excess_qty || 0) > 0 || (data.ordered_binder_missing_qty || 0) > 0;

        if (groups.length === 0 && !hasBinderDrift) {
            body.innerHTML = `
                <div class="p-5 text-center bg-[#10141D] border border-[#10B981]/40 text-[#10B981] space-y-1">
                    <div class="text-sm font-bold uppercase">✓ All Clean</div>
                    <div class="text-[#94A3B8]">No duplicate orders or "Ordered" binder discrepancies detected.</div>
                </div>
            `;
            if (execBtn) execBtn.disabled = true;
            return;
        }

        if (execBtn) execBtn.disabled = false;
        let html = `
            <div class="bg-[#10141D] border border-[#263245] p-3 grid grid-cols-2 sm:grid-cols-3 gap-2">
                <div>
                    <div class="text-[10px] text-[#94A3B8] uppercase">Duplicate Orders</div>
                    <div class="text-base font-bold text-[#F59E0B]">${data.orders_to_remove_count || 0} to remove</div>
                </div>
                <div>
                    <div class="text-[10px] text-[#94A3B8] uppercase">"Ordered" Binder Actual</div>
                    <div class="text-base font-bold text-white">${data.ordered_binder_actual_qty || 0} cards</div>
                </div>
                <div>
                    <div class="text-[10px] text-[#94A3B8] uppercase">Expected In-Transit</div>
                    <div class="text-base font-bold text-[#10B981]">${data.ordered_binder_expected_qty || 0} cards</div>
                </div>
            </div>
        `;

        if (groups.length > 0) {
            html += `<div class="space-y-2">` + groups.map(g => {
                const keep = g.keep_order;
                const remList = g.remove_orders || [];
                return `
                    <div class="bg-[#10141D] border border-[#F59E0B]/40 p-2.5 space-y-1.5">
                        <div class="text-[10px] text-[#F59E0B] font-bold uppercase">${escapeHtml(g.reason_label || "Duplicate Group")}</div>
                        <div class="text-[11px] text-[#10B981]">
                            ✓ KEEP: #${escapeHtml(keep.order_number)} • ${escapeHtml(keep.seller_summary)} (${keep.total_quantity} cards, ${escapeHtml(keep.status)})
                        </div>
                        ${remList.map(r => `
                            <div class="text-[11px] text-[#FF3358]">
                                ✕ REMOVE: #${escapeHtml(r.order_number)} • ${escapeHtml(r.seller_summary)} (${r.total_quantity} cards, ${escapeHtml(r.status)})
                            </div>
                        `).join("")}
                    </div>
                `;
            }).join("") + `</div>`;
        }

        if (hasBinderDrift) {
            html += `
                <div class="bg-[#10141D] border border-[#00CED1]/40 p-2.5 text-[11px] text-[#00CED1]">
                    "Ordered" binder adjustment: -${data.ordered_binder_excess_qty || 0} excess / +${data.ordered_binder_missing_qty || 0} missing cards to match active orders.
                </div>
            `;
        }

        body.innerHTML = html;
    } catch (err) {
        body.innerHTML = `<div class="p-3 text-[#FF3358]">Network error scanning duplicates.</div>`;
    }
}

function closeDuplicateCleanupModal() {
    const modal = document.getElementById("modal-dup-cleanup");
    if (modal) {
        modal.classList.add("hidden");
        unlockBody();
    }
}

async function executeDuplicateCleanup() {
    const execBtn = document.getElementById("btn-execute-dup-cleanup");
    const reconcile = document.getElementById("chk-reconcile-ordered-binder")?.checked ?? true;
    if (execBtn) execBtn.disabled = true;

    try {
        const res = await fetch("/api/orders/tcgplayer/duplicates/cleanup", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reconcile_ordered_binder: reconcile }),
        });
        const data = await res.json();
        if (execBtn) execBtn.disabled = false;
        if (!res.ok) {
            showToast(data.error || "Failed cleaning duplicates.", "error");
            return;
        }
        closeDuplicateCleanupModal();
        showToast(data.message || "Duplicate orders cleaned up!", "success");
        await loadOrdersDashboard();
    } catch (err) {
        if (execBtn) execBtn.disabled = false;
        showToast("Network error cleaning duplicates.", "error");
    }
}

function initOrdersFromUrl() {
    const params = new URLSearchParams(window.location.search || "");
    const statusParam = (params.get("status") || "").trim().toLowerCase();
    if (["all", "active", "ordered", "shipped", "partial", "completed"].includes(statusParam)) {
        currentOrderStatusFilter = statusParam;
        if (typeof setOrderStatusFilter === "function") {
            setOrderStatusFilter(statusParam);
        }
    }
    const q = (params.get("q") || params.get("card") || "").trim();
    if (q) {
        const input = document.getElementById("orders-search-input");
        if (input) input.value = q;
        currentOrdersSearch = q.toLowerCase();
        const clearBtn = document.getElementById("btn-clear-orders-search");
        if (clearBtn) clearBtn.classList.remove("hidden");
        return true;
    }
    return false;
}

document.addEventListener("DOMContentLoaded", async () => {
    const hasUrlQuery = initOrdersFromUrl();
    await loadOrdersDashboard();
    if (hasUrlQuery) {
        const matched = getFilteredOrders();
        if (matched.length > 0 && matched.length <= 3) {
            matched.forEach(o => expandedOrderIds.add(o.id));
            renderOrdersList();
        }
    }
});
