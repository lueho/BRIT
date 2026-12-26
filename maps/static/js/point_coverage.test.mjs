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
