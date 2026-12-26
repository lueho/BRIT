"use strict";

/**
 * Streaming GeoJSON Loader with Progress Feedback
 *
 * MINIFICATION:
 * After editing this file, regenerate the minified version:
 *   npx terser streaming-geojson.js -o streaming-geojson.min.js -c -m
 *
 * Or using online tools like https://javascript-minifier.com/
 * 
 * Fetches GeoJSON data from a streaming endpoint and provides progress updates.
 * Works with the CachedGeoJSONMixin streaming response.
 * 
 * Usage:
 *   const loader = new StreamingGeoJSONLoader({
 *     onProgress: (loaded, total) => updateProgressBar(loaded, total),
 *     onComplete: (geojson) => renderFeatures(geojson),
 *     onError: (error) => displayErrorMessage(error)
 *   });
 *   loader.fetch(url);
 */

class StreamingGeoJSONLoader {
    constructor(options = {}) {
        this.onProgress = options.onProgress || (() => { });
        // Called with arrays of parsed features while a STREAM response is
        // still being parsed, so consumers can render incrementally; awaited
        // if it returns a promise. Non-streaming responses (and streams of
        // at most 100 features) arrive as one JSON body and go straight to
        // onComplete, which always receives the full collection.
        this.onFeatureBatch = options.onFeatureBatch || (() => { });
        this.onComplete = options.onComplete || (() => { });
        this.onError = options.onError || console.error;
        this.abortController = null;
    }

    abort() {
        if (this.abortController) {
            this.abortController.abort();
            this.abortController = null;
        }
    }

    async fetch(url) {
        this.abort();
        this.abortController = new AbortController();

        try {
            const response = await fetch(url, {
                signal: this.abortController.signal,
                headers: { 'Accept': 'application/geo+json, application/json' }
            });

            if (!response.ok) {
                // Handle rate limiting (429) with specific error message
                if (response.status === 429) {
                    const retryAfter = response.headers.get('Retry-After');
                    const waitTime = retryAfter ? parseInt(retryAfter, 10) : 60;
                    const error = new Error(
                        `Rate limit exceeded. Please wait ${waitTime} seconds before trying again.`
                    );
                    error.isRateLimited = true;
                    error.retryAfter = waitTime;
                    throw error;
                }
                if (response.headers.get('X-Cache-Status') === 'REJECT') {
                    const total = parseInt(response.headers.get('X-Total-Count') || '0', 10);
                    const error = new Error(
                        `This selection contains ${total.toLocaleString('en-US')} features, ` +
                        'which is too many to show on the map at once. ' +
                        'Please apply a filter to narrow it down.'
                    );
                    error.isRejected = true;
                    throw error;
                }
                throw new Error(`HTTP ${response.status}: ${response.statusText}`);
            }

            const totalCount = parseInt(response.headers.get('X-Total-Count') || '0', 10);
            const cacheStatus = response.headers.get('X-Cache-Status') || 'UNKNOWN';
            const contentLength = parseInt(response.headers.get('Content-Length') || '0', 10);
            const dataVersion = response.headers.get('X-Data-Version') || null;
            const cacheable = !/no-store/i.test(response.headers.get('Cache-Control') || '');

            console.log(`GeoJSON response: cache=${cacheStatus}, total=${totalCount}, contentLength=${contentLength}, version=${dataVersion}`);

            // If not streaming or small dataset, use regular JSON parsing
            if (cacheStatus !== 'STREAM' || totalCount <= 100) {
                const data = await response.json();
                this.onProgress(totalCount, totalCount);
                await this.onComplete(data, dataVersion, cacheable);
                return data;
            }

            // Streaming response - parse incrementally
            return await this._parseStreamingResponse(response, totalCount, contentLength, dataVersion, cacheable);

        } catch (error) {
            if (error.name === 'AbortError') {
                console.log('GeoJSON fetch aborted');
                return null;
            }
            this.onError(error);
            throw error;
        }
    }

    async _parseStreamingResponse(response, totalCount, contentLength = 0, dataVersion = null, cacheable = true) {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        const features = [];
        let bytesReceived = 0;

        // Byte-based estimates and exact feature counts interleave; never let
        // a lower estimate overwrite a higher value already shown; the exact
        // parsed count is carried by onComplete(geojson).
        let reportedProgress = 0;
        const reportProgress = (loaded) => {
            reportedProgress = Math.max(reportedProgress, loaded);
            this.onProgress(reportedProgress, totalCount);
        };

        reportProgress(0);

        // Parser state - GeoJSON structure is: {"type":"FeatureCollection","features":[{...},{...}]}
        // braceDepth 0 = outside, 1 = inside FeatureCollection, 2 = inside a Feature
        let braceDepth = 0;
        let bracketDepth = 0;
        let inString = false;
        let escapeNext = false;
        let featureStart = -1;
        let lastFeatureProgress = 0;
        let pendingBatch = [];
        const FEATURE_BATCH_SIZE = 1000;

        let chunkCount = 0;
        while (true) {
            const { done, value } = await reader.read();

            if (done) break;

            chunkCount++;
            bytesReceived += value.length;
            const chunk = decoder.decode(value, { stream: true });

            // Estimate average bytes per feature for progress calculation
            // Typical GeoJSON feature is ~2-5KB, use 3KB as estimate
            const estimatedBytesPerFeature = contentLength > 0 ? contentLength / totalCount : 3000;
            const estimatedProgress = Math.min(
                Math.round(bytesReceived / estimatedBytesPerFeature),
                totalCount
            );

            // Update progress on every chunk based on bytes received
            reportProgress(estimatedProgress);

            // Process each character in the chunk
            for (let i = 0; i < chunk.length; i++) {
                const char = chunk[i];
                buffer += char;

                // Handle escape sequences in strings
                if (escapeNext) {
                    escapeNext = false;
                    continue;
                }

                if (char === '\\' && inString) {
                    escapeNext = true;
                    continue;
                }

                // Toggle string state
                if (char === '"') {
                    inString = !inString;
                    continue;
                }

                // Skip if inside a string
                if (inString) continue;

                // Track bracket depth for features array
                if (char === '[') {
                    bracketDepth++;
                } else if (char === ']') {
                    bracketDepth--;
                }

                // Track brace depth for feature extraction
                // Features are objects inside the features array (bracketDepth >= 1)
                if (char === '{') {
                    braceDepth++;
                    // Start of a feature: we're at depth 2 (inside FeatureCollection, inside features array)
                    if (braceDepth === 2 && bracketDepth >= 1) {
                        featureStart = buffer.length - 1;
                    }
                } else if (char === '}') {
                    // End of a feature
                    if (braceDepth === 2 && bracketDepth >= 1 && featureStart >= 0) {
                        const featureStr = buffer.substring(featureStart);
                        let feature = null;
                        try {
                            feature = JSON.parse(featureStr);
                        } catch (e) {
                            console.warn('Failed to parse feature:', e);
                        }
                        // Consumer errors must propagate to onError rather
                        // than be mistaken for a malformed feature.
                        if (feature && feature.type === 'Feature') {
                            features.push(feature);
                            pendingBatch.push(feature);
                            if (pendingBatch.length >= FEATURE_BATCH_SIZE) {
                                const batch = pendingBatch;
                                pendingBatch = [];
                                await this.onFeatureBatch(batch);
                            }
                            // Progress updates hit the DOM; per-feature
                            // updates are wasteful on large datasets.
                            if (features.length - lastFeatureProgress >= 250) {
                                lastFeatureProgress = features.length;
                                reportProgress(features.length);
                            }
                        }
                        // Clear processed data from buffer to save memory
                        buffer = '';
                        featureStart = -1;
                    }
                    braceDepth--;
                }
            }
        }

        // Handle any remaining data
        decoder.decode(); // Flush

        // Flush any features not yet handed to the incremental renderer.
        if (pendingBatch.length) {
            await this.onFeatureBatch(pendingBatch);
        }

        const geojson = {
            type: 'FeatureCollection',
            features: features
        };

        reportProgress(features.length);
        await this.onComplete(geojson, dataVersion, cacheable);
        return geojson;
    }
}

/**
 * Progress bar helper for map loading
 */
function createMapProgressBar(containerId = 'map-progress-container') {
    let container = document.getElementById(containerId);

    if (!container) {
        // Create progress container if it doesn't exist
        container = document.createElement('div');
        container.id = containerId;
        container.className = 'map-progress-container position-absolute top-50 start-50 translate-middle';
        container.innerHTML = `
            <div class="card shadow">
                <div class="card-body p-3">
                    <div class="d-flex justify-content-between mb-1">
                        <small class="text-muted" id="map-progress-label">Loading map data...</small>
                        <small class="text-muted" id="map-progress-text"></small>
                    </div>
                    <div class="progress map-progress-bar-container">
                        <div class="progress-bar progress-bar-striped progress-bar-animated" 
                             role="progressbar" 
                             id="map-progress-bar"
                             data-progress="0%"
                             aria-valuenow="0" 
                             aria-valuemin="0" 
                             aria-valuemax="100">
                        </div>
                    </div>
                    <small class="text-muted" id="map-progress-count"></small>
                </div>
            </div>
        `;

        // Append to map container if available
        const mapContainer = document.getElementById('map') || document.body;
        mapContainer.classList.add('map-container-positioned');
        mapContainer.appendChild(container);
    }

    return {
        show() {
            container.classList.add('map-progress-visible');
        },
        hide() {
            container.classList.remove('map-progress-visible');
        },
        /**
         * Show indeterminate "connecting" state before we know the total.
         */
        showConnecting() {
            const bar = document.getElementById('map-progress-bar');
            const text = document.getElementById('map-progress-text');
            const count = document.getElementById('map-progress-count');
            const label = document.getElementById('map-progress-label');

            if (label) label.textContent = 'Preparing data...';
            if (bar) {
                // Indeterminate: full width, animated stripes convey activity
                bar.dataset.progress = '100%';
                bar.setAttribute('aria-valuenow', '0');
            }
            if (text) text.textContent = '';
            if (count) count.textContent = '';
        },
        /**
         * Update with real progress once we know the total.
         */
        update(loaded, total) {
            const bar = document.getElementById('map-progress-bar');
            const text = document.getElementById('map-progress-text');
            const count = document.getElementById('map-progress-count');
            const label = document.getElementById('map-progress-label');

            if (label) label.textContent = 'Loading map data...';

            const percent = total > 0 ? Math.round((loaded / total) * 100) : 0;
            if (bar) {
                bar.dataset.progress = `${percent}%`;
                bar.setAttribute('aria-valuenow', percent);
            }
            if (text) {
                text.textContent = `${percent}%`;
            }
            if (count) {
                count.textContent = `${loaded.toLocaleString()} / ${total.toLocaleString()} features`;
            }
        }
    };
}

// Only the most recent feature load may touch the shared features layer,
// progress bar and cache. Starting a new load aborts the previous loader and
// bumps the generation so any callbacks it still emits are ignored.
let activeFeatureLoader = null;
let featureLoadGeneration = 0;

// The coverage layer replaces a filtered stream without starting a new one.
function cancelFeatureLoad() {
    featureLoadGeneration++;
    if (activeFeatureLoader) {
        activeFeatureLoader.abort();
        activeFeatureLoader = null;
        // Aborts bypass onError, so the superseded load's bar must go here.
        createMapProgressBar().hide();
    }
}

/**
 * Enhanced fetchFeatureGeometries with streaming support and progress
 * 
 * Drop-in replacement for the standard fetchFeatureGeometries function.
 * Falls back to regular fetch for cached responses.
 *
 * Resolves with SUPERSEDED_FEATURE_LOAD when a newer load replaced this one,
 * so the caller's load lifecycle can skip its shared-UI refresh.
 */
const SUPERSEDED_FEATURE_LOAD = Object.freeze({ superseded: true });

async function fetchFeatureGeometriesWithProgress(params) {
    hideMapOverlay();
    if (typeof hideMapError === 'function') hideMapError();

    cancelFeatureLoad();
    const generation = featureLoadGeneration;
    const isCurrent = () => generation === featureLoadGeneration;

    // Start with provided params, add featuresId if set
    const finalParams = params instanceof URLSearchParams ? params : new URLSearchParams(params || {});
    if (mapConfig.featuresId) {
        finalParams.set(mapConfig.featuresIdParam || 'id', mapConfig.featuresId);
    }
    const url = buildUrl(mapConfig.featuresLayerGeometriesUrl, finalParams);
    const cacheKey = normalizeUrl(url);

    // Check local cache first (getFromIndexedDB returns full entry object with .data property)
    try {
        const cached = await getFromIndexedDB(cacheKey);
        if (cached && cached.data) {
            if (cached.version) {
                const response = await fetch(url, {
                    method: 'HEAD',
                    headers: { 'Accept': 'application/geo+json, application/json' }
                });
                const currentVersion = response.headers.get('X-Data-Version');
                if (!isCurrent()) return SUPERSEDED_FEATURE_LOAD;
                if (response.ok && currentVersion && currentVersion === cached.version && cached.data.features && cached.data.features.length) {
                    console.log('Cache hit for feature data');
                    renderFeatures(cached.data);
                    if (typeof orderLayers === 'function') orderLayers();
                    return;
                }
                console.log(`Feature cache miss after version check (cached: ${cached.version}, current: ${currentVersion})`);
            } else {
                console.log('Ignoring legacy feature cache without version');
            }
        }
    } catch (e) {
        console.warn('IndexedDB cache check failed:', e);
    }
    if (!isCurrent()) return SUPERSEDED_FEATURE_LOAD;

    // Fresh network load: clear the previous layer up front so stale or
    // partially rendered features are never mixed into the new result.
    if (typeof resetFeaturesLayer === 'function') resetFeaturesLayer();

    // Create progress bar and show indeterminate state while connecting
    const progressBar = createMapProgressBar();
    progressBar.show();
    progressBar.showConnecting();

    // Tracks whether the incremental renderer handled every batch; when it
    // did, the final renderFeatures pass is redundant. A rejected batch
    // (unsupported geometry) leaves gaps, so it forces the full render.
    let incrementalRendered = false;
    let incrementalFailed = false;

    const loader = new StreamingGeoJSONLoader({
        onProgress: (loaded, total) => {
            if (!isCurrent()) return;
            progressBar.update(loaded, total);
        },
        onFeatureBatch: (batch) => {
            if (!isCurrent()) return;
            if (typeof addFeatureBatch === 'function' && addFeatureBatch(batch)) {
                incrementalRendered = true;
            } else {
                incrementalFailed = true;
            }
        },
        onComplete: async (geojson, version, cacheable = true) => {
            if (!isCurrent()) return;
            progressBar.hide();

            // Cache the result with version for future validation, unless the
            // server marked it no-store (e.g. private data).
            if (cacheable) {
                try {
                    await storeInIndexedDB(cacheKey, geojson, version);
                    await cleanupCache();
                } catch (e) {
                    console.warn('Failed to cache GeoJSON:', e);
                }
            }
            if (!isCurrent()) return;

            if (!incrementalRendered || incrementalFailed) {
                renderFeatures(geojson);
            }
            if (typeof orderLayers === 'function') orderLayers();
        },
        onError: (error) => {
            if (!isCurrent()) return;
            progressBar.hide();
            console.error('Error fetching feature geometries:', error);
            // The layer was cleared before this load, so anything on it now
            // belongs to the failed response (including a batch that threw
            // after Leaflet had already added part of it).
            if (typeof resetFeaturesLayer === 'function') resetFeaturesLayer();

            // Display user-friendly message for rate limiting
            if (error.isRateLimited) {
                const message = `Too many requests. Please wait ${error.retryAfter} seconds and try again.`;
                if (typeof displayErrorMessage === 'function') {
                    displayErrorMessage({ message });
                } else if (typeof showInlineAlert === 'function') {
                    showInlineAlert(document.getElementById('map') || document.body, message);
                } else {
                    console.error(message);
                }
            } else if (typeof displayErrorMessage === 'function') {
                displayErrorMessage(error);
            }
        }
    });

    activeFeatureLoader = loader;
    try {
        await loader.fetch(url);
        if (!isCurrent()) return SUPERSEDED_FEATURE_LOAD;
    } catch (error) {
        if (isCurrent()) progressBar.hide();
        throw error;
    } finally {
        if (activeFeatureLoader === loader) activeFeatureLoader = null;
    }
}

// Export for use in other modules
if (typeof window !== 'undefined') {
    window.StreamingGeoJSONLoader = StreamingGeoJSONLoader;
    window.createMapProgressBar = createMapProgressBar;
    window.fetchFeatureGeometriesWithProgress = fetchFeatureGeometriesWithProgress;
}
