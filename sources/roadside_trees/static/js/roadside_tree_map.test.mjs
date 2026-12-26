import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("./roadside_tree_map.js", import.meta.url), "utf8");

test("old credits links open the published datasets section", () => {
    const location = {hash: "#inventories", replace(hash) { this.hash = hash; }};
    vm.runInNewContext(source, {window: {location}});
    assert.equal(location.hash, "#datasets");
});

test("apply, remove, back and clear keep the coverage revision and the shareable filters in sync", () => {
    const field = name => ({
        name, value: "", setCustomValidity(message) { this.error = message; },
    });
    const dataset = field("dataset");
    const tree = field("tree");
    const low = field("planting_year_min");
    const high = field("planting_year_max");
    const group = (label, ...inputs) => ({
        dataset: {filterLabel: label}, querySelectorAll: () => inputs, closest: () => null,
    });
    function element() {
        return {
            children: [], dataset: {}, classList: {toggle() {}},
            setAttribute(name, value) { this[name] = value; },
            addEventListener(event, listener) { this[event] = listener; },
            replaceChildren(...items) { this.children = items; },
            append(...items) { this.children.push(...items); },
            focus() {}, remove() { this.removed = true; },
        };
    }
    const years = group("Planting year", low, high);
    const form = {
        ...element(),
        querySelectorAll: () => [group("Dataset", dataset), group("Tree name", tree), years],
        reportValidity: () => !high.error,
    };
    const active = element();
    const clear = element();
    const reset = element();
    const elements = {
        "tree-filters": form, "tree-active-filters": active, "tree-clear": clear,
        "coverage-reset": reset, "tree-filter-toggle": element(), "tree-filter-count": element(),
    };
    const config = {
        coverageUrl: "/coverage/?revision=r1&tree=Tilia",
        datasetFilters: {"1": ["tree"], "2": ["tree", "planting_year"]},
    };
    const requests = [];
    const coverage = {
        hide() { requests.push("hide"); },
        show() { requests.push(new URL(config.coverageUrl).search); },
    };
    const window = {
        ...element(), location: new URL("https://example.com/map/?tree=Tilia"),
        removeEventListener(event) { delete this[event]; },
    };
    const context = vm.createContext({
        URL, URLSearchParams, window,
        document: {getElementById: id => elements[id], createElement: element},
        history: {pushState(state, title, url) { window.location = new URL(url, window.location); }},
        bootstrap: {Offcanvas: {getInstance: () => null}},
    });
    vm.runInContext(source, context);
    context.initRoadsideTreeFilters(coverage, config);
    assert.equal(tree.value, "Tilia");
    assert.equal(requests.at(-1), "?revision=r1&tree=Tilia");
    const submit = () => form.submit({preventDefault() {}});
    low.value = "2010";
    high.value = "2000";
    submit();
    assert.ok(high.error);
    assert.equal(window.location.search, "?tree=Tilia");
    low.value = "1990";
    tree.value = " Eiche & Linde ";
    form.input({target: low});
    submit();
    assert.equal(window.location.search, "?tree=Eiche+%26+Linde&planting_year_min=1990&planting_year_max=2000");
    assert.equal(requests.at(-2), "hide");
    assert.equal(requests.at(-1), "?revision=r1&tree=Eiche+%26+Linde&planting_year_min=1990&planting_year_max=2000");
    assert.equal(active.children.length, 2);
    assert.match(active.children[1]["aria-label"], /1990.*2000/);
    const previous = window.location;
    tree.value = "unapplied draft";
    active.children[1].click();
    assert.equal(window.location.search, "?tree=Eiche+%26+Linde");
    assert.equal(low.value, "");
    assert.equal(tree.value, "Eiche & Linde");
    assert.equal(reset.href, window.location.href);
    window.location = previous;
    window.popstate();
    assert.equal(high.value, "2000");
    assert.equal(active.children.length, 2);
    dataset.value = "1";
    dataset.selectedOptions = [{textContent: "Hamburg"}];
    form.input({target: dataset});
    assert.equal(years.hidden, true);
    assert.equal(low.disabled, true);
    assert.equal(high.disabled, true);
    submit();
    assert.equal(requests.at(-1), "?revision=r1&dataset=1&tree=Eiche+%26+Linde");
    assert.equal(window.location.search, "?dataset=1&tree=Eiche+%26+Linde");
    assert.equal(active.children[0]["aria-label"], "Remove Dataset · Hamburg");
    assert.equal(active.children.length, 2);
    clear.click();
    assert.equal(years.hidden, false);
    assert.equal(low.disabled, false);
    assert.equal(requests.at(-1), "?revision=r1");
    assert.equal(window.location.search, "");
    assert.equal(active.children.length, 0);
    config.onDatasetsChanged();
    assert.equal(window.popstate, undefined);
    assert.equal(form.removed, true);
    assert.equal(active.removed, true);
});
