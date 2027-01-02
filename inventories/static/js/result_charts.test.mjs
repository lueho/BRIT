import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(
    new URL("../../../distributions/static/js/feedstock_summary_bar_chart.js", import.meta.url),
    "utf8",
);
const context = vm.createContext({ Chart: { defaults: { global: {} } } });
vm.runInContext(source, context);

test("chart tooltips keep small annual amounts distinct from zero", () => {
    const values = [{ label: "Wood", data: [0, 0.0025] }];
    const chart = context.chartDefinition("barchart", ["Jan", "Feb"], values, "Mg/a");
    const label = chart.options.tooltips.callbacks.label;
    assert.equal(label({ yLabel: 0, datasetIndex: 0 }, chart.data), "Wood: 0 Mg/a");
    assert.equal(label({ yLabel: 0.0025, datasetIndex: 0 }, chart.data), "Wood: 0.0025 Mg/a");
});

test("seasonal bars repeat the legend palette for extra components", () => {
    const values = Array.from({ length: 7 }, (_, i) => ({ label: `Component ${i}`, data: [i] }));
    const chart = context.chartDefinition("barchart", ["Jan"], values, "Mg/a");
    const colors = chart.data.datasets.map(dataset => dataset.backgroundColor);
    assert.ok(colors[0]);
    assert.equal(colors[6], colors[0]);
});
