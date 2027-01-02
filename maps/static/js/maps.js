"use strict";

// load filter_utils.js before this if filters are used within the map functionality

/**
 * Reserved namespace for the configuration data of a map. Each view with a map should provide a dictionary with the
 * following structure in the context. In the template, the dictionary should parse it and create a variable mapConfig
 * before running this file.
 * @namespace mapConfig
 * @property mapConfig.loadRegion // Can be used to prevent excessive traffic on first page load
 * @property mapConfig.regionLayerGeometriesUrl // Endpoint for fetching region geometries. Append query parameters as needed.
 * @property mapConfig.regionLayerDetailsUrlTemplate // Endpoint for fetching feature details. Append feature id before using.
 * @property mapConfig.regionId // If set, specific region is loaded
 * @property mapConfig.regionLayerStyle // Dictionary with Leaflet compatible style settings
 * @property mapConfig.loadCatchment // Can be used to prevent excessive traffic on first page load
 * @property mapConfig.catchmentId // If set, specific catchment is loaded
 * @property mapConfig.catchmentLayerGeometriesUrl // Endpoint for fetching catchment geometries. Append query parameters as needed.
 * @property mapConfig.catchmentLayerDetailsUrlTemplate // Endpoint for fetching feature details. Append feature id before using.
 * @property mapConfig.catchmentLayerStyle // Dictionary with Leaflet compatible style settings
 * @property mapConfig.loadFeatures // Can be used to prevent excessive traffic on first page load
 * @property mapConfig.coverageUrl // Unfiltered point collection grid and local viewports
 * @property mapConfig.featuresId // If set, specific feature is loaded
 * @property mapConfig.featuresLayerGeometriesUrl // Endpoint for fetching feature geometries. Append query parameters as needed.
 * @property mapConfig.featuresLayerDetailsUrlTemplate // Endpoint for fetching feature details. Append feature id before using.
 * @property mapConfig.featuresLayerSummariesUrl // Endpoint for fetching feature summaries. Append query parameters as needed.
 * @property mapConfig.featuresLayerStyle // Dictionary with Leaflet compatible style settings
 * @property mapConfig.loadFeaturesLayerSummary // If true, summary of all features are loaded on first page load.
 * @property mapConfig.applyFilterToFeatures // true: filter is parsed / false: query parameters from URL are used
 * @property mapConfig.adjustBoundsToLayer // Possible values: 'region', 'catchment', 'features'
 * @property mapConfig.layerOrder // Array defining the order of layers from bottom to top
 * @property mapConfig.showComposedOf // true: show composed_of borders for the current region
 * @property mapConfig.composedOfRegionId // region id used to fetch composed_of borders
 */

/**
 * For rendering information about map features, the namespace featureInfos is reserved.
 * @namespace featureInfos
 * @property featureInfos.summaries
 */

let map;
let regionLayer;
let catchmentLayer;
let featuresLayer;
let pointCoverage;
// Bumped per loadLayers call; companion fetchers check it before rendering so
// an out-of-order response from a superseded load cannot overwrite the map.
let mapLoadGeneration = 0;
let regionLayerStyle;
let catchmentLayerStyle;
let featuresLayerStyle;
const defaultLayerOrder = ['region', 'catchment', 'features'];

// --- Cache Configuration ---
const clientCacheConfig = {
    maxAge: 86400000, // 24 hours - version validation ensures freshness
    maxEntries: 500, // Maximum number of entries to keep in the cache
    cacheName: 'britMapsCache',
    cacheVersion: 3 // Increment to force cache invalidation on schema changes
};

function initializeDB() {
    return new Promise((resolve, reject) => {
        const request = indexedDB.open(clientCacheConfig.cacheName, clientCacheConfig.cacheVersion);

        request.onerror = event => {
            console.error('IndexedDB error:', event);
            reject('IndexedDB error');
        };

        request.onupgradeneeded = event => {
            const db = event.target.result;
            if (!db.objectStoreNames.contains('geojson')) {
                const geojsonStore = db.createObjectStore('geojson', { keyPath: 'url' });
                geojsonStore.createIndex('timestamp', 'timestamp'); // Add index for efficient cleanup
            }
        };

        request.onsuccess = event => {
            resolve(event.target.result);
        };
    });
}

async function storeInIndexedDB(url, data, version = null) {
    try {
        const db = await initializeDB();
        return new Promise((resolve, reject) => {
            const transaction = db.transaction(['geojson'], 'readwrite');
            const store = transaction.objectStore('geojson');

            const entry = {
                url: url,
                data: data,
                timestamp: Date.now(),
                version: version // Store server version for validation
            };

            const request = store.put(entry);

            request.onsuccess = () => resolve();
            request.onerror = event => {
                console.error('Error storing in IndexedDB:', event);
                reject(event);
            };
        });
    } catch (error) {
        console.warn('Error accessing IndexedDB:', error);
    }
}

function regionAssetUrlParts(url) {
    try {
        const parsed = new URL(url, window.location.origin);
        if (parsed.origin !== window.location.origin) {
            return null;
        }
        const match = parsed.pathname.match(/^\/maps\/regions\/(\d+)\/geojson\/([a-f0-9]{32})\.json$/);
        return match ? { regionId: match[1], version: match[2] } : null;
    } catch (error) {
        return null;
    }
}

function isImmutableRegionAssetUrl(url) {
    return regionAssetUrlParts(url) !== null;
}

async function getFromIndexedDB(url) {
    try {
        const db = await initializeDB();
        return new Promise((resolve, reject) => {
            const transaction = db.transaction(['geojson'], 'readonly');
            const store = transaction.objectStore('geojson');
            const request = store.get(url);

            request.onsuccess = event => {
                const entry = event.target.result;
                const reusable = isImmutableRegionAssetUrl(url)
                    || (Date.now() - entry?.timestamp) < clientCacheConfig.maxAge;
                if (entry && reusable) {
                    console.log(`Cache hit for: ${url}`);
                    // Return full entry including version for validation
                    resolve(entry);
                } else {
                    console.log(`Cache miss for: ${url}`);
                    resolve(null);
                }
            };

            request.onerror = event => {
                console.error('Error retrieving from IndexedDB:', event);
                reject(event);
            };
        });
    } catch (error) {
        console.warn('Error accessing IndexedDB:', error);
        return null;
    }
}

/**
 * Fetch the current data version from the server.
 * Used for cache validation before serving cached data.
 * @param {string} baseUrl - The base API URL (without /version/ suffix)
 * @returns {Promise<string|null>} The version string or null on error
 */
async function fetchDataVersion(baseUrl) {
    try {
        // Convert geojson URL to version URL
        const versionUrl = baseUrl.replace('/geojson/', '/version/');
        const response = await fetch(versionUrl, { method: 'GET' });
        if (!response.ok) {
            console.warn(`Version check failed: ${response.status}`);
            return null;
        }
        const data = await response.json();
        return data.version || response.headers.get('X-Data-Version');
    } catch (error) {
        console.warn('Error fetching data version:', error);
        return null;
    }
}

/**
 * Version-aware cache fetch with stale-while-revalidate pattern.
 * 1. Check IndexedDB for cached data
 * 2. If cached, validate version against server
 * 3. Return cached data if version matches, otherwise fetch fresh
 * @param {string} url - The full URL to fetch
 * @param {string} cacheKey - Normalized cache key
 * @returns {Promise<{data: object, fromCache: boolean}>}
 */
async function fetchWithVersionValidation(url, cacheKey) {
    // Check for cached data
    const cached = await getFromIndexedDB(cacheKey);
    const assetParts = regionAssetUrlParts(url);

    if (assetParts) {
        if (cached && cached.version === assetParts.version) {
            console.log(`Immutable asset cache hit for: ${cacheKey}`);
            return { data: cached.data, fromCache: true };
        }
    } else if (cached && cached.version) {
        // We have cached data with a version - validate it
        const currentVersion = await fetchDataVersion(url);

        if (currentVersion && currentVersion === cached.version) {
            console.log(`Version validated, using cached data for: ${cacheKey}`);
            return { data: cached.data, fromCache: true };
        } else {
            console.log(`Version mismatch (cached: ${cached.version}, current: ${currentVersion}), fetching fresh data`);
        }
    } else if (cached) {
        // Legacy cached data without version - still use timestamp-based validation
        console.log(`Using legacy cached data for: ${cacheKey}`);
        return { data: cached.data, fromCache: true };
    }

    // Fetch fresh data from server
    const response = await fetch(url);
    if (!response.ok) {
        throw new Error(`HTTP error ${response.status}: ${response.statusText}`);
    }

    const data = await response.json();
    const version = response.headers.get('X-Data-Version');

    // Store with version for future validation
    if (assetParts) {
        const cacheControl = response.headers.get('Cache-Control') || '';
        if (cacheControl.includes('immutable') && version === assetParts.version) {
            await storeInIndexedDB(cacheKey, data, version);
            await cleanupCache();
        }
    } else {
        await storeInIndexedDB(cacheKey, data, version);
        await cleanupCache();
    }

    return { data: data, fromCache: false };
}

function normalizeUrl(url) {
    try {
        const urlObj = new URL(url);
        urlObj.searchParams.delete("csrfmiddlewaretoken");

        // Remove any parameters with empty string values
        for (const [key, value] of Array.from(urlObj.searchParams.entries())) {
            if (value.trim() === "") {
                urlObj.searchParams.delete(key);
            }
        }
        // Sort query parameters for consistent cache keys
        urlObj.searchParams.sort();
        return urlObj.toString();
    } catch (e) {
        console.error("Error normalizing URL:", e);
        return url; // Fallback if URL parsing fails.
    }
}

// Function to clean up the cache if it exceeds the maximum number of entries (LRU)
async function cleanupCache() {
    try {
        const db = await initializeDB();
        const transaction = db.transaction(['geojson'], 'readwrite');
        const store = transaction.objectStore('geojson');
        const index = store.index('timestamp');
        const request = index.openCursor(null, 'prev'); // Get entries ordered by timestamp (oldest first)
        let count = 0;
        const keysToDelete = [];

        request.onsuccess = event => {
            const cursor = event.target.result;
            if (cursor) {
                count++;
                if (count > clientCacheConfig.maxEntries) {
                    keysToDelete.push(cursor.primaryKey);
                }
                cursor.continue();
            } else {
                // Delete the extra entries
                keysToDelete.forEach(key => store.delete(key));
                if (keysToDelete.length > 0) {
                    console.log(`Cleaned up ${keysToDelete.length} old cache entries.`);
                }
            }
        };

        request.onerror = event => {
            console.error('Error cleaning up cache:', event);
        };

    } catch (error) {
        console.warn('Error accessing IndexedDB for cache cleanup:', error);
    }
}

function showLoadingIndicator() {
    map.spin(true);
}

function hideLoadingIndicator() {
    map.spin(false);
}

function showMapOverlay() {
    const overlay = document.getElementById('map-overlay');
    if (overlay) overlay.classList.add('map-overlay-visible');
}

function hideMapOverlay() {
    const overlay = document.getElementById('map-overlay');
    if (overlay) overlay.classList.remove('map-overlay-visible');
}

function displayErrorMessage(error) {
    console.error(`An error occurred while fetching data: ${error}`);
    showMapError(error && error.message ? error.message : String(error));
}

function showMapError(message) {
    try {
        hideMapError();
        const alert = document.createElement('div');
        alert.id = 'map-error';
        alert.className = 'alert alert-warning alert-dismissible map-error';
        alert.setAttribute('role', 'alert');
        const text = document.createElement('span');
        text.textContent = message;
        const dismiss = document.createElement('button');
        dismiss.type = 'button';
        dismiss.className = 'btn-close';
        dismiss.setAttribute('aria-label', 'Dismiss map error');
        dismiss.addEventListener('click', hideMapError);
        alert.appendChild(text);
        alert.appendChild(dismiss);
        map.getContainer().parentElement.appendChild(alert);
    } catch (err) {
        console.warn('Map error could not be shown:', err);
    }
}

function hideMapError() {
    const alert = document.getElementById('map-error');
    if (alert) {
        alert.remove();
    }
}

function displayTimeoutError() {
    console.error("The request has timed out. Please try reducing the size of the dataset by setting more specific filter parameters.");
}

function prepareMapRefresh() {
    try {
        lockCustomElements();
    } catch (error) {
        console.warn('Custom elements were not locked', error);
    }
    if (typeof lockFilter === 'function') {
        try {
            lockFilter();
        } catch (error) {
            console.warn('Filter was not locked', error);
        }
    }
    showLoadingIndicator();
}

function clearMap() {
    map.eachLayer(layer => {
        if (layer instanceof L.GeoJSON) {
            map.removeLayer(layer);
        }
    });
}

function refreshMap(promises, filterParameters, timeLimit = 120000) {
    let promiseIsPending = true;
    Promise.all(promises)
        .then(() => {
            promiseIsPending = false;
            orderLayers();
            const fitted = adjustMapBounds(filterParameters);
            if (pointCoverage && !mapConfig.loadFeatures) {
                pointCoverage.show(fitted);
            }
            layersLoaded();
        })
        .catch(error => {
            promiseIsPending = false;
            displayErrorMessage(error);
        })
        .finally(cleanup);
    setTimeout(() => {
        if (promiseIsPending) {
            promiseIsPending = false;
            displayTimeoutError();
            cleanup();
        }
    }, timeLimit);
}

function updateUrlSearchParams() {
    if (typeof parseFilterParameters !== 'function') return;
    const params = parseFilterParameters();
    const url = new URL(window.location);
    url.search = params.toString();
    window.history.replaceState({}, '', url.toString());
    const tableLink = document.getElementById('map-table-link');
    if (tableLink) {
        tableLink.search = url.search;
    }
}

function cleanup() {
    hideLoadingIndicator();
    if (typeof unlockFilter === 'function') {
        try {
            unlockFilter();
        } catch (error) {
            console.warn('Filter was not unlocked', error);
        }
    }
    try {
        unlockCustomElements();
    } catch (error) {
        console.warn('Custom elements were not unlocked', error);
    }
    // Disabled form controls are not serialized, so this runs after unlocking.
    try {
        updateUrlSearchParams();
    } catch (error) {
        console.warn('URL search parameters were not updated:', error);
    }
}

function orderLayers(layerOrder = mapConfig.layerOrder || defaultLayerOrder) {
    if (!Array.isArray(layerOrder)) {
        console.error('Invalid layerOrder. Expected an array.');
        return;
    }

    const validKeys = ['region', 'catchment', 'features']; // Define valid layer keys
    const invalidKeys = layerOrder.filter(key => !validKeys.includes(key));
    if (invalidKeys.length > 0) {
        console.warn(`Unknown layer keys found: ${invalidKeys.join(', ')}`);
    }

    const validLayerOrder = layerOrder.filter(key => validKeys.includes(key));

    validLayerOrder.forEach((key, index) => {
        if (key === 'region') {
            regionLayer?.bringToFront();
        } else if (key === 'catchment') {
            catchmentLayer?.bringToFront();
        } else if (key === 'features') {
            featuresLayer?.bringToFront();
        }
    });
}


function setLayerOrder(layerOrder) {

    // If layerOrder is not a valid array, reset to default
    if (!Array.isArray(layerOrder) || layerOrder.length === 0) {
        console.warn('Invalid or empty layerOrder. Resetting to default.');
        mapConfig.layerOrder = defaultLayerOrder;
        return;
    }

    const validKeys = ['region', 'catchment', 'features'];
    const filteredLayerOrder = layerOrder.filter(key => validKeys.includes(key));

    if (filteredLayerOrder.length === 0) {
        console.warn('No valid keys in layerOrder. Resetting to default.');
        mapConfig.layerOrder = defaultLayerOrder;
        return;
    }

    mapConfig.layerOrder = filteredLayerOrder;
}

function getQueryParameters() {
    // Hook for pages to override. Default reads URL query params.
    return new URLSearchParams(window.location.search);
}

function transformSearchParams(params) {
    if (params instanceof URLSearchParams) {
        return params;
    } else {
        const result = new URLSearchParams();
        for (const [key, value] of Object.entries(params)) {
            if (Array.isArray(value)) {
                value.forEach(value_item => result.append(key, value_item));
            } else {
                result.append(key, value.toString());
            }
        }
        return result;
    }
}

async function fetchData(url) {
    try {
        const response = await fetch(url);
        if (!response.ok) {
            throw new Error(`HTTP error ${response.status}: ${response.statusText}`);
        }
        return await response.json();
    } catch (error) {
        console.error(`Error fetching data from ${url}:`, error);
        throw error;
    }
}

function validateParams(params, requiredKeys) {
    for (const key of requiredKeys) {
        if (!params || !(key in params)) {
            throw new Error(`Missing required parameter: ${key}`);
        }
    }
}

function buildUrl(base, params) {
    const url = new URL(base, window.location.origin);
    url.search = transformSearchParams(params).toString();
    return url.toString();
}

async function fetchRegionGeometry(params, isCurrent = () => true) {
    validateParams(params, ['id']);

    try {
        let geometriesUrl = mapConfig.regionLayerGeometriesUrl;
        const assetParts = regionAssetUrlParts(geometriesUrl);
        if (assetParts && String(params.id) !== assetParts.regionId) {
            geometriesUrl = mapConfig.regionLayerDynamicGeometriesUrl;
            if (!geometriesUrl) {
                throw new Error(`No geometry endpoint configured for region ${params.id}`);
            }
        }
        const url = buildUrl(geometriesUrl, { id: params.id });
        const cacheKey = normalizeUrl(url);
        const { data } = await fetchWithVersionValidation(url, cacheKey);
        if (!isCurrent()) return;
        renderRegion(data);
    } catch (error) {
        if (!isCurrent()) return;
        console.error('Error fetching region geometry:', error);
        displayErrorMessage(error);
    }
}

async function fetchCatchmentGeometry(params, isCurrent = () => true) {
    validateParams(params, ['id']);
    const url = buildUrl(mapConfig.catchmentLayerGeometriesUrl, { id: params.id });
    const cacheKey = normalizeUrl(url);

    try {
        const { data } = await fetchWithVersionValidation(url, cacheKey);
        if (!isCurrent()) return;
        renderCatchment(data);
    } catch (error) {
        if (!isCurrent()) return;
        console.error('Error fetching catchment geometry:', error);
        displayErrorMessage(error);
    }
}

async function fetchFeatureGeometries(params) {
    hideMapOverlay();
    const generation = mapLoadGeneration;
    // Start with provided params, add featuresId if set
    const finalParams = params instanceof URLSearchParams ? params : new URLSearchParams(params || {});
    if (mapConfig.featuresId) {
        finalParams.set(mapConfig.featuresIdParam || 'id', mapConfig.featuresId);
    }
    const url = buildUrl(mapConfig.featuresLayerGeometriesUrl, finalParams);

    // Generate a normalized key to use for caching
    const cacheKey = normalizeUrl(url);

    console.log('Fetching features for URL:', url, 'with finalParams:', finalParams);
    console.log('Normalized cache key:', cacheKey);

    try {
        const { data, fromCache } = await fetchWithVersionValidation(url, cacheKey);
        if (generation !== mapLoadGeneration) return;
        console.log(`Features ${fromCache ? 'loaded from cache' : 'fetched from network'}:`, data);
        renderFeatures(data);
    } catch (error) {
        if (generation !== mapLoadGeneration) return;
        console.error('Error fetching feature geometries:', error);
        displayErrorMessage(error);
    }
}

/**
 * Asynchronously fetches feature summaries from a server.
 *
 * @async
 * @function fetchFeatureDetails
 * @param {(Object|string)} feature - The feature for which to fetch summaries.
 * If an object is provided, it should have an 'id' property or a 'properties.id' property.
 * If a string is provided, it should represent the feature id.
 * @returns {Promise<Object>} A promise that resolves to the JSON response from the server.
 * @throws Will log a warning if the provided feature id is not a valid integer number.
 */
async function fetchFeatureDetails(feature) {
    let featureId = typeof feature === 'object' ? feature.id || feature.properties.id : feature;
    featureId = featureId.toString();

    if (Number.isInteger(parseInt(featureId))) {
        const dataurl = `${mapConfig.featuresLayerDetailsUrlTemplate}${featureId}/`;
        const response = await fetch(dataurl);
        const json = await response.json();
        return json;
    } else {
        console.warn('The provided feature id is not a valid integer number:', featureId);
    }
}

async function fetchFeaturesLayerSummary(params, isCurrent = () => true) {
    const url = mapConfig.featuresLayerSummariesUrl + '?' + transformSearchParams(params).toString();
    try {
        const response = await fetch(url);
        if (!response.ok) {
            throw new Error(`HTTP error ${response.status}: ${response.statusText}`);
        }

        const summaries = await response.json();
        if (!isCurrent()) return;
        renderSummaries(summaries);

    } catch (error) {
        console.error('Error fetching layer summary:', error);
    }
}

function removeExistingLayer(layer) {
    if (layer) {
        map.removeLayer(layer);
    }
}

function initializeRenderers() {
    const paddedRenderer = L.canvas({ padding: 0.5 });

    // Only configured layers have a serialized style. Keep those objects live
    // so map-specific code can update them after initialization.
    regionLayerStyle = mapConfig.regionLayerStyle ?? {};
    regionLayerStyle.renderer = paddedRenderer;

    catchmentLayerStyle = mapConfig.catchmentLayerStyle ?? {};
    catchmentLayerStyle.renderer = paddedRenderer;

    featuresLayerStyle = mapConfig.featuresLayerStyle ?? {};
    featuresLayerStyle.renderer = paddedRenderer;
}


function renderRegion(geoJson) {

    removeExistingLayer(regionLayer);

    // Render geodata on map
    const coverage = pointCoverage && !mapConfig.loadFeatures;
    regionLayer = L.geoJson(geoJson, {
        style: coverage ? { ...regionLayerStyle, ...pointCoverage.regionStyle } : regionLayerStyle,
        interactive: !!coverage,
        pane: 'regionPane',
    });
    if (coverage) regionLayer.on('click', pointCoverage.showGap);

    regionLayer.addTo(map);
}


function renderCatchment(geoJson) {

    removeExistingLayer(catchmentLayer);


    // Render geodata on map
    catchmentLayer = L.geoJson(geoJson, {
        style: catchmentLayerStyle,
        interactive: false,
        pane: 'catchmentPane',
    });

    catchmentLayer.addTo(map);
}

const POLYGON_GEOMETRY_TYPES = new Set(["Polygon", "MultiPolygon"]);
const POINT_GEOMETRY_TYPES = new Set(["Point", "MultiPoint"]);

function createFeaturesLayer(geoJson, geometryType) {
    const options = { pane: 'featuresPane', onEachFeature: bindFeaturePopup };
    if (POLYGON_GEOMETRY_TYPES.has(geometryType)) {
        options.style = featuresLayerStyle;
    } else if (POINT_GEOMETRY_TYPES.has(geometryType)) {
        options.pointToLayer = (feature, latlng) => L.circleMarker(latlng, featuresLayerStyle);
    } else {
        return null;
    }
    return L.geoJson(geoJson, options);
}

function bindFeaturePopup(feature, layer) {
    const fields = mapConfig.featuresPopupFields;
    if (!Array.isArray(fields) || fields.length === 0) {
        return;
    }
    layer.bindPopup(() => buildFeaturePopupContent(feature, fields), { maxWidth: 360 });
}

function buildFeaturePopupContent(feature, fields) {
    const container = document.createElement('div');
    container.className = 'feature-popup';
    const table = document.createElement('table');
    table.className = 'table table-sm mb-2';
    const body = document.createElement('tbody');
    const properties = feature.properties || {};
    for (const { column, label, isFeatureId } of fields) {
        const row = document.createElement('tr');
        const header = document.createElement('th');
        header.setAttribute('scope', 'row');
        header.textContent = label;
        const cell = document.createElement('td');
        const value = isFeatureId ? feature.id : properties[column];
        cell.textContent = value === null || value === undefined || value === '' ? '—' : String(value);
        row.appendChild(header);
        row.appendChild(cell);
        body.appendChild(row);
    }
    table.appendChild(body);
    container.appendChild(table);
    if (mapConfig.featuresLayerDetailsUrlTemplate && feature.id !== null && feature.id !== undefined) {
        const link = document.createElement('a');
        link.href = `${mapConfig.featuresLayerDetailsUrlTemplate}${encodeURIComponent(feature.id)}/`;
        link.textContent = 'Feature details';
        container.appendChild(link);
    }
    return container;
}

function createFeatureLayerBindings(layer) {
    layer.on('click', async function (event) {
        await clickedFeature(event);
    });
}


function resetFeaturesLayer() {
    removeExistingLayer(featuresLayer);
    featuresLayer = null;
}

/**
 * Render a batch of features while the stream is still running.
 * Lazily creates the features layer using the same geometry-type dispatch
 * as renderFeatures, then appends each batch with addData.
 * @param {Array} features - Array of GeoJSON feature objects.
 * @returns {boolean} true when the batch was rendered incrementally,
 * false when the caller should fall back to renderFeatures.
 */
function addFeatureBatch(features) {
    const locatedFeatures = (features || []).filter(feature => feature.geometry != null);
    if (locatedFeatures.length === 0) {
        return false;
    }

    if (!featuresLayer) {
        featuresLayer = createFeaturesLayer(null, locatedFeatures[0].geometry.type);
        if (!featuresLayer) {
            return false;
        }
        createFeatureLayerBindings(featuresLayer);
        featuresLayer.addTo(map);
    }

    featuresLayer.addData(locatedFeatures);
    return true;
}

function renderFeatures(geoJson) {

    resetFeaturesLayer();

    const locatedFeatures = (geoJson?.features || []).filter(feature => feature.geometry != null);
    if (locatedFeatures.length === 0) {
        console.warn('The provided GeoJSON object is empty or does not contain any features.');
        return;
    }

    const geometryType = locatedFeatures[0].geometry.type;
    featuresLayer = createFeaturesLayer({ ...geoJson, features: locatedFeatures }, geometryType);
    if (!featuresLayer) {
        console.warn('Unsupported feature geometry type:', geometryType);
        return;
    }

    createFeatureLayerBindings(featuresLayer);
    featuresLayer.addTo(map);
}

// The map allows zoom 22, but the OpenStreetMap basemap has no tiles beyond 19.
const FIT_BOUNDS_MAX_ZOOM = 18;
// A single point has no extent, so a fit would zoom all the way in; keep
// enough of its surroundings in view to locate it.
const FIT_POINT_MAX_ZOOM = 16;

function fitBoundsOptions(bounds) {
    const isPoint = bounds.getSouthWest().equals(bounds.getNorthEast());
    return { maxZoom: isPoint ? FIT_POINT_MAX_ZOOM : FIT_BOUNDS_MAX_ZOOM };
}

function adjustMapBounds(filterParameters) {
    const layerPriorities = [
        { key: 'region', layer: regionLayer },
        { key: 'catchment', layer: catchmentLayer },
        { key: 'features', layer: featuresLayer }
    ];

    let preferredKey = mapConfig.adjustBoundsToLayer;
    if (featuresLayer && hasConstrainingFilterParameters(filterParameters)) {
        preferredKey = 'features';
    }

    const preferredIndex = layerPriorities.findIndex(item => item.key === preferredKey);
    if (preferredIndex === -1) {
        console.warn(`Invalid preferred layer: ${preferredKey}`);
        return false;
    }

    const orderedPriorities = [
        ...layerPriorities.slice(preferredIndex),
        ...layerPriorities.slice(0, preferredIndex)
    ];

    for (const { key, layer } of orderedPriorities) {
        if (layer && layer.getBounds) {
            try {
                const bounds = layer.getBounds();
                if (bounds.isValid()) {
                    map.fitBounds(bounds, fitBoundsOptions(bounds));
                    return true;
                }
            } catch (error) {
                console.warn(`Failed to adjust bounds to ${key} layer:`, error);
            }
        }
    }

    console.warn('No valid layers found for bounds adjustment');
    return false;
}


function isEmptyArray(el) {
    return Array.isArray(el) && el.length === 0;
}

function isValidHttpUrl(string) {
    let url;

    try {
        url = new URL(string);
    } catch (_) {
        return false;
    }

    return url.protocol === "http:" || url.protocol === "https:";
}

function capitalizeFirstLetter(string) {
    return string.charAt(0).toUpperCase() + string.slice(1);
}

function renderSummaryContainer(summary, summary_container) {

    Object.keys(summary).forEach(key => {

        if (!isEmptyArray(summary[key]) && summary[key] !== null) {
            const summaryElement = document.createElement('div');
            const labelElement = document.createElement('P');
            const boldLabelElement = document.createElement('B');
            boldLabelElement.innerText = key
                .replace(/_/g, ' ')
                .replace(/\b\w/g, c => c.toUpperCase());
            let value = summary[key];
            if (typeof summary[key] === 'object') {
                if ('label' in summary[key]) {
                    boldLabelElement.innerText = summary[key].label
                        .replace(/_/g, ' ')
                        .replace(/\b\w/g, c => c.toUpperCase());
                }
                if ('value' in summary[key]) {
                    value = summary[key].value;
                }
            }
            boldLabelElement.innerText += ':';
            labelElement.appendChild(boldLabelElement);
            summaryElement.appendChild(labelElement);

            const summaryValueElement = document.createElement('P');
            if (Array.isArray(value)) {
                const ul = document.createElement('ul');
                summaryValueElement.appendChild(ul);
                value.forEach(function (item) {
                    const li = document.createElement('li');
                    if (item && typeof item === 'object' && 'url' in item && 'name' in item) {
                        const a = document.createElement('a');
                        a.href = item.url;
                        a.innerText = item.name;
                        a.setAttribute('target', '_blank');
                        li.appendChild(a);
                    } else if (isValidHttpUrl(item.toString())) {
                        const a = document.createElement('a');
                        a.href = item.toString();
                        a.innerText = item.toString();
                        a.setAttribute('target', '_blank');
                        li.appendChild(a);
                    } else {
                        li.innerText = item.toString();
                    }
                    ul.appendChild(li);
                });
            } else {
                summaryValueElement.innerText = value.toString();
            }
            summaryElement.appendChild(summaryValueElement);
            if (key === 'id') {
                summaryElement.className = 'd-none';
                summary_container.className += ' pk-holder';
                summary_container.setAttribute('data-pk', summary.id);
            }

            summary_container.appendChild(summaryElement);
        }
    });
}

function renderSummaries(featureInfos) {
    // Empty summary container from previous content
    const outer_summary_container = document.getElementById('summary-container');
    if (!outer_summary_container) {
        // No summary container on this page (e.g. overview maps without a results panel)
        return;
    }
    outer_summary_container.textContent = '';

    if ('summaries' in featureInfos) {
        if (featureInfos.summaries.length > 1) {

            // render multiple summaries
            const message = document.createElement('P');
            message.innerText = 'Found ' + featureInfos.summaries.length + ' items:';
            outer_summary_container.appendChild(message);

            const accordion = document.createElement('div');
            accordion.id = 'summaries_accordion';
            accordion.className = 'accordion';
            outer_summary_container.appendChild(accordion);

            featureInfos.summaries.forEach((summary, i) => {

                const card = document.createElement('div');
                card.className = 'card';
                accordion.appendChild(card);

                const header = document.createElement('div');
                header.className = 'card-header collapse-selector';
                header.setAttribute('role', 'button');
                header.setAttribute('data-toggle', 'collapse');
                header.setAttribute('href', '#collapse' + i.toString());
                header.setAttribute('aria-expanded', 'true');
                header.setAttribute('aria-controls', 'collapse' + i.toString());
                if (summary.id) {
                    header.setAttribute('data-pk', summary.id);
                }
                const numbering = i + 1;
                header.innerHTML = '<b>#' + numbering.toString() + '</b>';
                card.appendChild(header);

                const collapse_container = document.createElement('div');
                collapse_container.id = 'collapse' + i.toString();
                collapse_container.className = 'summary collapse';
                collapse_container.setAttribute('aria-labelledby', 'collapse' + i.toString());
                collapse_container.setAttribute('data-parent', '#summaries_accordion');
                card.appendChild(collapse_container);

                const body = document.createElement('div');
                body.className = 'card-body';

                collapse_container.appendChild(body);
                renderSummaryContainer(summary, body);
            });


        } else if (featureInfos.summaries.length === 1) {
            // render one single summary
            const summary = featureInfos.summaries[0];
            renderSummaryContainer(summary, outer_summary_container);
        }

        document.querySelector('#info-card-body')?.classList.add('show');
    }
}

async function getFeatureDetails(fid) {
    try {
        const details = await fetchFeatureDetails(fid);
        renderFeatureDetails(details);
        scrollToSummaries();
        updateUrls(fid);
    } catch (error) {
        console.error(`Error fetching feature details for id ${fid}: ${error}`);
    }
}

function renderFeatureDetails(data) {
    const container = document.getElementById('summary-container');
    if (!container) {
        return;
    }

    container.innerHTML = '';

    const fragment = document.createDocumentFragment();

    Object.entries(data)
        .filter(([key]) => fieldConfig[key]?.include)
        .forEach(([key, value]) => {
            const formatted = fieldConfig[key].format(value);
            if (formatted) {
                const header = formatHeader(key);

                const p = document.createElement('p');

                const strong = document.createElement('strong');
                strong.textContent = `${header}:`;

                p.appendChild(strong);
                p.appendChild(document.createElement('br'));
                appendFormattedValue(p, formatted);

                fragment.appendChild(p);
            }
        });

    container.appendChild(fragment);
    document.querySelector('#info-card-body')?.classList.add('show');
}

// This function needs to be defined elsewhere in your code
// async function clickedFeature(event) { ... }

// This function needs to be defined elsewhere in your code
// function scrollToSummaries() { ... }

// This function needs to be defined elsewhere in your code
// function updateUrls(fid) { ... }

// This object needs to be defined elsewhere in your code
// const fieldConfig = { ... };

// This function needs to be defined elsewhere in your code
// function parseFilterParameters() { ... }

// This function needs to be defined elsewhere in your code
// function lockCustomElements() { ... }

// This function needs to be defined elsewhere in your code
// function unlockCustomElements() { ... }

function scrollToSummaries() {
    // This is a hook for implementing behaviour when a feature details are rendered.
}

function updateUrls(feature_id) {
    // This is a hook to overwrite if this file is run for any page not containing a standard filter form.
}

async function clickedFeature(event) {
    // This is a hook for implementing behaviour when a feature is clicked.
}

function layersLoaded() {
    // This is a hook for implementing behaviour once the map layers have loaded.
    // It is not empty, because minification removes calls to empty functions.
    return true;
}

// Query parameters that describe navigation or display state rather than a
// constraint on the dataset. They do not count as meaningful filters for the
// unfiltered-load guard on maps flagged as large.
const NON_CONSTRAINING_FILTER_PARAMETERS = new Set([
    'csrfmiddlewaretoken',
    'page',
    'scope',
    'mode',
    'tab',
    'ordering',
    'sort',
    'map_config_id',
    'load_region',
    'load_catchment',
    'load_features',
    'show_composed_of',
]);

function rangeSliderDefaultValues() {
    const defaults = new Map();
    if (typeof document === 'undefined' || !document.querySelectorAll) {
        return defaults;
    }
    document.querySelectorAll('.numeric-slider-range').forEach(slider => {
        const bounds = {
            min: slider.dataset.range_min,
            max: slider.dataset.range_max,
            is_null: 'true',
        };
        for (const [suffix, value] of Object.entries(bounds)) {
            const input = document.getElementById(`${slider.id}_${suffix}`);
            if (input && input.name) {
                defaults.set(input.name, value);
            }
        }
    });
    return defaults;
}

function isDefaultRangeSliderValue(value, defaultValue) {
    if (defaultValue === undefined) return false;
    if (defaultValue === 'true') return value === 'true';
    return Number(value) === Number(defaultValue);
}

function hasConstrainingFilterParameters(params) {
    if (!params) {
        return false;
    }
    const searchParams = params instanceof URLSearchParams
        ? params
        : new URLSearchParams(params);
    const sliderDefaults = rangeSliderDefaultValues();
    for (const [key, value] of searchParams.entries()) {
        if (
            !NON_CONSTRAINING_FILTER_PARAMETERS.has(key) &&
            value !== '' &&
            !isDefaultRangeSliderValue(value, sliderDefaults.get(key))
        ) {
            return true;
        }
    }
    return false;
}

function clickedFilterButton() {
    let params;
    let loadFeatures = true;
    try {
        params = parseFilterParameters();
    } catch (error) {
        console.warn('Filter parameters could not be parsed:', error);
    }
    if (mapConfig.requiredFeatureFilters) {
        const allowed = new Set(mapConfig.requiredFeatureFilters);
        const selected = Array.from(new URLSearchParams(params)).some(
            ([name, value]) => allowed.has(name) && value.trim() !== ''
        );
        if (!selected && !mapConfig.coverageUrl) {
            showMapOverlay();
            return;
        }
        loadFeatures = selected;
    } else if (mapConfig.guardUnfilteredLoad && !hasConstrainingFilterParameters(params)) {
        const proceed = window.confirm(
            'No filter parameters are selected. ' +
            'Loading the complete dataset can take a while. Load everything anyway?'
        );
        if (!proceed) {
            showMapOverlay();
            return;
        }
        mapConfig.guardUnfilteredLoad = false;
    }
    prepareMapRefresh();
    mapConfig.loadFeatures = loadFeatures;
    loadLayers(params);
}

function adaptMapConfig() {
    // This is a hook to adapt the mapConfig object before loading the map.
}

function loadMap(mapConfig) {
    if (!mapConfig) {
        console.error('mapConfig is not defined or invalid.');
        return;
    }

    adaptMapConfig();
    initializeRenderers();
    if (mapConfig.coverageUrl) {
        pointCoverage = createPointCoverage(map, mapConfig, featuresLayerStyle.renderer);
    }
    prepareMapRefresh();

    try {
        loadLayers();
    } catch (error) {
        console.error('Failed to load layers:', error);
    }
}

function getFeaturesLayerFilterParameters() {
    try {
        // Prioritize URL query params (initial load with filters in URL)
        const urlParams = getQueryParameters();
        if (urlParams && urlParams.toString()) {
            return urlParams;
        }
        // Fall back to form params if applyFilterToFeatures is set
        if (mapConfig.applyFilterToFeatures) {
            const formParams = parseFilterParameters();
            if (formParams) {
                return formParams;
            }
        }
        return new URLSearchParams();
    } catch (error) {
        console.warn('Filter parameters could not be parsed:', error);
        return new URLSearchParams();
    }
}

// Override filter utility hooks: disable/enable filter inputs during map loading
function lockCustomElements() {
    try {
        const form = document.querySelector('form');
        if (!form) return;
        const elements = form.querySelectorAll('input, select, textarea, button');
        elements.forEach(el => {
            // submit-filter buttons are handled by lockFilter()
            if (!el.classList.contains('submit-filter')) {
                el.dataset.prevDisabled = el.disabled ? '1' : '0';
                el.disabled = true;
                // Handle TomSelect instances
                if (el.tomselect) {
                    el.tomselect.disable();
                }
            }
        });
    } catch (e) {
        console.warn('Failed to lock custom elements:', e);
    }
}

function unlockCustomElements() {
    try {
        const form = document.querySelector('form');
        if (!form) return;
        const elements = form.querySelectorAll('input, select, textarea, button');
        elements.forEach(el => {
            if (!el.classList.contains('submit-filter')) {
                // Only re-enable if we disabled it
                if (el.dataset.prevDisabled === '0') {
                    el.disabled = false;
                    // Handle TomSelect instances
                    if (el.tomselect) {
                        el.tomselect.enable();
                    }
                }
                delete el.dataset.prevDisabled;
            }
        });
    } catch (e) {
        console.warn('Failed to unlock custom elements:', e);
    }
}

function loadLayers(params) {
    // Use passed params if provided, otherwise get from form/URL
    let filterParameters = params || getFeaturesLayerFilterParameters();
    const promises = [];
    const generation = ++mapLoadGeneration;
    const isCurrent = () => generation === mapLoadGeneration;
    pointCoverage?.hide();

    if (mapConfig.showComposedOf && mapConfig.composedOfRegionId) {
        mapConfig.loadFeatures = true;
        const composedParams = filterParameters instanceof URLSearchParams
            ? new URLSearchParams(filterParameters.toString())
            : new URLSearchParams(filterParameters);
        composedParams.set('composed_of', mapConfig.composedOfRegionId);
        filterParameters = composedParams;
    }

    const region_id = filterParameters.get('region') || (mapConfig.loadRegion ? mapConfig.regionId : null);
    if (region_id) {
        promises.push(fetchRegionGeometry({ id: region_id }, isCurrent));
    } else {
        // Remove region layer if filter was cleared
        removeExistingLayer(regionLayer);
        regionLayer = null;
    }

    const catchment_id = filterParameters.get('catchment') || (mapConfig.loadCatchment ? mapConfig.catchmentId : null);
    if (catchment_id) {
        promises.push(fetchCatchmentGeometry({ id: catchment_id }, isCurrent));
    } else {
        // Remove catchment layer if filter was cleared
        removeExistingLayer(catchmentLayer);
        catchmentLayer = null;
    }

    if (mapConfig.loadFeatures === true) {
        promises.push(fetchFeatureGeometries(filterParameters));
        if (mapConfig.loadFeaturesLayerSummary === true && mapConfig.featuresLayerSummariesUrl) {
            promises.push(fetchFeaturesLayerSummary(filterParameters, isCurrent));
        }
    } else if (mapConfig.coverageUrl) {
        if (typeof cancelFeatureLoad === 'function') cancelFeatureLoad();
        hideMapError();
        resetFeaturesLayer();
    } else {
        mapConfig.guardUnfilteredLoad = true;
        try {
            showMapOverlay();
        } catch (error) {
            console.warn('Map overlay could not be shown:', error);
        }
    }

    if (promises.length > 0 || mapConfig.coverageUrl) {
        Promise.all(promises)
            .then((results) => {
                // A newer load owns the filter lock and bounds now; only
                // release this load's spin() reference (Leaflet.Spin
                // refcounts) so the newer load's spinner stays balanced.
                if (!isCurrent() || results.some((result) => result && result.superseded)) {
                    hideLoadingIndicator();
                    return;
                }
                return refreshMap(promises, filterParameters);
            })
            .catch(error => {
                console.error('Error loading layers or refreshing map:', error);
                if (isCurrent()) {
                    cleanup();
                } else {
                    hideLoadingIndicator();
                }
            });
    } else {
        console.warn('No layers to load.');
        cleanup();
    }
}

// selectFeature and resetFeatureStyles delegate to the shared helpers in
// map_feature_utils.js. Pages override these hooks to change the style or the
// promote/demote behaviour.
function selectFeature(feature) {
    selectMapFeature(feature);
}

function resetFeatureStyles(featureGroup) {
    resetMapFeatureStyles(featureGroup);
}

// Leaflet guesses its default marker icon path from leaflet.css, which fails
// for hashed static file names and yields page-relative marker-icon.png 404s.
function configureDefaultIconPath() {
    if (typeof L === 'undefined' || !L.Icon || !L.Icon.Default) return;
    if (typeof L.Icon.Default.imagePath === 'string') return;
    const script = document.querySelector('script[src*="/leaflet/leaflet."]');
    if (!script || !script.src) return;
    L.Icon.Default.imagePath = new URL('images/', script.src).href;
}

window.addEventListener("map:init", function (event) {
    map = event.detail.map;
    configureDefaultIconPath();
});