"use strict";

// Load 'lib/turf-inside/inside.min.js' script before this
// Load 'js/maps.js' script before this
// format_utils.js and map_feature_utils.js are loaded by the base template

// Element ids rendered by the template. Centralised here so markup changes
// only need to touch one place.
const DOM_IDS = {
    mapContext: 'map-context',
    actionsHint: 'map-actions-hint',
    summaryContainer: 'summary-container',
    summaryTab: 'summary-tab',
    clearSelection: 'btn-clear-selection',
    collectionCreate: 'btn-collection-create',
    collectionDetail: 'btn-collection-detail',
    collectionUpdate: 'btn-collection-update',
    collectionCopy: 'btn-collection-copy',
    collectionDelete: 'btn-collection-delete',
    privateMapLink: 'link-map-private',
    publicMapLink: 'link-map-public',
    collectionsAsListButton: 'btn-collections-as-list',
    collectionsAsListLink: 'link-collections-as-list',
};

// Rebind .modal-link elements (e.g. after rewriting a button href). Handled by
// modal_links.js, which is loaded by the base templates.
function requestModalLinkRewire() {
    document.dispatchEvent(new CustomEvent('brit:rewire-modal-links'));
}

// The features layer exposed by maps.js via a global lexical binding.
function getFeaturesLayer() {
    return (typeof featuresLayer !== 'undefined') ? featuresLayer : null;
}

const fieldConfig = createFieldConfig({
    catchment: true,
    collector: true,
    collection_system: true,
    waste_category: true,
    allowed_materials: {
        include: false,
        format: (value) => {
            if (!value) return '';
            const str = Array.isArray(value) ? value.join(', ') : value;
            return formatList(str, ', ');
        }
    },
    forbidden_materials: {
        include: false,
        format: (value) => {
            if (!value) return '';
            const str = Array.isArray(value) ? value.join(', ') : value;
            return formatList(str, ', ');
        }
    },
    fee_system: true,
    population: {
        include: false,
        format: (value) => value ? value.toLocaleString() : ''
    },
    population_density: {
        include: false,
        format: (value) => value ? value.toFixed(2) : ''
    },
    comments: {
        include: false,
        format: (value) => formatList(value, '; ')
    },
    valid_from: {
        include: false,
        format: (value) => value ? new Date(value).toLocaleDateString() : ''
    },
    lastmodified_at: {
        include: false,
        format: (value) => value ? new Date(value).toLocaleDateString() : ''
    },
    sources: {
        include: false,
        format: (value) => {
            if (!value) return '';
            // Handle both array (from API) and string formats
            const urlString = Array.isArray(value) ? value.join(', ') : value;
            const urlList = formatUrls(urlString);
            return urlList ? `<ul class="list-disc pl-4">${urlList}</ul>` : '';
        }
    }
});

function enableBtn(el) {
    if (!el) return;
    el.classList.remove('disabled');
    el.removeAttribute('aria-disabled');
    el.removeAttribute('tabindex');
    if (el.title && el.title.indexOf('Select a collection') !== -1) {
        el.removeAttribute('title');
    }
}

function disableBtn(el, title) {
    if (!el) return;
    el.classList.add('disabled');
    el.setAttribute('aria-disabled', 'true');
    el.setAttribute('tabindex', '-1');
    if (title) el.setAttribute('title', title);
}

function getScope() {
    const params = new URLSearchParams(window.location.search);
    return (params.get('scope') || 'published').toLowerCase();
}

function getContextFlag(flag) {
    // Read flags rendered as data-* attributes in the template (no JS in template)
    try {
        const ctx = document.getElementById(DOM_IDS.mapContext);
        if (!ctx) return null;
        const value = ctx.dataset[flag];
        if (value === undefined) return null;
        if (value === 'true') return true;
        if (value === 'false') return false;
    } catch (_) {
        return null;
    }
}

function getCurrentUserId() {
    try {
        const ctx = document.getElementById(DOM_IDS.mapContext);
        if (!ctx) return null;
        const uid = ctx.dataset.userId;
        if (!uid) return null;
        const parsed = parseInt(uid, 10);
        return Number.isNaN(parsed) ? null : parsed;
    } catch (_) {
        return null;
    }
}

function hideSelectionHint() {
    const hint = document.getElementById(DOM_IDS.actionsHint);
    if (hint) hint.classList.add('d-none');
}

// --- Selection helpers used by featureClickHandler ---
let __wc_lastSelectedLayer = null;

function resetFeatureStyles(featureGroup) {
    try {
        if (!featureGroup) return;
        if (typeof featuresLayerStyle === 'object') {
            resetMapFeatureStyles(featureGroup, { style: featuresLayerStyle, demote: 'none' });
        }
        __wc_lastSelectedLayer = null;
    } catch (_) { /* ignore styling errors */ }
}

function selectFeature(layer) {
    try {
        if (!layer) return;
        // Reset previously selected (if any)
        if (__wc_lastSelectedLayer && typeof __wc_lastSelectedLayer.setStyle === 'function' && typeof featuresLayerStyle === 'object') {
            __wc_lastSelectedLayer.setStyle(featuresLayerStyle);
        }
        __wc_lastSelectedLayer = layer;
        // Apply a highlighted style to the current selection
        const base = (typeof featuresLayerStyle === 'object' && featuresLayerStyle) || {};
        const highlight = Object.assign({}, base, {
            color: '#FF6600',
            weight: typeof base.weight === 'number'
                ? Math.max(2, base.weight + 3)
                : 5,
            fillOpacity: typeof base.fillOpacity === 'number'
                ? Math.min(1, base.fillOpacity + 0.15)
                : 0.65
        });
        // Ensures the selected layer is drawn above overlapping polygons
        selectMapFeature(layer, { style: highlight });
    } catch (_) { /* ignore styling errors */ }
}

function featureClickHandler(e, featureGroup) {
    // Always compute intersecting features at the click location so overlapping polygons show a list

    const point = { type: 'Point', coordinates: [e.latlng.lng, e.latlng.lat] };
    const intersectingFeatures = new Set();

    try {
        featureGroup.eachLayer(layer => {
            try {
                if (layer && layer.toGeoJSON && layer instanceof L.Polygon) {
                    const gj = layer.toGeoJSON();
                    const poly = gj && gj.geometry ? { type: 'Feature', geometry: gj.geometry, properties: {} } : null;
                    if (poly && turf.inside(point, poly)) {
                        intersectingFeatures.add(layer);
                    }
                }
            } catch (_) { /* ignore */ }
        });
    } catch (_) { /* ignore */ }

    // If Leaflet gave us a specific layer for the click, ensure it is included
    try {
        if (e && e.layer && e.layer.feature && e.layer instanceof L.Polygon) {
            intersectingFeatures.add(e.layer);
        }
    } catch (_) { /* ignore */ }

    let catchment = "No features found";
    const links = [];

    if (intersectingFeatures.size === 0) {
        // Nothing found; keep defaults
    } else if (intersectingFeatures.size === 1) {
        // Auto-select the single item
        const layer = [...intersectingFeatures][0];
        const fid = layer.feature && layer.feature.properties ? layer.feature.properties.id : null;
        if (fid != null) {
            SelectionController.select(fid, layer);
        } else {
            selectFeature(layer);
        }
        try {
            catchment = layer.feature.properties.catchment;
            links.push(buildFeaturePopupLink(layer.feature.properties, false));
        } catch (_) { /* ignore */ }
    } else {
        // Multiple overlaps: list all choices without pre-highlighting
        try { catchment = [...intersectingFeatures][0].feature.properties.catchment; } catch (_) { }
        [...intersectingFeatures].forEach(f => {
            try {
                links.push(buildFeaturePopupLink(f.feature.properties, true));
            } catch (_) { /* ignore */ }
        });
    }

    try {
        map.openPopup(buildFeatureClickPopupContent(catchment, links), e.latlng, { offset: L.point(0, -24) });
    } catch (_) { /* ignore */ }
}

// Feature names come from user-created records, so popup and tooltip content is
// built as DOM nodes with textContent and never parsed as HTML.
function buildFeatureTextNode(tagName, value) {
    const node = document.createElement(tagName);
    node.textContent = value === null || value === undefined ? '' : String(value);
    return node;
}

function buildFeaturePopupLink(properties, selectable) {
    const fid = properties.id;
    const link = buildFeatureTextNode('a', `${properties.waste_category} - ${properties.collection_system}`);
    link.href = getDetailUrlForId(fid);
    if (selectable) {
        link.dataset.wcSelect = String(fid);
    }
    return link;
}

function buildFeatureClickPopupContent(catchment, links) {
    const container = document.createElement('div');
    container.appendChild(buildFeatureTextNode('strong', catchment));
    links.forEach(link => {
        container.appendChild(document.createElement('br'));
        container.appendChild(link);
    });
    return container;
}

function createFeatureLayerBindings(featuresLayer) {
    featuresLayer.bindTooltip(function (layer) {
        return buildFeatureTextNode('span', layer.feature.properties.catchment);
    });

    featuresLayer.bindPopup(function (layer) {
        return buildFeatureTextNode('span', layer.feature.properties.catchment);
    });

    featuresLayer.on('click', e => featureClickHandler(e, featuresLayer));
}

// --- Helpers for selection and navigation from popups ---
function getDetailUrlForId(feature_id) {
    try {
        const detailBtn = document.getElementById(DOM_IDS.collectionDetail);
        const tmpl = detailBtn && detailBtn.dataset && detailBtn.dataset.hrefTemplate;
        if (!tmpl) return '#';
        // Build ?next=<current path with filters>
        let filter_params;
        try { filter_params = parseFilterParameters(); } catch (_) { filter_params = new URLSearchParams(window.location.search); }
        try { filter_params.set('scope', getScope()); } catch (_) { }
        filter_params.set('load_features', 'true');
        const nextTarget = window.location.pathname + '?' + filter_params.toString();
        const params = new URLSearchParams();
        params.set('next', nextTarget);
        const base = tmpl.replace('__pk__', String(feature_id));
        const sep = base.indexOf('?') === -1 ? '?' : '&';
        return base + sep + params.toString();
    } catch (_) { return '#'; }
}

function highlightFeatureById(fid, featureGroup) {
    try {
        const group = featureGroup || getFeaturesLayer();
        if (!group || typeof group.eachLayer !== 'function') return;
        group.eachLayer(layer => {
            try {
                const props = layer && layer.feature && layer.feature.properties;
                if (props && String(props.id) === String(fid)) {
                    selectFeature(layer);
                }
            } catch (_) { /* ignore */ }
        });
    } catch (_) { /* ignore */ }
}

function selectFromPopup(fid, event) {
    let allowDefault = false;
    try {
        if (event) {
            allowDefault = !!(event.ctrlKey || event.metaKey || event.shiftKey || event.button === 1);
        }
    } catch (_) { /* ignore */ }
    try {
        SelectionController.select(fid);
    } catch (_) { }
    try {
        if (event && typeof event.preventDefault === 'function' && !allowDefault) {
            event.preventDefault();
        }
    } catch (_) { /* ignore */ }
    try { if (typeof map !== 'undefined' && map && typeof map.closePopup === 'function') { map.closePopup(); } } catch (_) { }
    if (allowDefault) {
        return true;
    }
    return false;
}

// Popup links carry data-wc-select instead of an inline onclick handler; the
// delegated listener works regardless of when the popup enters the DOM.
document.addEventListener('click', function (event) {
    const link = event.target && typeof event.target.closest === 'function'
        ? event.target.closest('a[data-wc-select]')
        : null;
    if (!link) return;
    selectFromPopup(link.dataset.wcSelect, event);
});

// --- SelectionController: central state for current selection ---
const SelectionController = (function () {
    let currentId = null;
    function select(fid, layer) {
        try { currentId = String(fid); } catch (_) { currentId = fid; }
        try {
            if (layer) {
                selectFeature(layer);
            } else {
                highlightFeatureById(fid, getFeaturesLayer());
            }
        } catch (_) { }
        try { ButtonManager.reset(); } catch (_) { }
        try { showSummaryLoading(); } catch (_) { }
        try { scrollToSummaries(); } catch (_) { }
        try { getFeatureDetails(fid); } catch (_) { }
        try { window.dispatchEvent(new CustomEvent('wc-selection-changed', { detail: { id: currentId } })); } catch (_) { }
    }
    function getSelectedId() { return currentId; }
    return { select, getSelectedId };
})();

// --- Show a loading indicator while details are fetched ---
function showSummaryLoading() {
    try {
        const c = document.getElementById(DOM_IDS.summaryContainer);
        if (c) {
            c.innerHTML = '<div class="text-center my-3"><div class="spinner-border text-secondary" role="status" aria-label="Loading"><span class="visually-hidden">Loading...</span></div></div>';
        }
    } catch (_) { /* ignore */ }
}

function clearSummary() {
    try {
        const c = document.getElementById(DOM_IDS.summaryContainer);
        if (c) { c.innerHTML = '<p class="card-text">Select a collection on the map to view its details.</p>'; }
    } catch (_) { /* ignore */ }
}

(function hookGetFeatureDetailsWithSpinner() {
    const prev = typeof window.getFeatureDetails === 'function' ? window.getFeatureDetails : null;
    if (!prev) return;
    window.getFeatureDetails = async function (fid) {
        try { showSummaryLoading(); } catch (_) { }
        return await prev(fid);
    };
})();

(function hookRenderSummaries() {
    const original = typeof window.renderSummaries === 'function' ? window.renderSummaries : null;
    if (!original) return;

    window.renderSummaries = function (featureInfos) {
        try { original(featureInfos); } catch (e) { console.warn('Original renderSummaries failed:', e); }
        try {
            const container = document.getElementById(DOM_IDS.summaryContainer);
            if (container && (!container.textContent || container.textContent.trim() === '')) {
                clearSummary();
            }
        } catch (_) { /* ignore */ }
    };
})();

function scrollToSummaries() {
    try {
        const summaryTab = document.getElementById(DOM_IDS.summaryTab);
        if (summaryTab && typeof bootstrap !== 'undefined' && bootstrap.Tab) {
            bootstrap.Tab.getOrCreateInstance(summaryTab).show();
        }
    } catch (_) { /* ignore */ }
}

function updateUrls(feature_id) {
    // Build next URL as the current page with current filters and load_features=true
    let filter_params;
    try {
        filter_params = parseFilterParameters();
    } catch (_) {
        filter_params = new URLSearchParams(window.location.search);
    }
    filter_params.set('load_features', 'true');
    // Preserve scope from current URL so we return to the same view (published/private/review)
    try { filter_params.set('scope', getScope()); } catch (_) { }
    const nextTarget = window.location.pathname + '?' + filter_params.toString();
    const params = new URLSearchParams();
    params.set('next', nextTarget);

    try {
        const create_button = document.getElementById(DOM_IDS.collectionCreate);
        const create_url = create_button.dataset.hrefTemplate + '?' + params.toString();
        create_button.setAttribute('href', create_url);
    } catch (error) {
        console.warn(`Create button not updated: ${error}`);
    }

    try {
        const detail_button = document.getElementById(DOM_IDS.collectionDetail);
        const detail_url = detail_button.dataset.hrefTemplate.replace('__pk__', feature_id.toString());
        detail_button.setAttribute('href', detail_url);
        detail_button.classList.remove('d-none');
    } catch (error) {
        console.warn(`Detail button not updated: ${error}`);
    }

    try {
        const update_button = document.getElementById(DOM_IDS.collectionUpdate);
        const update_url = update_button.dataset.hrefTemplate.replace('__pk__', feature_id.toString()) + '?' + params.toString();
        update_button.setAttribute('href', update_url);
    } catch (error) {
        console.warn(`Update button not updated: ${error}`);
    }

    try {
        const copy_button = document.getElementById(DOM_IDS.collectionCopy);
        const copy_url = copy_button.dataset.hrefTemplate.replace('__pk__', feature_id.toString()) + '?' + params.toString();
        copy_button.setAttribute('href', copy_url);
    } catch (error) {
        console.warn(`Copy button not updated: ${error}`);
    }

    try {
        const delete_button = document.getElementById(DOM_IDS.collectionDelete);
        const delete_url = delete_button.dataset.hrefTemplate.replace('__pk__', feature_id.toString()) + '?' + params.toString();
        // Set the href so modal_links.js can read it; then rebind
        delete_button.setAttribute('href', delete_url);
        // Allow re-bind by removing the guard class
        try { delete_button.classList.remove('bmf-bound'); } catch (_) { }
        try { requestModalLinkRewire(); } catch (_) { /* ignore */ }
    } catch (error) {
        console.warn(`Delete button not updated: ${error}`);
    }

    // Selection hint off; button enablement handled by ButtonManager.apply()
    hideSelectionHint();
    try {
        const clearBtn = document.getElementById(DOM_IDS.clearSelection);
        if (clearBtn) clearBtn.classList.remove('d-none');
    } catch (_) { /* ignore */ }
}

function addDetailViewButton() {

}

function clickedPrivateMapButton() {
    const privateMapLink = document.getElementById(DOM_IDS.privateMapLink);
    window.location.href = privateMapLink.dataset.hrefTemplate + '?' + parseFilterParameters().toString();
}

function clickedPublicMapButton() {
    const publicMapLink = document.getElementById(DOM_IDS.publicMapLink);
    console.log(publicMapLink.dataset.hrefTemplate);
    window.location.href = publicMapLink.dataset.hrefTemplate + '?' + parseFilterParameters().toString();
}

function clickedListButton() {
    const listButton = document.getElementById(DOM_IDS.collectionsAsListButton);
    window.location.href = listButton.dataset.hrefTemplate + '?' + parseFilterParameters().toString();
}

function clickedListLink() {
    const listLink = document.getElementById(DOM_IDS.collectionsAsListLink);
    window.location.href = listLink.dataset.hrefTemplate + '?' + parseFilterParameters().toString();
}

function adaptMapConfig() {
    mapConfig.layerOrder = ['features', 'region', 'catchment'];
}

// --- Ensure dataset version (dv) travels with feature layer filter params ---
(function hookFeaturesLayerFilterParams() {
    function getDatasetVersion() {
        try {
            const ctx = document.getElementById(DOM_IDS.mapContext);
            if (!ctx) return null;
            const dv = ctx.dataset.dv;
            return dv || null;
        } catch (_) { return null; }
    }

    const original = typeof window.getFeaturesLayerFilterParameters === 'function'
        ? window.getFeaturesLayerFilterParameters
        : null;

    window.getFeaturesLayerFilterParameters = function () {
        let params;
        try {
            params = original ? original() : new URLSearchParams(window.location.search);
        } catch (_) {
            params = new URLSearchParams(window.location.search);
        }
        try {
            const dv = getDatasetVersion();
            if (dv) params.set('dv', dv);
        } catch (_) { /* ignore */ }
        return params;
    };
})();

// --- Ensure detail fetch includes current scope so owners can retrieve private items ---
(function hookFetchFeatureDetails() {
    let __wc_currentFetchAbort = null;
    const prevFetch = typeof window.fetchFeatureDetails === 'function' ? window.fetchFeatureDetails : null;
    window.fetchFeatureDetails = async function (feature) {
        try {
            // Abort any pending request
            try { if (__wc_currentFetchAbort) { __wc_currentFetchAbort.abort(); } } catch (_) { }
            __wc_currentFetchAbort = new AbortController();

            // Try to reproduce maps.js behavior but add scope query
            let featureId = typeof feature === 'object' ? (feature.id || (feature.properties && feature.properties.id)) : feature;
            featureId = String(featureId);
            if (!Number.isInteger(parseInt(featureId))) {
                console.warn('Invalid feature id:', featureId);
                if (prevFetch) return prevFetch(feature);
                return Promise.reject(new Error('Invalid feature id'));
            }

            const base = (window.mapConfig && window.mapConfig.featuresLayerDetailsUrlTemplate) || '';
            if (!base) {
                if (prevFetch) return prevFetch(feature);
                return Promise.reject(new Error('Missing details URL template'));
            }
            let url = base + featureId + '/';
            try {
                const scope = getScope();
                const sep = url.indexOf('?') === -1 ? '?' : '&';
                url = url + sep + 'scope=' + encodeURIComponent(scope);
            } catch (_) { /* ignore */ }

            const response = await fetch(url, { signal: __wc_currentFetchAbort.signal });
            if (!response.ok) throw new Error('HTTP ' + response.status);
            return await response.json();
        } catch (e) {
            if (e && e.name === 'AbortError') {
                // Silently ignore aborted requests
                return new Promise(() => { });
            }
            console.warn('fetchFeatureDetails override failed, delegating to original:', e);
            if (prevFetch) return prevFetch(feature);
            throw e;
        }
    };
})();

// --- Permission-driven enable/disable of actions on selection ---
// --- ButtonManager (Step 2): centralize enabling/disabling based on server policy when available ---
const ButtonManager = (function () {
    function buildNextParams() {
        let filter_params;
        try {
            filter_params = parseFilterParameters();
        } catch (_) {
            filter_params = new URLSearchParams(window.location.search);
        }
        try { filter_params.set('scope', getScope()); } catch (_) { }
        filter_params.set('load_features', 'true');
        const nextTarget = window.location.pathname + '?' + filter_params.toString();
        const params = new URLSearchParams();
        params.set('next', nextTarget);
        return params;
    }

    function apply(data) {
        try {
            const nextParams = buildNextParams();

            try {
                const detailBtn = document.getElementById(DOM_IDS.collectionDetail);
                if (detailBtn) {
                    const tmpl = detailBtn.dataset.hrefTemplate;
                    if (tmpl) {
                        const detailUrl = tmpl.replace('__pk__', data.id);
                        const sep = detailUrl.indexOf('?') === -1 ? '?' : '&';
                        detailBtn.setAttribute('href', detailUrl + sep + nextParams.toString());
                        detailBtn.classList.remove('d-none');
                    } else {
                        detailBtn.classList.add('d-none');
                    }
                }
            } catch (_) { }

            try {
                const updateBtn = document.getElementById(DOM_IDS.collectionUpdate);
                if (updateBtn) {
                    const tmpl = updateBtn.dataset.hrefTemplate;
                    if (tmpl) {
                        updateBtn.setAttribute('href', tmpl.replace('__pk__', data.id) + '?' + nextParams.toString());
                    }
                }
            } catch (_) { }

            try {
                const copyBtn = document.getElementById(DOM_IDS.collectionCopy);
                if (copyBtn) {
                    const tmpl = copyBtn.dataset.hrefTemplate;
                    if (tmpl) {
                        copyBtn.setAttribute('href', tmpl.replace('__pk__', data.id) + '?' + nextParams.toString());
                    }
                }
            } catch (_) { }

            try {
                const delBtn = document.getElementById(DOM_IDS.collectionDelete);
                if (delBtn) {
                    const tmpl = delBtn.dataset.hrefTemplate;
                    if (tmpl) {
                        const delUrl = tmpl.replace('__pk__', data.id) + '?' + nextParams.toString();
                        delBtn.setAttribute('href', delUrl);
                        try { delBtn.classList.remove('bmf-bound'); } catch (_) { }
                        try { requestModalLinkRewire(); } catch (_) { }
                    }
                }
            } catch (_) { }

            const policy = data && data.policy ? data.policy : null;
            try { console.debug('[WC] policy from server:', policy); } catch (_) { }
            let canUpdate = false, canDelete = false, canCopy = false;
            if (policy) {
                // Align strictly with permissions.py keys
                canUpdate = !!policy.can_edit;
                canDelete = !!policy.can_delete;
                canCopy = !!policy.can_duplicate;
            } else {
                // No policy provided: keep actions disabled and warn for diagnostics
                try { console.warn('[WC] Missing policy in feature details; actions remain disabled.'); } catch (_) { }
            }

            try { console.debug('[WC] computed button perms:', { canUpdate, canDelete, canCopy }); } catch (_) { }
            const updateBtn = document.getElementById(DOM_IDS.collectionUpdate);
            const delBtn = document.getElementById(DOM_IDS.collectionDelete);
            const copyBtn = document.getElementById(DOM_IDS.collectionCopy);

            if (updateBtn) { canUpdate ? enableBtn(updateBtn) : disableBtn(updateBtn, 'You do not have permission to edit this item.'); }
            if (delBtn) { canDelete ? enableBtn(delBtn) : disableBtn(delBtn, 'You do not have permission to delete this item.'); }
            if (copyBtn) { canCopy ? enableBtn(copyBtn) : disableBtn(copyBtn, 'You do not have permission to copy this item.'); }
        } catch (e) {
            console.warn('ButtonManager.apply failed:', e);
        }
    }

    function reset() {
        try { disableBtn(document.getElementById(DOM_IDS.collectionCopy), 'Select a collection on the map first'); } catch (_) { }
        try { disableBtn(document.getElementById(DOM_IDS.collectionUpdate), 'Select a collection on the map first'); } catch (_) { }
        try { disableBtn(document.getElementById(DOM_IDS.collectionDelete), 'Select a collection on the map first'); } catch (_) { }
        try { const d = document.getElementById(DOM_IDS.collectionDetail); if (d) d.classList.add('d-none'); } catch (_) { }
        try { const hint = document.getElementById(DOM_IDS.actionsHint); if (hint) hint.classList.remove('d-none'); } catch (_) { }
        try { const cs = document.getElementById(DOM_IDS.clearSelection); if (cs) cs.classList.add('d-none'); } catch (_) { }
    }

    return { apply, reset };
})();

(function hookRenderFeatureDetails() {
    // Keep original renderer
    const original = typeof window.renderFeatureDetails === 'function' ? window.renderFeatureDetails : null;

    window.renderFeatureDetails = function (data) {
        try { if (original) original(data); } catch (e) { console.warn('Original renderFeatureDetails failed:', e); }
        try {
            const container = document.getElementById(DOM_IDS.summaryContainer);
            if (container && (!container.textContent || container.textContent.trim() === '')) {
                clearSummary();
            }
        } catch (_) { /* ignore */ }
        try { ButtonManager.apply(data); } catch (e) { console.warn('ButtonManager.apply hook failed:', e); }
    };
})();

function clearSelection() {
    // Unhighlight the last selected feature
    try {
        if (__wc_lastSelectedLayer && typeof __wc_lastSelectedLayer.setStyle === 'function' && typeof featuresLayerStyle === 'object') {
            __wc_lastSelectedLayer.setStyle(featuresLayerStyle);
        }
        __wc_lastSelectedLayer = null;
    } catch (_) { /* ignore */ }

    // Reset buttons and UI state via ButtonManager
    try { ButtonManager.reset(); } catch (_) { }

    // Clear sidebar summary
    clearSummary();

    // Close any open popup
    try { if (typeof map !== 'undefined' && map && typeof map.closePopup === 'function') { map.closePopup(); } } catch (_) { }
    try { window.dispatchEvent(new CustomEvent('wc-selection-cleared')); } catch (_) { }
}

// (No duplicate SelectionController definitions)