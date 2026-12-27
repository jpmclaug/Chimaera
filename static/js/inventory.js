let currentUploadTab = 'gdrive';
let selectedFile = null;
let pickedDriveFile = null;
let driveAccessToken = null;
let pickerApiLoaded = false;
let pickerLoadPromise = null;
let activeDrivePicker = null;
let isUploading = false;
let inAppDriveFiles = [];
let inAppDriveSearchTimer = null;

const DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive.file';
const DRIVE_PICKER_MIME_TYPES = 'text/csv,text/comma-separated-values,application/csv,text/x-csv,application/vnd.ms-excel,text/plain,application/vnd.google-apps.spreadsheet';
const SHARE_CACHE_NAME = 'chimaera-share-temp';
const MAX_UPLOAD_BYTES = 32 * 1024 * 1024;
const MOBILE_PICKER_BASE_WIDTH = 580;
let pickerViewportCleanup = null;
const BLOCKED_NON_CSV_EXTS = [
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.heic', '.svg',
    '.pdf', '.zip', '.rar', '.7z', '.tar', '.gz',
    '.mp4', '.mov', '.avi', '.mkv', '.mp3', '.wav',
    '.exe', '.apk', '.dmg', '.xlsx', '.xls', '.docx', '.doc'
];

function setUploadInlineNotice(message, level = 'error') {
    const el = document.getElementById('uploadInlineNotice');
    if (!el) return;
    if (!message) {
        el.classList.add('hidden');
        el.innerText = '';
        return;
    }
    el.className = 'p-3 text-xs font-mono leading-relaxed border';
    if (level === 'info') {
        el.classList.add('bg-cyan-950/30', 'border-cyan-500/40', 'text-cyan-200');
    } else if (level === 'success') {
        el.classList.add('bg-[#10B981]/15', 'border-[#10B981]/50', 'text-[#6EE7B7]');
    } else {
        el.classList.add('bg-[#DC143C]/15', 'border-[#DC143C]/60', 'text-[#FCA5A5]');
    }
    el.innerText = message;
    el.classList.remove('hidden');
}

function updateStartUploadButtonState() {
    const btn = document.getElementById('btnStartUpload');
    if (!btn || isUploading) return;
    let ready = false;
    if (currentUploadTab === 'gdrive') {
        const linkVal = (document.getElementById('driveShareLinkInput')?.value || '').trim();
        ready = Boolean(
            (pickedDriveFile && (pickedDriveFile.source === 'session' || driveAccessToken)) ||
            linkVal
        );
    } else {
        ready = Boolean(selectedFile);
    }
    if (ready) {
        btn.removeAttribute('disabled');
    } else {
        btn.setAttribute('disabled', 'true');
    }
}

function handleDriveShareLinkInput() {
    updateStartUploadButtonState();
}

function switchUploadTab(tab) {
    currentUploadTab = tab;
    const gdriveBtn = document.getElementById('tabBtnGdrive');
    const fileBtn = document.getElementById('tabBtnFile');
    const gdrivePanel = document.getElementById('gdriveTabPanel');
    const filePanel = document.getElementById('fileTabPanel');

    if (tab === 'gdrive') {
        gdriveBtn.classList.add('border-[#10B981]', 'text-[#10B981]');
        gdriveBtn.classList.remove('border-transparent', 'text-[#94A3B8]');
        fileBtn.classList.remove('border-[#10B981]', 'text-[#10B981]');
        fileBtn.classList.add('border-transparent', 'text-[#94A3B8]');
        gdrivePanel.classList.remove('hidden');
        filePanel.classList.add('hidden');
    } else {
        fileBtn.classList.add('border-[#10B981]', 'text-[#10B981]');
        fileBtn.classList.remove('border-transparent', 'text-[#94A3B8]');
        gdriveBtn.classList.remove('border-[#10B981]', 'text-[#10B981]');
        gdriveBtn.classList.add('border-transparent', 'text-[#94A3B8]');
        filePanel.classList.remove('hidden');
        gdrivePanel.classList.add('hidden');
    }
    updateStartUploadButtonState();
}

function ensurePickerLoaded() {
    if (pickerApiLoaded && window.google && window.google.picker) {
        return Promise.resolve();
    }
    if (pickerLoadPromise) return pickerLoadPromise;
    if (!window.gapi) {
        return Promise.reject(new Error('Google API script not loaded yet. Please try again.'));
    }
    pickerLoadPromise = new Promise((resolve, reject) => {
        window.gapi.load('picker', {
            callback: () => {
                pickerApiLoaded = true;
                resolve();
            },
            onerror: () => {
                pickerLoadPromise = null;
                reject(new Error('Failed to load Google Picker.'));
            }
        });
    });
    return pickerLoadPromise;
}

function requestDriveToken(silent) {
    const cfg = window.CHIMERA_DRIVE_PICKER || {};
    return new Promise((resolve, reject) => {
        if (!cfg.configured || !cfg.clientId) {
            return reject(new Error('Google Drive Picker is not configured on the server.'));
        }
        if (!window.google || !window.google.accounts || !window.google.accounts.oauth2) {
            return reject(new Error('Google Identity script not loaded yet. Please try again.'));
        }
        const tokenClient = window.google.accounts.oauth2.initTokenClient({
            client_id: cfg.clientId,
            scope: DRIVE_SCOPE,
            hint: cfg.loginHint || undefined,
            callback: (resp) => {
                if (resp && resp.access_token) resolve(resp.access_token);
                else reject(new Error((resp && (resp.error_description || resp.error)) || 'Google Drive authorization cancelled.'));
            },
            error_callback: (err) => reject(new Error((err && (err.message || err.type)) || 'Google auth popup blocked or closed.'))
        });
        tokenClient.requestAccessToken({ prompt: silent ? '' : 'consent' });
    });
}

function setPickedDriveFile(doc) {
    const docEnum = window.google && window.google.picker && window.google.picker.Document;
    const id = doc && (doc.id || (docEnum && doc[docEnum.ID]));
    const name = (doc && (doc.name || (docEnum && doc[docEnum.NAME]))) || 'Drive CSV';
    if (!id) {
        showToast('Could not read the selected Google Drive file ID. Please try again.', 'error');
        return;
    }
    pickedDriveFile = { id, name };
    if (currentUploadTab !== 'gdrive') {
        switchUploadTab('gdrive');
    }
    const nameEl = document.getElementById('selectedDriveFileName');
    const infoEl = document.getElementById('selectedDriveFileInfo');
    if (nameEl) nameEl.innerText = pickedDriveFile.name;
    if (infoEl) infoEl.classList.remove('hidden');
    setUploadInlineNotice(`✓ Selected "${name}" from Google Drive — tap Start Ingestion below to sync.`, 'success');
    updateStartUploadButtonState();
    showToast(`Selected "${name}" — tap Start Ingestion to sync.`, 'success');
    document.getElementById('btnStartUpload')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function clearPickedDriveFile() {
    pickedDriveFile = null;
    driveAccessToken = null;
    const infoEl = document.getElementById('selectedDriveFileInfo');
    if (infoEl) infoEl.classList.add('hidden');
    document.querySelectorAll('#inAppDriveFileList [data-drive-idx]').forEach((el) => {
        el.classList.remove('bg-[#10B981]/15', 'border-l-2', 'border-[#10B981]');
    });
    setUploadInlineNotice('');
    updateStartUploadButtonState();
}

function openInAppDriveBrowser() {
    setUploadInlineNotice('');
    const cfg = window.CHIMERA_DRIVE_PICKER || {};
    if (!cfg.driveOauthConfigured) {
        setUploadInlineNotice('In-app Google Drive browser is not configured on this server. Paste a Google Drive share link below or use Local File Upload.', 'error');
        return;
    }
    if (!cfg.driveOauthConnected) {
        window.location.assign('/auth/google-drive');
        return;
    }
    const browserEl = document.getElementById('inAppDriveBrowser');
    if (browserEl) browserEl.classList.remove('hidden');
    loadInAppDriveFiles();
}

function handleInAppDriveSearch() {
    clearTimeout(inAppDriveSearchTimer);
    inAppDriveSearchTimer = setTimeout(() => {
        loadInAppDriveFiles();
    }, 300);
}

function formatDriveFileSize(bytesVal) {
    const n = Number(bytesVal);
    if (!n || Number.isNaN(n)) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

async function loadInAppDriveFiles() {
    const listEl = document.getElementById('inAppDriveFileList');
    if (!listEl) return;

    const q = (document.getElementById('inAppDriveSearch')?.value || '').trim();
    const showAll = Boolean(document.getElementById('inAppDriveShowAll')?.checked);

    listEl.innerHTML = `
        <div class="p-4 text-center text-xs font-mono text-[#10B981] flex items-center justify-center gap-2">
            <span class="inline-block animate-spin">⟳</span>
            <span>Loading Google Drive files...</span>
        </div>
    `;

    try {
        const params = new URLSearchParams();
        if (q) params.set('q', q);
        if (showAll) params.set('all', '1');
        const resp = await fetch(`/api/inventory/drive-files?${params.toString()}`);
        const data = await resp.json().catch(() => null);

        if (data && data.needs_auth && data.auth_url) {
            if (window.CHIMERA_DRIVE_PICKER) window.CHIMERA_DRIVE_PICKER.driveOauthConnected = false;
            window.location.assign(data.auth_url);
            return;
        }

        if (!resp.ok || !data || data.error) {
            const errMsg = (data && data.error) || `Failed to load Google Drive files (HTTP ${resp.status}).`;
            setUploadInlineNotice(errMsg, 'error');
            listEl.innerHTML = `
                <div class="p-4 text-center text-xs font-mono text-[#FCA5A5] space-y-2">
                    <div>${escapeHtml(errMsg)}</div>
                    <button type="button" onclick="loadInAppDriveFiles()" class="underline text-[#10B981]">Retry</button>
                </div>
            `;
            return;
        }

        inAppDriveFiles = Array.isArray(data.files) ? data.files : [];
        if (inAppDriveFiles.length === 0) {
            listEl.innerHTML = `
                <div class="p-4 text-center text-xs font-mono text-[#94A3B8] space-y-1">
                    <div>No matching CSV or Google Sheet files found.</div>
                    <div class="text-[10px] text-[#64748B]">Try enabling "Show all file types" above or paste a Drive share link below.</div>
                </div>
            `;
            return;
        }

        listEl.innerHTML = inAppDriveFiles.map((f, idx) => {
            const isSheet = (f.mimeType || '').includes('spreadsheet');
            const badge = isSheet
                ? '<span class="px-1.5 py-0.5 bg-emerald-500/20 text-emerald-400 border border-emerald-500/40 text-[9px] font-bold uppercase flex-shrink-0">SHEET</span>'
                : '<span class="px-1.5 py-0.5 bg-cyan-500/20 text-cyan-400 border border-cyan-500/40 text-[9px] font-bold uppercase flex-shrink-0">CSV</span>';
            const modDate = f.modifiedTime ? new Date(f.modifiedTime).toLocaleDateString() : '';
            const sizeStr = formatDriveFileSize(f.size);
            const metaParts = [modDate, sizeStr].filter(Boolean).join(' • ');
            const isSelected = pickedDriveFile && pickedDriveFile.id === f.id;
            return `
                <button type="button" data-drive-idx="${idx}" onclick="selectInAppDriveFile(${idx})"
                        class="w-full text-left p-3 min-h-[48px] hover:bg-[#222B3D] transition flex items-center justify-between gap-2 ${isSelected ? 'bg-[#10B981]/15 border-l-2 border-[#10B981]' : ''}">
                    <div class="min-w-0 flex-1">
                        <div class="text-xs font-mono font-bold text-white truncate">${escapeHtml(f.name || 'Untitled')}</div>
                        <div class="text-[10px] font-mono text-[#94A3B8] mt-0.5">${escapeHtml(metaParts || 'Google Drive file')}</div>
                    </div>
                    ${badge}
                </button>
            `;
        }).join('');
    } catch (err) {
        const msg = `Could not reach Google Drive: ${err.message}`;
        setUploadInlineNotice(msg, 'error');
        listEl.innerHTML = `<div class="p-4 text-center text-xs font-mono text-[#FCA5A5]">${escapeHtml(msg)}</div>`;
    }
}

function selectInAppDriveFile(idx) {
    const f = inAppDriveFiles[idx];
    if (!f || !f.id) return;
    pickedDriveFile = { id: f.id, name: f.name || 'Drive CSV', source: 'session' };
    if (currentUploadTab !== 'gdrive') {
        switchUploadTab('gdrive');
    }
    document.querySelectorAll('#inAppDriveFileList [data-drive-idx]').forEach((el) => {
        if (Number(el.getAttribute('data-drive-idx')) === idx) {
            el.classList.add('bg-[#10B981]/15', 'border-l-2', 'border-[#10B981]');
        } else {
            el.classList.remove('bg-[#10B981]/15', 'border-l-2', 'border-[#10B981]');
        }
    });
    const nameEl = document.getElementById('selectedDriveFileName');
    const infoEl = document.getElementById('selectedDriveFileInfo');
    if (nameEl) nameEl.innerText = pickedDriveFile.name;
    if (infoEl) infoEl.classList.remove('hidden');
    setUploadInlineNotice(`✓ Selected "${pickedDriveFile.name}" from Google Drive — tap Start Ingestion below to sync.`, 'success');
    updateStartUploadButtonState();
    showToast(`Selected "${pickedDriveFile.name}" — tap Start Ingestion to sync.`, 'success');
    document.getElementById('btnStartUpload')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function cleanupPickerViewportSync() {
    if (typeof pickerViewportCleanup === 'function') {
        try { pickerViewportCleanup(); } catch (_) {}
    }
    pickerViewportCleanup = null;
}

function fitDrivePickerToMobileViewport() {
    if (window.innerWidth >= 768) return;
    const dialogs = document.querySelectorAll('.picker-dialog, .picker.modal-dialog');
    if (!dialogs.length) return;

    const vv = window.visualViewport;
    const vw = Math.round((vv && vv.width) || window.innerWidth);
    const vh = Math.round((vv && vv.height) || window.innerHeight);
    const offsetLeft = Math.round((vv && vv.offsetLeft) || 0);
    const offsetTop = Math.round((vv && vv.offsetTop) || 0);

    const safeBottom = 16;
    const usableHeight = Math.max(300, vh - safeBottom);
    const scale = Math.min(1, vw / MOBILE_PICKER_BASE_WIDTH);
    const scaledHeight = Math.max(420, Math.floor(usableHeight / scale));

    dialogs.forEach((dialog) => {
        if (!dialog || dialog.style.display === 'none') return;
        dialog.style.setProperty('top', `${offsetTop}px`, 'important');
        dialog.style.setProperty('left', `${offsetLeft}px`, 'important');
        dialog.style.setProperty('width', `${MOBILE_PICKER_BASE_WIDTH}px`, 'important');
        dialog.style.setProperty('height', `${scaledHeight}px`, 'important');
        dialog.style.setProperty('transform', `scale(${scale.toFixed(4)})`, 'important');
        dialog.style.setProperty('transform-origin', 'top left', 'important');

        const content = dialog.querySelector('.picker-dialog-content, .picker.modal-dialog-content');
        if (content) {
            content.style.setProperty('width', '100%', 'important');
            content.style.setProperty('height', '100%', 'important');
        }
        const iframe = dialog.querySelector('iframe, .picker-frame');
        if (iframe) {
            iframe.style.setProperty('width', '100%', 'important');
            iframe.style.setProperty('height', '100%', 'important');
        }
    });
}

function attachPickerViewportSync() {
    cleanupPickerViewportSync();
    const sync = () => fitDrivePickerToMobileViewport();
    sync();
    requestAnimationFrame(sync);
    const t1 = setTimeout(sync, 100);
    const t2 = setTimeout(sync, 350);

    const observer = new MutationObserver(() => sync());
    if (document.body) {
        observer.observe(document.body, { childList: true, subtree: false });
    }

    const vv = window.visualViewport;
    if (vv) {
        vv.addEventListener('resize', sync);
        vv.addEventListener('scroll', sync);
    }
    window.addEventListener('resize', sync);

    pickerViewportCleanup = () => {
        clearTimeout(t1);
        clearTimeout(t2);
        observer.disconnect();
        if (vv) {
            vv.removeEventListener('resize', sync);
            vv.removeEventListener('scroll', sync);
        }
        window.removeEventListener('resize', sync);
    };
}

function dismissActiveDrivePicker() {
    cleanupPickerViewportSync();
    if (!activeDrivePicker) return;
    try { activeDrivePicker.setVisible(false); } catch (_) {}
    try { activeDrivePicker.dispose && activeDrivePicker.dispose(); } catch (_) {}
    activeDrivePicker = null;
}

async function openDrivePicker() {
    const cfg = window.CHIMERA_DRIVE_PICKER || {};
    if (!cfg.configured) {
        showToast('Google Drive Picker is not configured on the server.', 'error');
        return;
    }
    setUploadInlineNotice('');
    try {
        const [token] = await Promise.all([requestDriveToken(false), ensurePickerLoaded()]);
        driveAccessToken = token;

        // View 1 (Default): Flat CSV list (no folders to double-tap on touchscreens)
        const csvRecentView = new google.picker.DocsView(google.picker.ViewId.DOCS)
            .setIncludeFolders(false)
            .setMode(google.picker.DocsViewMode.LIST)
            .setQuery('.csv');

        // View 2: All Drive files & folders (for Google Sheets or non-.csv names)
        const allDriveView = new google.picker.DocsView(google.picker.ViewId.DOCS)
            .setIncludeFolders(true)
            .setMode(google.picker.DocsViewMode.LIST);

        const isMobile = window.innerWidth < 768;
        const vv = window.visualViewport;
        const vw = Math.round((vv && vv.width) || window.innerWidth);
        const vh = Math.round((vv && vv.height) || window.innerHeight);
        const mobileScale = isMobile ? Math.min(1, vw / MOBILE_PICKER_BASE_WIDTH) : 1;
        const pickerWidth = isMobile
            ? MOBILE_PICKER_BASE_WIDTH
            : Math.max(566, Math.min(vw - 16, 1051));
        const pickerHeight = isMobile
            ? Math.max(420, Math.floor(Math.max(300, vh - 16) / mobileScale))
            : Math.max(350, Math.min(vh - 32, 650));

        dismissActiveDrivePicker();

        const picker = new google.picker.PickerBuilder()
            .setTitle('Select ManaBox Binder CSV')
            .addView(csvRecentView)
            .addView(allDriveView)
            .setOAuthToken(token)
            .setDeveloperKey(cfg.apiKey)
            .setAppId(cfg.appId)
            .setOrigin(window.location.origin)
            .setSize(pickerWidth, pickerHeight)
            .setCallback((data) => {
                const respEnum = google.picker.Response || {};
                const action = data && (data[respEnum.ACTION] || data.action);
                const docs = (data && (data[respEnum.DOCUMENTS] || data.docs)) || [];
                if (action === google.picker.Action.PICKED) {
                    dismissActiveDrivePicker();
                    if (docs.length) {
                        setPickedDriveFile(docs[0]);
                    } else {
                        showToast('No file was returned by Google Drive Picker. Please try again.', 'error');
                    }
                } else if (action === google.picker.Action.CANCEL) {
                    dismissActiveDrivePicker();
                } else if (google.picker.Action.ERROR && action === google.picker.Action.ERROR) {
                    dismissActiveDrivePicker();
                    const msg = 'Google Drive Picker reported an error. Try again or use Local File Upload.';
                    setUploadInlineNotice(msg, 'error');
                    showToast(msg, 'error');
                }
            })
            .build();
        activeDrivePicker = picker;
        picker.setVisible(true);
        if (isMobile) {
            attachPickerViewportSync();
        }
    } catch (err) {
        const msg = err.message || 'Failed to open Google Drive Picker.';
        setUploadInlineNotice(msg, 'error');
        showToast(msg, 'error');
    }
}

function openUploadModal() {
    document.getElementById('uploadModal').classList.remove('hidden');
    switchUploadTab(currentUploadTab);
    if (window.CHIMERA_DRIVE_PICKER?.configured && window.gapi) {
        ensurePickerLoaded().catch(() => {});
    }
}

function closeUploadModal() {
    document.getElementById('uploadModal').classList.add('hidden');
    clearSelectedFile();
    clearPickedDriveFile();
    setUploadInlineNotice('');
    document.getElementById('uploadProgressContainer').classList.add('hidden');
}

function updateInventoryStatsFromResponse(data) {
    if (!data) return;
    const totalEl = document.getElementById('statTotalCards');
    const uniqueEl = document.getElementById('statUniqueCards');
    const valueEl = document.getElementById('statTotalValue');
    const foilEl = document.getElementById('statFoilCards');
    const allocEl = document.getElementById('statAllocatedCards');

    if (totalEl && data.total_cards !== undefined) totalEl.innerText = data.total_cards;
    if (uniqueEl && data.unique_cards !== undefined) uniqueEl.innerText = data.unique_cards;
    if (valueEl && data.total_value !== undefined) valueEl.innerText = `$${Number(data.total_value || 0).toFixed(2)}`;
    if (foilEl && data.foil_count !== undefined) foilEl.innerText = data.foil_count;
    if (allocEl && data.allocated_cards !== undefined) allocEl.innerText = data.allocated_cards;

    if (data.gdrive_file_id && window.CHIMERA_DRIVE_PICKER) {
        window.CHIMERA_DRIVE_PICKER.savedFileId = data.gdrive_file_id;
        if (data.gdrive_file_name) window.CHIMERA_DRIVE_PICKER.savedFileName = data.gdrive_file_name;
        const savedCard = document.getElementById('savedDriveSyncCard');
        const savedLabel = document.getElementById('savedDriveFileNameLabel');
        if (savedLabel) savedLabel.innerText = data.gdrive_file_name || data.gdrive_file_id;
        if (savedCard) savedCard.classList.remove('hidden');
    }
}

function refreshInventoryInPlace(data) {
    updateInventoryStatsFromResponse(data);
    const forceBox = document.getElementById('gdriveForceResync');
    if (forceBox) forceBox.checked = false;
    loadCardsPage(1);
}

function setUploadProgressStage(progressBar, percentText, statusText, message, complete = false) {
    if (statusText) statusText.innerText = message;
    if (percentText) percentText.innerText = complete ? "Done" : "Working...";
    if (progressBar) {
        if (complete) {
            progressBar.classList.remove('animate-pulse');
            progressBar.style.width = "100%";
        } else {
            progressBar.classList.add('animate-pulse');
            progressBar.style.width = "100%";
        }
    }
}

async function handleInventoryImportResponse(resp, progressBar, percentText, statusText) {
    setUploadProgressStage(progressBar, percentText, statusText, "Finalizing collection database records...", false);

    let data = null;
    const contentType = resp.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
        try {
            data = await resp.json();
        } catch (jsonErr) {
            data = null;
        }
    }

    if (resp.status === 401) {
        if (data && data.needs_auth && data.auth_url) {
            if (window.CHIMERA_DRIVE_PICKER) window.CHIMERA_DRIVE_PICKER.driveOauthConnected = false;
            setUploadInlineNotice(data.error || 'Google Drive session expired. Redirecting to reconnect...', 'error');
            showToast('Google Drive session expired — reconnecting...', 'error');
            setTimeout(() => window.location.assign(data.auth_url), 400);
            return;
        }
        setUploadInlineNotice('Session expired — please sign in again to sync your binder.', 'error');
        showToast('Session expired. Please sign in again (/login?next=/inventory).', 'error');
        return;
    }

    if (!data) {
        const rawText = await resp.text();
        let errorMsg = `Server returned HTTP ${resp.status}`;
        if (rawText.includes("<title>") && rawText.includes("</title>")) {
            const match = rawText.match(/<title>([^<]+)<\/title>/i);
            if (match) errorMsg = match[1].trim();
        } else if (rawText && !rawText.trim().startsWith("<")) {
            errorMsg = rawText.trim().slice(0, 160);
        }
        closeUploadModal();
        showToast(`Sync Failed: ${errorMsg}`, "error");
        return;
    }

    if (!resp.ok || data.error) {
        closeUploadModal();
        if (data.errors && data.errors.length > 0) {
            openErrorModal(data.errors, `Ingestion Warning: ${data.error}`);
        } else {
            showToast(`Sync Failed: ${data.error || 'Server error'}`, "error");
        }
        return;
    }

    setUploadProgressStage(progressBar, percentText, statusText, "Processing complete!", true);
    closeUploadModal();

    if (data.unchanged) {
        const forceBox = document.getElementById('gdriveForceResync');
        if (forceBox) forceBox.checked = false;
        showToast("Collection already up to date — no changes detected.", "info");
        return;
    }

    const syncedCount = (data.added_count || 0) + (data.updated_count || 0);
    showToast(`Synced ${syncedCount} cards into collection vault.`, "success");

    if (data.errors && data.errors.length > 0) {
        updateInventoryStatsFromResponse(data);
        window.needsRefreshOnModalClose = true;
        openErrorModal(data.errors, `Imported ${syncedCount} cards with ${data.errors.length} malformed rows skipped. Review the skipped rows below, then dismiss to view your updated vault:`);
    } else {
        refreshInventoryInPlace(data);
    }
}

async function fetchWithMobileRetry(url, buildOptions, onRetry) {
    try {
        return await fetch(url, buildOptions());
    } catch (err) {
        // Retry once on transient mobile network/socket drops (e.g. Chrome after returning from Picker tab)
        if (err && err.name !== 'AbortError' && err instanceof TypeError) {
            if (typeof onRetry === 'function') onRetry();
            await new Promise((resolve) => setTimeout(resolve, 900));
            return await fetch(url, buildOptions());
        }
        throw err;
    }
}

// Quick Sync Drive (re-uses saved Drive file ID via server session OAuth or desktop GIS token)
async function triggerQuickGdriveSync() {
    if (isUploading) return;
    const cfg = window.CHIMERA_DRIVE_PICKER || {};
    if (!cfg.savedFileId || (!cfg.configured && !cfg.driveOauthConfigured)) {
        openUploadModal();
        switchUploadTab('gdrive');
        return;
    }

    const quickBtn = document.getElementById('btnQuickGdriveSync');
    const origHtml = quickBtn ? quickBtn.innerHTML : '';
    if (quickBtn) {
        quickBtn.setAttribute('disabled', 'true');
        quickBtn.innerHTML = '<span class="inline-block animate-spin mr-1">⟳</span> Syncing Drive...';
    }

    isUploading = true;
    const btn = document.getElementById('btnStartUpload');
    const modeEl = document.querySelector('input[name="uploadMode"]:checked');
    const mode = modeEl ? modeEl.value : 'replace';
    const progressContainer = document.getElementById('uploadProgressContainer');
    const progressBar = document.getElementById('uploadProgressBar');
    const percentText = document.getElementById('uploadPercentText');
    const statusText = document.getElementById('uploadStatusText');

    try {
        let token = null;
        let useSessionToken = false;

        if (cfg.driveOauthConnected) {
            useSessionToken = true;
        } else if (cfg.driveOauthConfigured && window.innerWidth < 768) {
            window.location.assign('/auth/google-drive');
            return;
        } else {
            try {
                token = await requestDriveToken(true);
            } catch (authErr) {
                openUploadModal();
                switchUploadTab('gdrive');
                showToast(`Google Drive authorization needed: ${authErr.message || 'Please choose your file from Drive.'}`, "error");
                return;
            }
        }

        openUploadModal();
        switchUploadTab('gdrive');
        btn.setAttribute('disabled', 'true');
        progressContainer.classList.remove('hidden');
        setUploadProgressStage(progressBar, percentText, statusText, `Downloading ${cfg.savedFileName || 'saved file'} from Google Drive...`, false);

        const forceResync = Boolean(document.getElementById('gdriveForceResync')?.checked);
        const payload = useSessionToken
            ? { reuse_last: true, use_session_token: true, mode: mode, force: forceResync }
            : { reuse_last: true, access_token: token, mode: mode, force: forceResync };
        const resp = await fetchWithMobileRetry(
            "/api/inventory/import-drive",
            () => ({
                method: "POST",
                headers: { "Content-Type": "application/json" },
                credentials: "same-origin",
                cache: "no-store",
                body: JSON.stringify(payload)
            }),
            () => setUploadProgressStage(progressBar, percentText, statusText, "Reconnecting & retrying Google Drive sync...", false)
        );
        await handleInventoryImportResponse(resp, progressBar, percentText, statusText);
    } catch (err) {
        closeUploadModal();
        showToast(`Drive Sync Failed: ${err.message}`, "error");
    } finally {
        isUploading = false;
        updateStartUploadButtonState();
        progressContainer.classList.add('hidden');
        if (quickBtn) {
            quickBtn.removeAttribute('disabled');
            quickBtn.innerHTML = origHtml;
        }
    }
}

function openErrorModal(errors, summaryText) {
    const modal = document.getElementById('errorModal');
    const tbody = document.getElementById('errorTableBody');
    const summary = document.getElementById('errorModalSummary');

    if (summaryText) summary.innerText = summaryText;

    tbody.innerHTML = (errors || []).map(err => `
        <tr class="hover:bg-[#1B2230]/40">
            <td class="p-2 text-center font-bold text-[#FF3358]">${err.row || '?'}</td>
            <td class="p-2 text-white font-sans">${escapeHtml(err.error || 'Parsing error')}</td>
            <td class="p-2 text-[10px] text-[#64748B] font-mono break-all">${escapeHtml(err.snippet || '')}</td>
        </tr>
    `).join('');

    modal.classList.remove('hidden');
}

function closeErrorModal() {
    document.getElementById('errorModal').classList.add('hidden');
    if (window.needsRefreshOnModalClose) {
        window.needsRefreshOnModalClose = false;
        refreshInventoryInPlace(null);
    }
}

// Drag and drop handlers
function handleDragOver(e) {
    e.preventDefault();
    document.getElementById('dropZone').classList.add('border-[#10B981]', 'bg-[#10B981]/10');
}

function handleDragLeave(e) {
    e.preventDefault();
    document.getElementById('dropZone').classList.remove('border-[#10B981]', 'bg-[#10B981]/10');
}

function handleFileDrop(e) {
    e.preventDefault();
    document.getElementById('dropZone').classList.remove('border-[#10B981]', 'bg-[#10B981]/10');
    if (e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        validateAndSelectCsvFile(e.dataTransfer.files[0]);
    }
}

function triggerMobileNativeFilePick() {
    const finput = document.getElementById('csvFileInput');
    if (finput) {
        finput.value = '';
        finput.click();
    }
}

function handleFileSelect(e) {
    if (e.target.files && e.target.files.length > 0) {
        validateAndSelectCsvFile(e.target.files[0]);
    }
}

function processSelectedFile(file) {
    return validateAndSelectCsvFile(file);
}

async function validateAndSelectCsvFile(file) {
    setUploadInlineNotice('');
    if (!file) return;

    const fileName = file.name || 'ManaBox_Collection.csv';
    const lowerName = fileName.toLowerCase();
    const lowerType = (file.type || '').toLowerCase();

    if (file.size === 0) {
        const msg = 'Selected file is 0 bytes — it may still be downloading in Google Drive. Open it once in Drive or wait a moment and try again.';
        setUploadInlineNotice(msg, 'error');
        showToast(msg, 'error');
        return;
    }

    if (file.size > MAX_UPLOAD_BYTES) {
        const msg = `Selected file is ${(file.size / (1024 * 1024)).toFixed(1)} MB, which exceeds the 32 MB upload limit.`;
        setUploadInlineNotice(msg, 'error');
        showToast(msg, 'error');
        return;
    }

    if (
        BLOCKED_NON_CSV_EXTS.some(ext => lowerName.endsWith(ext)) ||
        lowerType.startsWith('image/') ||
        lowerType.startsWith('video/') ||
        lowerType.startsWith('audio/') ||
        lowerType === 'application/pdf' ||
        lowerType === 'application/zip'
    ) {
        const msg = `Selected file "${fileName}" is not a CSV text export. Please select your ManaBox .csv file.`;
        setUploadInlineNotice(msg, 'error');
        showToast(msg, 'error');
        return;
    }

    // Peek first 8 KB to validate content regardless of Android SAF MIME type or stripped extension
    let headerPreview = '';
    try {
        if (typeof file.slice === 'function') {
            const slice = file.slice(0, 8192);
            if (typeof slice.arrayBuffer === 'function') {
                const buf = await slice.arrayBuffer();
                const bytes = new Uint8Array(buf);
                const isUtf16Le = bytes.length >= 2 && bytes[0] === 0xFF && bytes[1] === 0xFE;
                const isUtf16Be = bytes.length >= 2 && bytes[0] === 0xFE && bytes[1] === 0xFF;

                if (!isUtf16Le && !isUtf16Be) {
                    for (let i = 0; i < bytes.length; i++) {
                        if (bytes[i] === 0) {
                            const msg = `"${fileName}" appears to be a binary file rather than a ManaBox CSV export.`;
                            setUploadInlineNotice(msg, 'error');
                            showToast(msg, 'error');
                            return;
                        }
                    }
                }

                const encoding = isUtf16Le ? 'utf-16le' : (isUtf16Be ? 'utf-16be' : 'utf-8');
                let text = new TextDecoder(encoding).decode(bytes).replace(/^\uFEFF/, '').trim();
                const lowerHead = text.slice(0, 300).toLowerCase();

                if (!text) {
                    const msg = 'The selected file has no readable text content.';
                    setUploadInlineNotice(msg, 'error');
                    showToast(msg, 'error');
                    return;
                }
                if (lowerHead.startsWith('{') && (text.slice(0, 600).includes('"doc_id"') || text.slice(0, 600).includes('docs.google.com/spreadsheets'))) {
                    const msg = 'That file is a Google Sheet shortcut (.gsheet), not a raw CSV. Export/Download it as .csv from ManaBox or Sheets, or pick it via Google Web Picker.';
                    setUploadInlineNotice(msg, 'error');
                    showToast(msg, 'error');
                    return;
                }
                if (lowerHead.startsWith('<!doctype') || lowerHead.startsWith('<html')) {
                    const msg = 'The selected file contains an HTML webpage instead of a ManaBox CSV export.';
                    setUploadInlineNotice(msg, 'error');
                    showToast(msg, 'error');
                    return;
                }
                if (lowerHead.startsWith('<?xml')) {
                    const msg = 'The selected file is XML rather than a ManaBox CSV export.';
                    setUploadInlineNotice(msg, 'error');
                    showToast(msg, 'error');
                    return;
                }

                const firstLine = text.split(/\r?\n/)[0] || '';
                if (firstLine) {
                    headerPreview = `Detected headers: ${firstLine.slice(0, 90)}${firstLine.length > 90 ? '...' : ''}`;
                }
            }
        }
    } catch (peekErr) {
        console.debug('CSV content peek skipped:', peekErr);
    }

    selectedFile = file;
    document.getElementById('selectedFileName').innerText = fileName;
    const kb = file.size < 1024 ? `${file.size} B` : `${(file.size / 1024).toFixed(1)} KB`;
    document.getElementById('selectedFileSize').innerText = `(${kb})`;
    const metaEl = document.getElementById('selectedFileMeta');
    if (metaEl) {
        if (headerPreview) {
            metaEl.innerText = headerPreview;
            metaEl.classList.remove('hidden');
        } else {
            metaEl.innerText = '';
            metaEl.classList.add('hidden');
        }
    }
    document.getElementById('selectedFileInfo').classList.remove('hidden');
    if (currentUploadTab !== 'file') {
        switchUploadTab('file');
    } else {
        updateStartUploadButtonState();
    }
    showToast(`Selected "${fileName}" — tap Start Ingestion to sync.`, "success");
    document.getElementById('btnStartUpload')?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function clearSelectedFile(e) {
    if (e) e.stopPropagation();
    selectedFile = null;
    const finput = document.getElementById('csvFileInput');
    if (finput) finput.value = "";
    document.getElementById('selectedFileInfo')?.classList.add('hidden');
    const metaEl = document.getElementById('selectedFileMeta');
    if (metaEl) {
        metaEl.innerText = '';
        metaEl.classList.add('hidden');
    }
    setUploadInlineNotice('');
    if (currentUploadTab === 'file') {
        document.getElementById('btnStartUpload')?.setAttribute('disabled', 'true');
    }
}

// Ingestion Submission (Google Drive or Local File)
async function submitUpload() {
    if (isUploading) return;
    isUploading = true;
    setUploadInlineNotice('');
    const btn = document.getElementById('btnStartUpload');
    const mode = document.querySelector('input[name="uploadMode"]:checked').value;
    const progressContainer = document.getElementById('uploadProgressContainer');
    const progressBar = document.getElementById('uploadProgressBar');
    const percentText = document.getElementById('uploadPercentText');
    const statusText = document.getElementById('uploadStatusText');

    btn.setAttribute('disabled', 'true');
    progressContainer.classList.remove('hidden');
    setUploadProgressStage(progressBar, percentText, statusText, "Preparing collection ingestion...", false);

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 180000);

    try {
        let resp;
        if (currentUploadTab === 'gdrive') {
            const forceResync = Boolean(document.getElementById('gdriveForceResync')?.checked);
            const linkVal = (document.getElementById('driveShareLinkInput')?.value || '').trim();

            if (pickedDriveFile && pickedDriveFile.source === 'session') {
                setUploadProgressStage(progressBar, percentText, statusText, `Downloading ${pickedDriveFile.name} from Google Drive...`, false);
                resp = await fetchWithMobileRetry(
                    "/api/inventory/import-drive",
                    () => ({
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        credentials: "same-origin",
                        cache: "no-store",
                        signal: controller.signal,
                        body: JSON.stringify({
                            file_id: pickedDriveFile.id,
                            file_name: pickedDriveFile.name,
                            use_session_token: true,
                            mode: mode,
                            force: forceResync
                        })
                    }),
                    () => setUploadProgressStage(progressBar, percentText, statusText, `Connection reset — retrying ${pickedDriveFile.name}...`, false)
                );
            } else if (pickedDriveFile && driveAccessToken) {
                setUploadProgressStage(progressBar, percentText, statusText, `Downloading ${pickedDriveFile.name} from Google Drive...`, false);
                resp = await fetchWithMobileRetry(
                    "/api/inventory/import-drive",
                    () => ({
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        credentials: "same-origin",
                        cache: "no-store",
                        signal: controller.signal,
                        body: JSON.stringify({
                            file_id: pickedDriveFile.id,
                            file_name: pickedDriveFile.name,
                            access_token: driveAccessToken,
                            mode: mode,
                            force: forceResync
                        })
                    }),
                    () => setUploadProgressStage(progressBar, percentText, statusText, `Connection reset — retrying ${pickedDriveFile.name}...`, false)
                );
            } else if (linkVal) {
                setUploadProgressStage(progressBar, percentText, statusText, "Downloading CSV from Google Drive link...", false);
                resp = await fetchWithMobileRetry(
                    "/api/inventory/sync-gdrive",
                    () => ({
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        credentials: "same-origin",
                        cache: "no-store",
                        signal: controller.signal,
                        body: JSON.stringify({
                            gdrive_url: linkVal,
                            mode: mode,
                            force: forceResync
                        })
                    }),
                    () => setUploadProgressStage(progressBar, percentText, statusText, "Connection reset — retrying Drive link sync...", false)
                );
            } else {
                showToast("Please browse Google Drive or paste a Drive share link first.", "error");
                return;
            }

        } else {
            if (!selectedFile) {
                showToast("Please select a .CSV file to upload.", "error");
                return;
            }

            setUploadProgressStage(progressBar, percentText, statusText, "Uploading CSV & importing collection...", false);

            resp = await fetchWithMobileRetry(
                "/api/inventory/upload",
                () => {
                    const formData = new FormData();
                    formData.append("file", selectedFile, selectedFile.name || "ManaBox_Collection.csv");
                    formData.append("mode", mode);
                    return {
                        method: "POST",
                        credentials: "same-origin",
                        cache: "no-store",
                        signal: controller.signal,
                        body: formData,
                    };
                },
                () => setUploadProgressStage(progressBar, percentText, statusText, "Connection reset — retrying CSV upload...", false)
            );
        }

        await handleInventoryImportResponse(resp, progressBar, percentText, statusText);

    } catch (err) {
        if (err && err.name === 'AbortError') {
            const msg = 'Upload timed out after 180 seconds. Check your connection and try again.';
            setUploadInlineNotice(msg, 'error');
            showToast(msg, 'error');
        } else if (err instanceof TypeError) {
            const msg = 'Network connection dropped during upload (Failed to fetch). Tap Start Ingestion to retry.';
            setUploadInlineNotice(msg, 'error');
            showToast(msg, 'error');
        } else {
            setUploadInlineNotice(`Ingestion error: ${err.message}`, 'error');
            showToast(`Ingestion error: ${err.message}`, "error");
        }
    } finally {
        clearTimeout(timeoutId);
        isUploading = false;
        updateStartUploadButtonState();
        progressContainer.classList.add('hidden');
    }
}

// Tactical Confirmation Modal Helper
let pendingInventoryConfirmAction = null;

function openInventoryConfirmModal(title, message, onConfirm) {
    const modal = document.getElementById('inventoryConfirmModal');
    const titleEl = document.getElementById('inventoryConfirmTitle');
    const msgEl = document.getElementById('inventoryConfirmMessage');
    const execBtn = document.getElementById('btnInventoryConfirmExecute');
    if (!modal) return;

    if (titleEl) titleEl.innerText = title;
    if (msgEl) msgEl.innerText = message;
    pendingInventoryConfirmAction = onConfirm;

    if (execBtn) {
        execBtn.onclick = async () => {
            const fn = pendingInventoryConfirmAction;
            closeInventoryConfirmModal();
            if (typeof fn === 'function') await fn();
        };
    }

    modal.classList.remove('hidden');
}

function closeInventoryConfirmModal() {
    const modal = document.getElementById('inventoryConfirmModal');
    if (modal) modal.classList.add('hidden');
    pendingInventoryConfirmAction = null;
}

// Card Deletion
function deleteCard(cardId, cardName) {
    openInventoryConfirmModal(
        "Remove Card From Collection",
        `Permanently remove '${cardName}' from your collection binder?`,
        async () => {
            try {
                const resp = await fetch(`/api/inventory/card/${cardId}`, { method: "DELETE" });
                const contentType = resp.headers.get("content-type") || "";
                let data = null;
                if (contentType.includes("application/json")) {
                    data = await resp.json();
                }
                if (data && data.success) {
                    showToast(`Removed '${cardName}' from collection.`, "success");
                    loadCardsPage(currentPage);
                } else {
                    showToast((data && data.error) || `Failed to remove card (HTTP ${resp.status}).`, "error");
                }
            } catch (err) {
                showToast(`Error deleting card: ${err.message}`, "error");
            }
        }
    );
}

// Clear Inventory
function confirmClearInventory() {
    openInventoryConfirmModal(
        "Purge Entire Collection Vault",
        "WARNING: This will permanently delete ALL cards from your collection inventory. Do you wish to proceed?",
        async () => {
            try {
                const resp = await fetch("/api/inventory/clear", { method: "POST" });
                const contentType = resp.headers.get("content-type") || "";
                let data = null;
                if (contentType.includes("application/json")) {
                    data = await resp.json();
                }
                if (data && data.success) {
                    showToast("Collection vault purged.", "success");
                    setTimeout(() => window.location.reload(), 400);
                } else {
                    showToast((data && data.error) || `Failed to clear collection (HTTP ${resp.status}).`, "error");
                }
            } catch (err) {
                showToast(`Error clearing inventory: ${err.message}`, "error");
            }
        }
    );
}

// =========================================================================
// Server-Side Paginated Table & Real-Time Filtering
// =========================================================================
let currentPage = 1;
let currentPerPage = 50;
let currentTotalPages = 1;
let currentTotalCount = 0;
let searchDebounceTimer = null;
let isLoadingCards = false;

function handleSearchInput() {
    const val = document.getElementById('inventorySearch')?.value || '';
    const clearBtn = document.getElementById('btnClearInventorySearch');
    if (clearBtn) {
        if (val.length > 0) clearBtn.classList.remove('hidden');
        else clearBtn.classList.add('hidden');
    }
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = setTimeout(() => {
        currentPage = 1;
        loadCardsPage(1);
    }, 300);
}

function clearInventorySearch() {
    const input = document.getElementById('inventorySearch');
    if (input) {
        input.value = '';
        handleSearchInput();
        input.focus();
    }
}

function onFilterChanged() {
    currentPage = 1;
    loadCardsPage(1);
}

function changePerPage(val) {
    currentPerPage = parseInt(val, 10) || 50;
    currentPage = 1;
    loadCardsPage(1);
}

function goToPage(page) {
    if (page < 1 || page > currentTotalPages || page === currentPage || isLoadingCards) return;
    loadCardsPage(page);
}

function resetInventoryFilters() {
    document.getElementById('inventorySearch').value = '';
    document.getElementById('filterAllocation').value = 'all';
    document.getElementById('filterFoil').value = 'all';
    document.getElementById('filterSort').value = 'name_asc';
    currentPage = 1;
    loadCardsPage(1);
}

function toScryfallThumb(url) {
    if (!url || typeof url !== 'string') return url || '';
    if (url.includes('cards.scryfall.io/normal/')) return url.replace('cards.scryfall.io/normal/', 'cards.scryfall.io/small/');
    if (url.includes('cards.scryfall.io/large/')) return url.replace('cards.scryfall.io/large/', 'cards.scryfall.io/small/');
    return url;
}

async function loadCardsPage(page = 1) {
    if (isLoadingCards) return;
    isLoadingCards = true;
    currentPage = page;

    const tbody = document.getElementById('inventoryTableBody');
    const mobileList = document.getElementById('inventoryMobileList');
    const resultsText = document.getElementById('resultsCountText');
    const prevBtn = document.getElementById('btnPrevPage');
    const nextBtn = document.getElementById('btnNextPage');
    const pageContainer = document.getElementById('pageNumbersContainer');

    const q = (document.getElementById('inventorySearch').value || '').trim();
    const allocation = document.getElementById('filterAllocation').value;
    const foil = document.getElementById('filterFoil').value;
    const sort = document.getElementById('filterSort').value;

    // Show loading state
    tbody.innerHTML = `
        <tr id="loadingTablePlaceholder">
            <td colspan="9" class="py-12 text-center text-[#94A3B8]">
                <div class="flex items-center justify-center space-x-2 text-xs font-mono text-[#10B981]">
                    <span class="inline-block animate-spin text-base">⟳</span>
                    <span>Accessing collection vault...</span>
                </div>
            </td>
        </tr>
    `;
    if (mobileList) {
        mobileList.innerHTML = `
            <div class="py-10 text-center text-[#94A3B8]">
                <div class="flex items-center justify-center space-x-2 text-xs font-mono text-[#10B981]">
                    <span class="inline-block animate-spin text-base">⟳</span>
                    <span>Accessing collection vault...</span>
                </div>
            </div>
        `;
    }

    try {
        const params = new URLSearchParams({
            page: currentPage,
            per_page: currentPerPage,
            sort: sort,
            allocation: allocation,
            foil: foil,
        });
        if (q) params.append('q', q);

        const resp = await fetch(`/api/inventory/cards?${params.toString()}`);
        if (!resp.ok) {
            throw new Error(`Server returned HTTP ${resp.status}`);
        }
        const data = await resp.json();

        if (!data.success) {
            throw new Error(data.error || 'Failed to load cards');
        }

        currentTotalCount = data.total_count || 0;
        currentTotalPages = data.total_pages || 1;
        currentPage = data.page || 1;

        if (!data.cards || data.cards.length === 0) {
            const emptyHtml = `
                <div class="max-w-md mx-auto space-y-3 py-10 px-4 text-center text-[#94A3B8]">
                    <div class="text-3xl">📦</div>
                    <div class="font-heading font-bold text-white text-base">${q || allocation !== 'all' || foil !== 'all' ? 'No Matching Cards' : 'Your Inventory Vault is Empty'}</div>
                    <p class="text-xs text-[#64748B]">${q || allocation !== 'all' || foil !== 'all' ? 'No cards match your filter criteria.' : 'Upload your ManaBox collection CSV export to track physical inventory and power zero-cost swaps.'}</p>
                    ${q || allocation !== 'all' || foil !== 'all' 
                        ? '<button onclick="resetInventoryFilters()" class="mt-2 px-4 py-2 bg-[#1B2230] hover:bg-[#222B3D] border border-[#263245] text-white text-xs font-mono font-bold uppercase transition">Reset Filters</button>' 
                        : '<button onclick="openUploadModal()" class="mt-2 px-4 py-2 bg-[#10B981] hover:bg-[#059669] text-slate-950 text-xs font-mono font-bold uppercase transition">Upload ManaBox CSV</button>'
                    }
                </div>
            `;
            tbody.innerHTML = `<tr id="emptyTablePlaceholder"><td colspan="9">${emptyHtml}</td></tr>`;
            if (mobileList) mobileList.innerHTML = emptyHtml;
            resultsText.innerText = 'Showing 0 of 0 cards';
            prevBtn.disabled = true;
            nextBtn.disabled = true;
            pageContainer.innerHTML = '';
            return;
        }

        // Render card rows for Desktop Table and Mobile Compact Card List
        tbody.innerHTML = data.cards.map(card => renderCardRow(card)).join('');
        if (mobileList) {
            mobileList.innerHTML = data.cards.map(card => renderMobileCardRow(card)).join('');
        }

        // Update result text & buttons
        const startIdx = (currentPage - 1) * currentPerPage + 1;
        const endIdx = Math.min(currentPage * currentPerPage, currentTotalCount);
        resultsText.innerText = `Showing ${startIdx.toLocaleString()}–${endIdx.toLocaleString()} of ${currentTotalCount.toLocaleString()} cards`;

        prevBtn.disabled = (currentPage <= 1);
        nextBtn.disabled = (currentPage >= currentTotalPages);

        renderPaginationButtons(currentPage, currentTotalPages);

    } catch (err) {
        const errMsg = `
            <div class="py-8 text-center text-[#FF3358] font-mono text-xs">
                Failed to load cards: ${escapeHtml(err.message)}
                <button onclick="loadCardsPage(currentPage)" class="ml-2 underline text-[#10B981]">Retry</button>
            </div>
        `;
        tbody.innerHTML = `<tr><td colspan="9">${errMsg}</td></tr>`;
        if (mobileList) mobileList.innerHTML = errMsg;
    } finally {
        isLoadingCards = false;
    }
}

function renderPaginationButtons(current, total) {
    const container = document.getElementById('pageNumbersContainer');
    if (!container) return;

    if (total <= 1) {
        container.innerHTML = '';
        return;
    }

    const pages = [];
    const delta = 2;

    for (let i = 1; i <= total; i++) {
        if (i === 1 || i === total || (i >= current - delta && i <= current + delta)) {
            pages.push(i);
        } else if (pages[pages.length - 1] !== '...') {
            pages.push('...');
        }
    }

    container.innerHTML = pages.map(p => {
        if (p === '...') {
            return `<span class="px-2 text-[#64748B]">...</span>`;
        }
        if (p === current) {
            return `<button class="min-w-[38px] min-h-[38px] px-2.5 py-1 inline-flex items-center justify-center bg-[#10B981] text-slate-950 font-bold border border-[#10B981]">${p}</button>`;
        }
        return `<button onclick="goToPage(${p})" class="min-w-[38px] min-h-[38px] px-2.5 py-1 inline-flex items-center justify-center bg-[#1B2230] hover:bg-[#222B3D] border border-[#263245] text-[#94A3B8] hover:text-white transition">${p}</button>`;
    }).join('');
}

function renderMobileCardRow(card) {
    const effectivePrice = card.effective_price ? `$${card.effective_price.toFixed(2)}` : '--';
    const totalVal = card.total_value ? `$${card.total_value.toFixed(2)}` : '$0.00';
    const isAllocated = !!card.is_allocated;
    const allocatedDecks = card.allocated_decks || [];
    const thumbUri = toScryfallThumb(card.image_uri);

    let finishBadge = '';
    if (card.foil && (card.foil.toLowerCase() === 'foil' || card.foil.toLowerCase() === 'etched')) {
        finishBadge = `<span class="px-1 py-0.2 bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/40 text-[9px] font-bold uppercase">★ ${escapeHtml(card.foil)}</span>`;
    }

    const isOrderedBinder = (card.binder_name || '').toLowerCase() === 'ordered';
    const encodedCardName = encodeURIComponent(card.name || '');
    const allocBadge = isOrderedBinder
        ? `<a href="/orders?q=${encodedCardName}" class="text-[9px] px-1.5 py-0.2 bg-[#F59E0B]/20 hover:bg-[#F59E0B] text-[#F59E0B] hover:text-slate-950 border border-[#F59E0B]/50 uppercase font-bold transition" title="View in TCGplayer Orders Tracker">🚚 Ordered</a>`
        : (isAllocated
            ? `<a href="/commander?deck_id=${encodeURIComponent(allocatedDecks[0].deck_id || '')}" class="text-[9px] px-1.5 py-0.2 bg-[#C084FC]/20 hover:bg-[#C084FC] text-[#C084FC] hover:text-slate-950 border border-[#C084FC]/40 uppercase font-bold transition" title="Inspect ${escapeHtml(allocatedDecks.map(d => d.deck_name).join(', '))}">In ${allocatedDecks.length} Deck${allocatedDecks.length > 1 ? 's' : ''}</a>`
            : `<span class="text-[9px] px-1.5 py-0.2 bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/30 font-bold uppercase">Free</span>`);

    const previewAttrs = card.image_uri ? `
        onclick="openCardImageOverlay(this)"
        data-card-image="${escapeHtml(card.image_uri)}"
        data-card-name="${escapeHtml(card.name)}"
        data-card-set="${escapeHtml((card.set_code || '').toUpperCase())}"
        data-card-number="${escapeHtml(card.collector_number || '')}"
        data-card-finish="${escapeHtml(card.foil || 'nonfoil')}"
    ` : '';

    return `
        <div class="p-3 flex items-center justify-between gap-2.5 hover:bg-[#222B3D]/60 transition compact-card">
            <div class="flex items-center space-x-2.5 min-w-0 flex-1">
                ${card.image_uri ? `
                    <div class="w-10 h-14 bg-black border border-[#263245] overflow-hidden flex-shrink-0 cursor-pointer" ${previewAttrs}>
                        <img src="${escapeHtml(thumbUri)}" alt="${escapeHtml(card.name)}" loading="lazy" decoding="async" class="w-full h-full object-cover card-thumbnail-interactive">
                    </div>
                ` : `
                    <div class="w-10 h-14 bg-[#10141D] border border-[#263245] flex items-center justify-center text-[9px] text-[#64748B] flex-shrink-0">NO ART</div>
                `}
                <div class="min-w-0 flex-1">
                    <div class="flex items-center gap-1.5">
                        <span class="bg-[#10141D] border border-[#263245] px-1.5 py-0.2 text-[10px] font-bold text-[#10B981] flex-shrink-0">${card.quantity}x</span>
                        <span class="font-bold text-white text-xs truncate ${card.image_uri ? 'cursor-pointer hover:text-[#00CED1]' : ''}" ${previewAttrs}>${escapeHtml(card.name)}</span>
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5 mt-1 text-[10px]">
                        <span class="px-1 py-0.2 bg-[#10141D] border border-[#263245] text-[#00CED1] font-bold uppercase">${escapeHtml(card.set_code || '---')}</span>
                        <span class="text-[#64748B]">#${escapeHtml(card.collector_number || '?')}</span>
                        ${finishBadge}
                        ${allocBadge}
                    </div>
                </div>
            </div>
            <div class="flex items-center gap-1.5 flex-shrink-0">
                <div class="text-right">
                    <div class="text-xs font-bold text-[#10B981]">${totalVal}</div>
                    <div class="text-[10px] text-[#64748B]">${effectivePrice} ea</div>
                </div>
                <a href="/add-evaluator?card=${encodedCardName}" class="p-1.5 bg-[#10141D] hover:bg-[#00CED1]/20 text-[#00CED1] border border-[#263245] hover:border-[#00CED1]/50 text-xs leading-none transition" title="Evaluate ${escapeHtml(card.name)} for your Commander decks">🧠</a>
                <a href="/buylist?q=${encodedCardName}" class="p-1.5 bg-[#10141D] hover:bg-[#2DD4BF]/20 text-[#2DD4BF] border border-[#263245] hover:border-[#2DD4BF]/50 text-xs leading-none transition" title="Check Mighty Meeple buylist quote for ${escapeHtml(card.name)}">💵</a>
                <button onclick="deleteCard(${card.id}, '${escapeHtml(card.name)}')" 
                        class="p-1.5 hover:bg-[#DC143C]/20 text-[#64748B] hover:text-[#FF3358] border border-transparent hover:border-[#DC143C]/50 transition" title="Delete card">
                    <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                        <path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"></path>
                    </svg>
                </button>
            </div>
        </div>
    `;
}

function renderCardRow(card) {
    const effectivePrice = card.effective_price ? `$${card.effective_price.toFixed(2)}` : '--';
    const totalVal = card.total_value ? `$${card.total_value.toFixed(2)}` : '$0.00';
    const isAllocated = !!card.is_allocated;
    const allocatedDecks = card.allocated_decks || [];
    const thumbUri = toScryfallThumb(card.image_uri);

    let finishHtml = '<span class="text-[#64748B] text-[10px]">Nonfoil</span>';
    if (card.foil && (card.foil.toLowerCase() === 'foil' || card.foil.toLowerCase() === 'etched')) {
        finishHtml = `<span class="px-1.5 py-0.5 bg-[#F59E0B]/20 text-[#F59E0B] border border-[#F59E0B]/40 text-[9px] font-bold uppercase">★ ${escapeHtml(card.foil)}</span>`;
    }

    let allocHtml = '';
    const encodedCardName = encodeURIComponent(card.name || '');
    const isOrderedBinder = (card.binder_name || '').toLowerCase() === 'ordered';
    if (isOrderedBinder) {
        allocHtml = `
            <a href="/orders?q=${encodedCardName}" class="inline-flex items-center gap-1 text-[10px] px-1.5 py-0.5 bg-[#F59E0B]/20 hover:bg-[#F59E0B] text-[#F59E0B] hover:text-slate-950 border border-[#F59E0B]/50 uppercase font-bold transition" title="Track this card in TCGplayer Orders">
                <span>🚚 Ordered (In Transit)</span>
            </a>
        `;
    } else if (isAllocated) {
        const deckNames = allocatedDecks.map(d => escapeHtml(d.deck_name)).join(', ');
        const deckLinks = allocatedDecks.map(d =>
            d.deck_id
                ? `<a href="/commander?deck_id=${encodeURIComponent(d.deck_id)}" class="hover:text-[#00CED1] hover:underline transition">${escapeHtml(d.deck_name)}</a>`
                : escapeHtml(d.deck_name)
        ).join(', ');
        allocHtml = `
            <div class="space-y-0.5">
                <span class="inline-flex items-center gap-1 text-[10px] px-1.5 py-0.5 bg-[#C084FC]/20 text-[#C084FC] border border-[#C084FC]/40 uppercase font-bold">
                    <span>In ${allocatedDecks.length} Deck${allocatedDecks.length > 1 ? 's' : ''}</span>
                </span>
                <div class="text-[9px] text-[#94A3B8] truncate max-w-[200px]" title="${deckNames}">
                    ${deckLinks}
                </div>
            </div>
        `;
    } else {
        allocHtml = `
            <span class="text-[10px] px-1.5 py-0.5 bg-[#10B981]/15 text-[#10B981] border border-[#10B981]/30 font-bold uppercase">
                Free in Binder
            </span>
        `;
    }

    const previewAttrs = card.image_uri ? `
        onclick="openCardImageOverlay(this)"
        data-card-image="${escapeHtml(card.image_uri)}"
        data-card-name="${escapeHtml(card.name)}"
        data-card-set="${escapeHtml((card.set_code || '').toUpperCase())}"
        data-card-number="${escapeHtml(card.collector_number || '')}"
        data-card-finish="${escapeHtml(card.foil || 'nonfoil')}"
    ` : '';

    const imgHtml = card.image_uri ? `
        <div class="w-9 h-12 bg-black border border-[#263245] overflow-hidden flex-shrink-0 group relative cursor-pointer"
             ${previewAttrs}
             title="Click to inspect ${escapeHtml(card.name)}">
            <img src="${escapeHtml(thumbUri)}" alt="${escapeHtml(card.name)}" class="w-full h-full object-cover card-thumbnail-interactive" loading="lazy" decoding="async">
            <div class="absolute inset-0 bg-[#00CED1]/20 opacity-0 group-hover:opacity-100 transition-opacity flex items-center justify-center pointer-events-none">
                <svg class="w-3.5 h-3.5 text-white drop-shadow" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                    <path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0zM10 7v6m3-3H7"></path>
                </svg>
            </div>
        </div>
    ` : '';

    const binderMeta = card.binder_name ? `
        <span>&bull;</span>
        <span class="text-slate-400">📁 ${escapeHtml(card.binder_name)}</span>
    ` : '';

    return `
        <tr class="hover:bg-[#222B3D] transition inventory-row">
            <td class="py-3 px-4 text-center font-black text-white text-sm">
                <span class="bg-[#10141D] border border-[#263245] px-2 py-0.5 text-xs font-bold text-[#10B981]">
                    ${card.quantity}x
                </span>
            </td>
            <td class="py-3 px-4">
                <div class="flex items-center space-x-3">
                    ${imgHtml}
                    <div>
                        <div class="font-bold text-white hover:text-[#00CED1] transition ${card.image_uri ? 'cursor-pointer' : ''}" ${previewAttrs}>
                            ${escapeHtml(card.name)}
                        </div>
                        <div class="text-[10px] text-[#64748B] flex items-center gap-2 mt-0.5">
                            <span>#${escapeHtml(card.collector_number || '?')}</span>
                            <span>&bull;</span>
                            <span>${escapeHtml(card.condition || 'NM')}</span>
                            ${binderMeta}
                        </div>
                    </div>
                </div>
            </td>
            <td class="py-3 px-3">
                <span class="px-1.5 py-0.5 bg-[#10141D] border border-[#263245] text-[#00CED1] font-bold text-[10px] uppercase">
                    ${escapeHtml(card.set_code || '---')}
                </span>
            </td>
            <td class="py-3 px-3">
                ${finishHtml}
            </td>
            <td class="py-3 px-3 text-[#94A3B8] text-xs">
                ${escapeHtml(card.type_line || 'Card')}
            </td>
            <td class="py-3 px-3">
                ${allocHtml}
            </td>
            <td class="py-3 px-3 text-right text-slate-300">
                ${effectivePrice}
            </td>
            <td class="py-3 px-3 text-right font-bold text-[#10B981]">
                ${totalVal}
            </td>
            <td class="py-3 px-4 text-center">
                <div class="inline-flex items-center justify-center gap-1">
                    <a href="/add-evaluator?card=${encodedCardName}" class="p-1 bg-[#10141D] hover:bg-[#00CED1]/20 text-[#00CED1] border border-[#263245] hover:border-[#00CED1]/50 text-[11px] leading-none transition" title="Evaluate ${escapeHtml(card.name)} for your Commander decks">🧠</a>
                    <a href="/buylist?q=${encodedCardName}" class="p-1 bg-[#10141D] hover:bg-[#2DD4BF]/20 text-[#2DD4BF] border border-[#263245] hover:border-[#2DD4BF]/50 text-[11px] leading-none transition" title="Check Mighty Meeple buylist quote for ${escapeHtml(card.name)}">💵</a>
                    <button onclick="deleteCard(${card.id}, '${escapeHtml(card.name)}')" 
                            class="p-1 hover:bg-[#DC143C]/20 text-[#64748B] hover:text-[#FF3358] border border-transparent hover:border-[#DC143C]/50 transition" title="Delete card">
                        <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path stroke-linecap="square" stroke-linejoin="miter" stroke-width="2" d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"></path>
                        </svg>
                    </button>
                </div>
            </td>
        </tr>
    `;
}

function escapeHtml(str) {
    if (!str) return '';
    return str.toString()
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

function filterToOrderedBinder() {
    const sel = document.getElementById('filterAllocation');
    if (sel) {
        sel.value = 'ordered';
        onFilterChanged();
    }
}

async function loadInventoryActiveOrdersBanner() {
    const banner = document.getElementById('inventoryActiveOrdersBanner');
    const textEl = document.getElementById('inventoryActiveOrdersText');
    if (!banner || !textEl) return;
    try {
        const res = await fetch('/api/orders/tcgplayer');
        if (!res.ok) return;
        const data = await res.json();
        const activeCount = data.active_orders_count || 0;
        const cardsCount = data.in_transit_cards_count || 0;
        if (activeCount > 0) {
            textEl.textContent = `${activeCount} Active TCGplayer Order${activeCount === 1 ? '' : 's'} (${cardsCount} card${cardsCount === 1 ? '' : 's'} in transit)`;
            banner.classList.remove('hidden');
        } else {
            banner.classList.add('hidden');
        }
    } catch (e) {
        console.debug('Could not load active TCGplayer orders banner:', e);
    }
}

async function consumeSharedInventoryFile() {
    if (!('caches' in window)) return;
    try {
        const cache = await caches.open(SHARE_CACHE_NAME);
        const cachedResp = await cache.match('/inventory/shared-csv');
        if (!cachedResp) return;

        const blob = await cachedResp.blob();
        const encodedName = cachedResp.headers.get('X-Shared-Filename') || '';
        let fileName = 'ManaBox_Collection.csv';
        if (encodedName) {
            try {
                fileName = decodeURIComponent(encodedName);
            } catch (_) {
                fileName = encodedName;
            }
        }
        await cache.delete('/inventory/shared-csv');

        if (window.history && window.history.replaceState) {
            const cleanUrl = new URL(window.location.href);
            cleanUrl.searchParams.delete('shared');
            window.history.replaceState({}, document.title, cleanUrl.pathname + cleanUrl.search + cleanUrl.hash);
        }

        openUploadModal();
        const sharedFile = new File([blob], fileName, { type: blob.type || 'text/csv' });
        await validateAndSelectCsvFile(sharedFile);
    } catch (err) {
        console.debug('Failed to consume shared CSV:', err);
    }
}

// Initial load on page ready (default to 25 per page on mobile viewports for faster initial render)
document.addEventListener('DOMContentLoaded', () => {
    if (window.innerWidth < 640) {
        currentPerPage = 25;
        const sel = document.getElementById('selectPerPage');
        if (sel) sel.value = '25';
    }
    const urlParams = new URLSearchParams(window.location.search);
    const initialQ = urlParams.get('q');
    if (initialQ) {
        const input = document.getElementById('inventorySearch');
        if (input) {
            input.value = initialQ;
            const clearBtn = document.getElementById('btnClearInventorySearch');
            if (clearBtn) clearBtn.classList.remove('hidden');
        }
    }
    if (window.CHIMERA_DRIVE_PICKER?.configured && window.gapi) {
        ensurePickerLoaded().catch(() => {});
    }
    if (urlParams.get('shared') === '1') {
        consumeSharedInventoryFile();
    } else if (urlParams.get('drive_browse') === '1') {
        if (window.history && window.history.replaceState) {
            const cleanUrl = new URL(window.location.href);
            cleanUrl.searchParams.delete('drive_browse');
            window.history.replaceState({}, document.title, cleanUrl.pathname + cleanUrl.search + cleanUrl.hash);
        }
        if (window.CHIMERA_DRIVE_PICKER) {
            window.CHIMERA_DRIVE_PICKER.driveOauthConnected = true;
        }
        openUploadModal();
        switchUploadTab('gdrive');
        openInAppDriveBrowser();
    }
    loadCardsPage(1);
    loadInventoryActiveOrdersBanner();
});
