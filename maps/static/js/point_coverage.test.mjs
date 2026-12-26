import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./point_coverage.js", import.meta.url), "utf8");

test("coarse grids add whole cells and preserve the record total", () => {
    const context = vm.createContext({});
    vm.runInContext(source, context);
    const data = {scale: 100, cells: [[1010, 5320, 19], [1011, 5324, 3], [1015, 5327, 6]]};
    const atZoom = zoom => JSON.parse(JSON.stringify(context.coverageGrid(data, zoom)));
    assert.deepEqual(atZoom(6), {scale: 10, cells: [[101, 532, 28]]});
    assert.deepEqual(atZoom(8), {scale: 20, cells: [[202, 1064, 22], [203, 1065, 6]]});
    assert.deepEqual(atZoom(11), data);
});

test("a late viewport response cannot replace coverage after filtering", async () => {
    const elements = { "coverage-status": {}, "coverage-legend": {} };
    let resolveDetail;
    const context = vm.createContext({
        AbortController, URL,
        window: { location: { origin: "https://example.com" } },
        document: { getElementById: id => elements[id] },
        getComputedStyle: () => ({getPropertyValue: () => "#123456"}),
        L: { layerGroup: () => ({addTo() { return this; }, clearLayers() {}}) },
        fetch: async url => ({
            ok: true,
            json: () => url.searchParams.has("bbox")
                ? new Promise(resolve => { resolveDetail = resolve; })
                : {scale: 100, cells: []},
        }),
    });
    vm.runInContext(source, context);
    const map = {
        options: {}, on() {}, off() {}, closePopup() {},
        getZoom: () => 15,
        getBounds: () => ({
            getWest: () => 9, getEast: () => 9.1,
            getSouth: () => 53, getNorth: () => 53.1,
            toBBoxString: () => "9,53,9.1,53.1",
        }),
    };
    const config = {coverageUrl: "/coverage/"};
    const view = context.createPointCoverage(map, config);
    const pending = view.show(true);
    await new Promise(resolve => setImmediate(resolve));
    config.loadFeatures = true;
    view.hide();
    resolveDetail({points: []});
    await pending;
    assert.equal(elements["coverage-legend"].hidden, true);
    assert.equal(elements["coverage-status"].textContent, "Filtered records");
});

test("shared locations offer each record once and ignore stale record responses", async () => {
    const elements = {"coverage-status": {}, "coverage-legend": {}};
    const document = {getElementById: id => elements[id], createElement: element};
    const markers = [];
    const popup = {
        setLatLng() { return this; },
        setContent(content) { this.content = content; return this; },
        openOn() { return this; },
        update() {
            // Leaflet removes and reinserts popup content to measure it.
            if (this.content.children.includes(document.activeElement)) document.activeElement = null;
        },
    };
    function element(tagName) {
        return {
            tagName, children: [],
            append(...items) { this.children.push(...items); },
            replaceChildren(...items) { this.children = items; },
            addEventListener(type, handler) { this[type] = handler; },
            setAttribute(name, value) { this[name] = value; },
            focus(options) { document.activeElement = this; this.focusOptions = options; },
        };
    }
    const requests = new Map();
    const context = vm.createContext({
        AbortController, URL,
        window: {location: {origin: "https://example.com"}},
        document,
        getComputedStyle: () => ({getPropertyValue: () => "#123456"}),
        L: {
            layerGroup: () => ({addTo() { return this; }, clearLayers() {}}),
            circleMarker: () => ({
                bindTooltip() { return this; },
                on(type, handler) { this[type] = handler; return this; },
                addTo() { markers.push(this); return this; },
            }),
            popup(options) { popup.options = options; return popup; },
        },
        fetch: async url => ({
            ok: true,
            json: async () => url.searchParams.has("bbox")
                ? {points: [[9, 53, 2], [9.01, 53, 3], [9, 53, 1]]}
                : {scale: 100, cells: []},
        }),
        buildUrl: (url, params) => String(params["feature-id"]),
        fetchData: id => new Promise(resolve => requests.set(id, resolve)),
        buildFeaturePopupContent: feature => feature.id,
    });
    vm.runInContext(source, context);
    const map = {
        options: {}, on() {}, getZoom: () => 16,
        getSize: () => ({x: 270, y: 390}),
        getBounds: () => ({
            getWest: () => 9, getEast: () => 9.1,
            getSouth: () => 53, getNorth: () => 53.1,
            toBBoxString: () => "9,53,9.1,53.1",
        }),
    };
    const config = {coverageUrl: "/coverage/", featuresIdParam: "feature-id"};
    await context.createPointCoverage(map, config).show(true);
    assert.equal(markers.length, 2);
    assert.equal(elements["coverage-status"].textContent, "3 records in this view");

    markers[0].click({latlng: [53, 9]});
    // On a 320px phone the map is only 270px wide. Include Leaflet's
    // popup wrapper, margins, and tip in the space reserved for controls.
    const {maxWidth, maxHeight, autoPanPaddingTopLeft, autoPanPaddingBottomRight} = popup.options;
    const [left, top] = autoPanPaddingTopLeft;
    const [right, bottom] = autoPanPaddingBottomRight;
    assert.ok(popup.options.minWidth >= 140 && popup.options.minWidth <= maxWidth);
    assert.ok(left >= 44 && bottom >= 48);
    assert.ok(maxWidth + 47 + left + right <= map.getSize().x);
    assert.ok(maxHeight + 48 + top + bottom <= map.getSize().y);
    const [picker, details] = popup.content.children;
    assert.equal(picker.tagName, "select");
    assert.deepEqual(picker.children.map(item => item.value), ["1", "2"]);
    assert.ok(requests.has("1"));
    details.scrollTop = 125;
    picker.focus();
    picker.value = "2";
    picker.change();
    requests.get("2")({features: [{id: 2}]});
    await new Promise(resolve => setImmediate(resolve));
    requests.get("1")({features: [{id: 1}]});
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(details.children, [2]);
    assert.equal(details.scrollTop, 0);
    assert.equal(document.activeElement, picker);
    assert.equal(picker.focusOptions.preventScroll, true);

    picker.value = "1";
    picker.change();
    const otherControl = element("button");
    otherControl.focus();
    requests.get("1")({features: [{id: 1}]});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(document.activeElement, otherControl);

    markers[1].click({latlng: [53, 9.01]});
    requests.get("3")({features: [{id: 3}]});
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(popup.content.children.length, 1);
    assert.deepEqual(popup.content.children[0].children, [3]);
});

test("records with the same local ID in different datasets stay distinct and a publication change clears the map", async () => {
    const locations = {
        options: [],
        replaceChildren(...options) { this.options = options; this.value = options[0]?.value; },
    };
    const open = {addEventListener(type, fn) { this[type] = fn; }};
    const browse = {
        hidden: true,
        querySelector: selector => selector === "select" ? locations : open,
        addEventListener(type, fn) { this[type] = fn; },
    };
    const elements = {
        "coverage-status": {}, "coverage-legend": {}, "coverage-total": {},
        "coverage-browse": browse,
        "coverage-reset": {textContent: "Full extent"},
        "datasets": {remove() { delete elements.datasets; }},
        "coverage-notices": {remove() { delete elements["coverage-notices"]; }},
    };
    const requests = [];
    const markers = [];
    const popup = {
        setLatLng() { return this; },
        setContent(content) { this.content = content; return this; },
        openOn() {}, update() {},
    };
    const map = {
        options: {}, on(type, fn) { this[type] = fn; }, off(type) { delete this[type]; },
        closePopup() { popup.content = null; },
        getZoom: () => 12, getSize: () => ({x: 270, y: 300}),
        getContainer() { return this; },
        classList: new Set(),
        focus(options) { this.focusOptions = options; },
        scrollIntoView(options) { this.scrollOptions = options; },
        setView() { assert.fail("A fixed zoom crops the selected cell on a short map"); },
        fitBounds(bounds, options) { this.fitted = bounds; this.fitOptions = options; },
        getMaxZoom: () => 19,
        getBounds: () => ({
            intersects: () => true,
            getWest: () => 9, getEast: () => 9.1, getSouth: () => 53, getNorth: () => 53.1,
            toBBoxString: () => "9,53,9.1,53.1",
        }),
    };
    const context = vm.createContext({
        AbortController, URL, window: {location: {origin: "https://example.com"}},
        Option: class { constructor(text, value) { this.text = text; this.value = String(value); } },
        document: {
            getElementById: id => elements[id],
            addEventListener(type, fn) { this[type] = fn; },
            removeEventListener(type) { delete this[type]; },
            createElement: tagName => ({
                tagName, children: [], setAttribute() {},
                focus() { context.document.activeElement = this; },
                addEventListener(type, fn) { this[type] = fn; },
                append(...items) { this.children.push(...items); },
                replaceChildren(...items) { this.children = items; },
            }),
        },
        getComputedStyle: () => ({getPropertyValue: () => "#123456"}),
        L: {
            layerGroup: () => ({
                addTo() { return this; }, clearLayers() { markers.length = 0; },
                getLayers: () => markers, getLayerId: item => markers.indexOf(item),
                getLayer: id => markers[id],
            }),
            latLngBounds: (sw, ne) => ({sw, ne, getCenter: () => ({lat: 53.005, lng: 9.005})}),
            rectangle: (bounds, options) => ({...shape(), options, getBounds: () => bounds}),
            circleMarker: ([lat, lng], options) => ({...shape(), options, getLatLng: () => ({lat, lng})}),
            popup: () => popup,
        },
        fetch: async (url, options) => {
            const params = url.searchParams;
            requests.push([params.get("revision"), params.get("record"), options.cache]);
            const id = params.get("record");
            const data = id ? {dataset: "Survey " + id, detailsUrl: "/trees/" + id}
                : params.has("bbox") ? {points: [[9, 53, 1, 3], [9, 53, 1, 7]]}
                    : {scale: 100, cells: [[900, 5300, 2]]};
            return {ok: true, json: async () => data};
        },
        buildFeaturePopupContent: record => record.dataset,
    });
    function shape() {
        return {
            bindTooltip() { return this; },
            on(type, fn) { this[type] = fn; return this; },
            fire(type, event) { this[type](event); },
            addTo() { markers.push(this); },
        };
    }
    vm.runInContext(source, context);
    const config = {coverageUrl: "/coverage/?revision=abc", multiDataset: true};
    await context.createPointCoverage(map, config).show(true);
    assert.equal(browse.hidden, false);
    assert.equal(locations.options.length, 0);
    browse.open = true;
    browse.toggle();
    assert.equal(locations.options[0].text, "53.0050, 9.0050 · 2");
    open.click();
    assert.equal(map.focusOptions.preventScroll, true);
    assert.ok(map.classList.has("brit-scroll-target"));
    assert.equal(map.scrollOptions.block, "start");
    // At zoom 15 this cell is taller than the map. Both trees are at its southwest corner.
    assert.deepEqual([...map.fitted.sw], [53, 9]);
    assert.deepEqual([...map.fitted.ne], [53.01, 9.01]);
    assert.equal(map.fitOptions.maxZoom, 15);
    assert.ok(map.fitOptions.paddingBottomRight[1] >= 48);
    const keyboardFit = [map.fitted, map.fitOptions];
    map.fitted = null;
    map.fitOptions = null;
    markers[0].fire("click", {latlng: [53.009, 9.009]});
    assert.deepEqual([map.fitted, map.fitOptions], keyboardFit);
    map.getZoom = () => 14;
    await map.moveend();
    assert.equal(markers.length, 1);
    assert.equal(locations.options.length, 0);
    browse.open = true;
    browse.toggle();
    assert.equal(locations.options.length, 1);
    assert.equal(locations.options[0].text, "53.000000, 9.000000 · 2");
    open.click();
    const [picker, details] = popup.content.children;
    assert.equal(context.document.activeElement, picker);
    assert.deepEqual(picker.children.map(item => item.value), ["3:1", "7:1"]);
    picker.value = "7:1";
    picker.change();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(requests.slice(-2), [["abc", "3:1", "no-store"], ["abc", "7:1", "no-store"]]);
    assert.equal(details.children[0].textContent, "Survey 7:1");
    assert.equal(details.children.at(-1).href, "/trees/7:1");
    assert.match(elements["coverage-total"].textContent, /2 records/);
    map.getZoom = () => 10;
    context.fetch = async (url, options) => {
        requests.push([options.method, options.cache, url.searchParams.get("revision")]);
        return {ok: false, status: 409};
    };
    await map.moveend();
    assert.deepEqual(requests.at(-1), ["HEAD", "no-store", "abc"]);
    assert.equal(markers.length, 0);
    assert.equal(browse.hidden, true);
    assert.equal(locations.options.length, 0);
    assert.equal(popup.content, null);
    assert.equal(map.moveend, undefined);
    assert.equal(context.document.visibilitychange, undefined);
    assert.equal(elements["coverage-status"].textContent, "Published datasets changed.");
    assert.equal(elements.datasets, undefined);
    assert.equal(elements["coverage-notices"], undefined);
    assert.equal(elements["coverage-reset"].textContent, "Reload map");
    assert.equal(elements["coverage-total"].textContent, "");
});

test("an empty filtered overview stays empty at point zoom and allows clearing filters", async () => {
    const elements = {"coverage-status": {}, "coverage-legend": {}, "coverage-total": {}};
    const requests = [];
    const context = vm.createContext({
        AbortController, URL, window: {location: {origin: "https://example.com"}},
        document: {getElementById: id => elements[id], addEventListener() {}, removeEventListener() {}},
        getComputedStyle: () => ({getPropertyValue: () => "#123456"}),
        L: {layerGroup: () => ({addTo() { return this; }, clearLayers() {}})},
        fetch: async (url, options) => {
            requests.push([options.method, url.search]);
            return {ok: true, json: async () => ({scale: 100, cells: []})};
        },
    });
    vm.runInContext(source, context);
    const map = {
        options: {}, on(name, fn) { this[name] = fn; }, off() {}, closePopup() {},
        getZoom: () => 15, getBounds: () => ({}),
    };
    const config = {coverageUrl: "/coverage/?tree=missing", multiDataset: true, filtered: true};
    const view = context.createPointCoverage(map, config);
    await view.show(false);
    await map.moveend();
    assert.deepEqual(requests, [["GET", "?tree=missing"], ["HEAD", "?tree=missing"]]);
    assert.match(elements["coverage-status"].textContent, /clear/i);
    assert.match(elements["coverage-total"].textContent, /0 matching records/);
    assert.equal(elements["coverage-legend"].hidden, true);
});
