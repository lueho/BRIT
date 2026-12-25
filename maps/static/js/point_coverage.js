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
    const palette = getComputedStyle(legend);
    const color = level => palette.getPropertyValue(`--coverage-${level}`).trim();
    const colors = {low: color('low'), mid: color('mid'), high: color('high')};
    const layer = L.layerGroup().addTo(map);
    let overview;
    let request;
    let showingGrid = false;
    map.options.zoomSnap = 0.25;

    function clear(message) {
        request?.abort();
        layer.clearLayers();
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
                bubblingMouseEvents: false,
            }).bindTooltip(`${count.toLocaleString()} ${count === 1 ? 'record' : 'records'} · Zoom in`)
                .on('click', event => map.setView(event.latlng, Math.min(map.getZoom() + 3, map.getMaxZoom())))
                .addTo(layer);
        }
        status.textContent = visible ? `Records per ${1 / scale}° cell` : 'No records in this view';
        legend.hidden = false;
        showingGrid = true;
    }

    async function showRecord(latlng, id) {
        const popup = L.popup({maxWidth: 360}).setLatLng(latlng).setContent('Loading record…').openOn(map);
        try {
            const url = buildUrl(config.featuresLayerGeometriesUrl, {[config.featuresIdParam]: id});
            const {features} = await fetchData(url);
            popup.setContent(buildFeaturePopupContent(features[0], config.featuresPopupFields));
        } catch {
            popup.setContent('Could not load this record.');
        }
    }

    function drawPoints(points) {
        for (const [lng, lat, id] of points) {
            L.circleMarker([lat, lng], {
                renderer, radius: 5, color: '#fff', weight: 1,
                fillColor: colors.mid, fillOpacity: 0.95, bubblingMouseEvents: false,
            }).on('click', event => showRecord(event.latlng, id)).addTo(layer);
        }
        status.textContent = points.length
            ? `${points.length.toLocaleString()} ${points.length === 1 ? 'record' : 'records'} in this view`
            : 'No records in this view';
    }

    async function load(url) {
        request = new AbortController();
        const {signal} = request;
        try {
            const response = await fetch(url, {signal, cache: 'no-store'});
            if (!response.ok) throw new Error('Coverage unavailable');
            const data = await response.json();
            if (!signal.aborted) return data;
        } catch {
            if (!signal.aborted) status.textContent = 'Could not load coverage. Reload the map to retry.';
        }
    }

    async function refresh() {
        clear('Loading records…');
        const bounds = map.getBounds();
        const zoom = map.getZoom();
        if (zoom >= 13 && bounds.getEast() - bounds.getWest() <= 0.5
            && bounds.getNorth() - bounds.getSouth() <= 0.5) {
            const url = new URL(config.coverageUrl, window.location.origin);
            url.searchParams.set('bbox', bounds.toBBoxString());
            const data = await load(url);
            if (!data) return;
            if (data.points) drawPoints(data.points);
            else drawGrid(data, bounds);
        } else {
            drawGrid(coverageGrid(overview, zoom), bounds);
        }
    }

    async function show(fitted) {
        clear('Loading coverage…');
        const data = await load(new URL(config.coverageUrl, window.location.origin));
        if (!data) return;
        overview = data;
        if (!fitted && overview.cells.length) {
            const bounds = L.latLngBounds([]);
            for (const [x, y] of overview.cells) {
                bounds.extend([y / overview.scale, x / overview.scale]);
                bounds.extend([(y + 1) / overview.scale, (x + 1) / overview.scale]);
            }
            map.fitBounds(bounds, fitBoundsOptions(bounds));
        }
        map.on('moveend', refresh);
        await refresh();
    }

    function hide() {
        map.off('moveend', refresh);
        map.closePopup();
        clear(config.loadFeatures ? 'Filtered records' : 'Loading coverage…');
    }

    function showGap(event) {
        if (showingGrid) {
            L.popup().setLatLng(event.latlng).setContent('No records in this cell.').openOn(map);
        }
    }

    return {
        show, hide, showGap,
        regionStyle: {color: '#516477', weight: 1.5, fillColor: color('empty'), fillOpacity: 0.46},
    };
}
