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
