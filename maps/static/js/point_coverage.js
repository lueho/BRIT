"use strict";

// Aggregate before clipping to the view. Otherwise a cell's count would change
// when panning across it. Each size divides the hundredth-degree overview.
function coverageGrid(overview, zoom) {
    if (zoom > 8) return overview;
    const scale = zoom <= 6 ? 10 : 20;
    const divisor = overview.scale / scale;
    const cells = new Map();
    for (const [x, y, count] of overview.cells) {
        const column = Math.floor(x / divisor);
        const row = Math.floor(y / divisor);
        const key = `${column},${row}`;
        if (!cells.has(key)) cells.set(key, [column, row, 0]);
        cells.get(key)[2] += count;
    }
    return {scale, cells: Array.from(cells.values())};
}

function createPointCoverage(map, config, renderer) {
    const status = document.getElementById('coverage-status');
    const legend = document.getElementById('coverage-legend');
    const total = document.getElementById('coverage-total');
    const browse = document.getElementById('coverage-browse');
    const locationPicker = browse?.querySelector('select');
    const palette = getComputedStyle(legend);
    const color = level => palette.getPropertyValue(`--coverage-${level}`).trim();
    const colors = {low: color('low'), mid: color('mid'), high: color('high')};
    const layer = L.layerGroup().addTo(map);
    // Keep selected cells and popups clear of the zoom controls, scale and attribution.
    const paddingTopLeft = [48, 8];
    const paddingBottomRight = [16, 60];
    let overview;
    let request;
    let recordRequest;
    let showingGrid = false;
    map.options.zoomSnap = 0.25;

    function zoomToCell(bounds) {
        // The count covers the entire cell, including trees near its edges.
        map.fitBounds(bounds, {maxZoom: map.getZoom() + 3, paddingTopLeft, paddingBottomRight});
    }

    // Canvas paths have no keyboard targets. Build the alternative controls
    // from the current layers only when requested, never on every pan.
    if (browse) {
        const container = map.getContainer();
        container.classList.add('brit-scroll-target');
        const action = browse.querySelector('button');
        browse.addEventListener('toggle', () => {
            if (!browse.open) return;
            action.textContent = showingGrid ? 'Zoom to cell' : 'View records';
            const precision = showingGrid ? 4 : 6;
            const options = layer.getLayers().map(item => {
                const {lat, lng} = showingGrid ? item.getBounds().getCenter() : item.getLatLng();
                const coordinates = `${lat.toFixed(precision)}, ${lng.toFixed(precision)}`;
                return new Option(`${coordinates} · ${item.options.recordCount}`, layer.getLayerId(item));
            });
            locationPicker.replaceChildren(...options);
        });
        action.addEventListener('click', () => {
            const item = layer.getLayer(locationPicker.value);
            if (!item) return;
            // Keep the controls below the sticky navigation when returning from the footer.
            container.scrollIntoView({block: 'start', behavior: 'instant'});
            if (showingGrid) {
                container.focus({preventScroll: true});
                zoomToCell(item.getBounds());
            } else {
                item.fire('click', {latlng: item.getLatLng(), focusPopup: true});
            }
        });
    }

    function clear(message) {
        request?.abort();
        layer.clearLayers();
        if (browse) {
            browse.hidden = true;
            browse.open = false;
            locationPicker.replaceChildren();
        }
        legend.hidden = true;
        showingGrid = false;
        status.textContent = message;
    }

    function drawGrid({scale, cells}, bounds) {
        let visible = 0;
        for (const [x, y, count] of cells) {
            const cell = L.latLngBounds([y / scale, x / scale], [(y + 1) / scale, (x + 1) / scale]);
            if (!bounds.intersects(cell)) continue;
            visible++;
            const fillColor = count < 100 ? colors.low : count < 1000 ? colors.mid : colors.high;
            L.rectangle(cell, {
                renderer, color: fillColor, weight: 0.5, fillOpacity: 0.88, smoothFactor: 0,
                bubblingMouseEvents: false, recordCount: count,
            }).bindTooltip(`${count.toLocaleString()} ${count === 1 ? 'record' : 'records'} · Zoom in`)
                .on('click', () => zoomToCell(cell))
                .addTo(layer);
        }
        status.textContent = visible ? `Records per ${1 / scale}° cell` : 'No records in this view';
        legend.hidden = false;
        showingGrid = true;
        if (browse) browse.hidden = !visible;
    }

    function coveragePopup(latlng) {
        const size = map.getSize();
        // Reserve another 48px on each axis for Leaflet's margins, wrapper and tip.
        const [left, top] = paddingTopLeft;
        const [right, bottom] = paddingBottomRight;
        const maxWidth = Math.min(360, size.x - left - right - 48);
        return L.popup({
            className: 'coverage-popup',
            minWidth: Math.min(180, maxWidth),
            maxWidth,
            maxHeight: Math.min(350, size.y - top - bottom - 48),
            autoPanPaddingTopLeft: paddingTopLeft,
            autoPanPaddingBottomRight: paddingBottomRight,
        }).setLatLng(latlng);
    }

    async function recordContent(id) {
        if (!config.inventoryRecords) {
            const url = buildUrl(config.featuresLayerGeometriesUrl, {[config.featuresIdParam]: id});
            const {features} = await fetchData(url);
            return [buildFeaturePopupContent(features[0], config.featuresPopupFields)];
        }

        recordRequest?.abort();
        recordRequest = new AbortController();
        const url = new URL(config.coverageUrl, window.location.origin);
        url.searchParams.set('record', id);
        const record = await fetchCoverage(url, recordRequest.signal);
        if (!record) return;
        const heading = document.createElement('strong');
        heading.className = 'text-break';
        heading.textContent = record.inventory;
        const link = document.createElement('a');
        link.href = record.detailsUrl;
        link.textContent = 'View details';
        return [heading, buildFeaturePopupContent(record, record.fields), link];
    }

    function showRecords(latlng, ids, focusPopup) {
        const content = document.createElement('div');
        content.className = 'd-flex flex-column h-100';
        const details = document.createElement('div');
        details.className = 'coverage-record-details';
        const popup = coveragePopup(latlng).setContent(content);
        const picker = ids.length > 1 ? document.createElement('select') : null;
        let selected;

        async function showRecord(id) {
            selected = id;
            details.textContent = 'Loading record…';
            try {
                const nodes = await recordContent(id);
                if (!nodes || selected !== id) return;
                details.replaceChildren(...nodes);
            } catch (error) {
                if (selected !== id || error.name === 'AbortError') return;
                details.textContent = 'Could not load this record.';
            }
            // Leaflet detaches the popup content while resizing it.
            const active = document.activeElement;
            popup.update();
            details.scrollTop = 0;
            if (active && (active === picker || active === details)) active.focus({preventScroll: true});
        }

        if (picker) {
            if (config.inventoryRecords) ids.sort();
            else ids.sort((a, b) => a - b);
            picker.className = 'form-select form-select-sm mb-2 flex-shrink-0';
            picker.setAttribute('aria-label', 'Records at this location');
            ids.forEach((id, index) => {
                const option = document.createElement('option');
                option.value = String(id);
                option.textContent = `Record ${index + 1} of ${ids.length}`;
                picker.append(option);
            });
            picker.addEventListener('change', () => showRecord(picker.value));
            content.append(picker);
        }
        content.append(details);
        showRecord(String(ids[0]));
        popup.openOn(map);
        if (focusPopup) {
            details.tabIndex = -1;
            (picker || details).focus({preventScroll: true});
        }
    }

    function drawPoints(points) {
        const locations = new Map();
        for (const [lng, lat, id, dataset] of points) {
            const key = `${lng},${lat}`;
            if (!locations.has(key)) locations.set(key, {lat, lng, ids: []});
            locations.get(key).ids.push(config.inventoryRecords ? `${dataset}:${id}` : id);
        }
        for (const {lat, lng, ids} of locations.values()) {
            const marker = L.circleMarker([lat, lng], {
                renderer, radius: ids.length > 1 ? 7 : 5, color: '#fff', weight: 1,
                fillColor: colors.mid, fillOpacity: 0.95, bubblingMouseEvents: false, recordCount: ids.length,
            });
            if (ids.length > 1) marker.bindTooltip(`${ids.length} records at this location`);
            marker.on('click', event => showRecords(event.latlng, ids, event.focusPopup)).addTo(layer);
        }
        if (browse) browse.hidden = !points.length;
        status.textContent = points.length
            ? `${points.length.toLocaleString()} ${points.length === 1 ? 'record' : 'records'} in this view`
            : 'No records in this view';
    }

    async function fetchCoverage(url, signal, method = 'GET') {
        const response = await fetch(url, {method, signal, cache: 'no-store'});
        if (signal.aborted) return;
        if (config.inventoryRecords && response.status === 409) {
            // A new inventory needs its own credits. Stop moveend from
            // restoring the old overview while waiting for a page reload.
            hide();
            config.onInventoriesChanged?.();
            document.getElementById('inventories').remove();
            document.getElementById('coverage-notices')?.remove();
            status.textContent = 'Published inventories changed.';
            const reset = document.getElementById('coverage-reset');
            reset.textContent = 'Reload map';
            reset.href = window.location.pathname;
            return;
        }
        if (!response.ok) throw new Error('Coverage unavailable');
        if (method === 'HEAD') return true;
        const data = await response.json();
        if (!signal.aborted) return data;
    }

    async function load(url, method) {
        request = new AbortController();
        const {signal} = request;
        try {
            return await fetchCoverage(url, signal, method);
        } catch {
            if (!signal.aborted) status.textContent = 'Could not load coverage. Reload the map to retry.';
        }
    }

    async function refresh(revalidate = true) {
        clear('Loading records…');
        const url = new URL(config.coverageUrl, window.location.origin);
        if (config.filtered && !overview.cells.length) {
            if (revalidate && !await load(url, 'HEAD')) return;
            status.textContent = 'No matches. Change or clear the filters.';
            return;
        }
        const bounds = map.getBounds();
        const zoom = map.getZoom();
        if (zoom >= 13 && bounds.getEast() - bounds.getWest() <= 0.5
            && bounds.getNorth() - bounds.getSouth() <= 0.5) {
            url.searchParams.set('bbox', bounds.toBBoxString());
            const data = await load(url);
            if (!data) return;
            if (data.points) drawPoints(data.points);
            else drawGrid(data, bounds);
        } else {
            // The browser can reuse a grid only while the same inventories
            // and credits are public. The initial GET checked this already.
            if (config.inventoryRecords && revalidate && !await load(url, 'HEAD')) return;
            drawGrid(coverageGrid(overview, zoom), bounds);
        }
    }

    function onVisible() {
        if (!document.hidden) refresh();
    }

    async function show(fitted) {
        clear('Loading coverage…');
        const data = await load(new URL(config.coverageUrl, window.location.origin));
        if (!data) return;
        overview = data;
        if (total) {
            const n = overview.cells.reduce((sum, cell) => sum + cell[2], 0);
            const noun = n === 1 ? 'record' : 'records';
            total.textContent = `${n.toLocaleString()} ${config.filtered ? 'matching ' : ''}${noun}`;
        }
        if (!fitted && overview.cells.length) {
            const bounds = L.latLngBounds([]);
            for (const [x, y] of overview.cells) {
                bounds.extend([y / overview.scale, x / overview.scale]);
                bounds.extend([(y + 1) / overview.scale, (x + 1) / overview.scale]);
            }
            map.fitBounds(bounds, fitBoundsOptions(bounds));
        }
        map.on('moveend', refresh);
        if (config.inventoryRecords) {
            map.on('click', showGap);
            document.addEventListener('visibilitychange', onVisible);
        }
        await refresh(false);
    }

    function hide() {
        recordRequest?.abort();
        if (total) total.textContent = '';
        map.off('moveend', refresh);
        if (config.inventoryRecords) {
            map.off('click', showGap);
            document.removeEventListener('visibilitychange', onVisible);
        }
        map.closePopup();
        clear(config.loadFeatures ? 'Filtered records' : 'Loading coverage…');
    }

    function showGap(event) {
        if (showingGrid) {
            const message = config.filtered ? 'No matches in this cell.' : 'No records in this cell.';
            coveragePopup(event.latlng).setContent(message).openOn(map);
        }
    }

    return {
        show, hide, showGap,
        regionStyle: {color: '#516477', weight: 1.5, fillColor: color('empty'), fillOpacity: 0.46},
    };
}
