import assert from "node:assert";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const HERE = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(join(HERE, "waste_collection_map.js"), "utf8");
// In production the base template loads the shared helpers before this file.
const formatUtilsSource = readFileSync(
    join(HERE, "../../../../utils/static/js/format_utils.js"),
    "utf8"
);
const mapFeatureUtilsSource = readFileSync(
    join(HERE, "../../../../maps/static/js/map_feature_utils.js"),
    "utf8"
);

class FakeElement {
  constructor(tagName) {
    this.tagName = tagName.toUpperCase();
    this.children = [];
    this.attributes = {};
    this.dataset = {};
    this._text = "";
  }
  appendChild(child) {
    this.children.push(child);
    return child;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  getAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }
  set textContent(value) {
    this.children = [];
    this._text = String(value);
  }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join("");
  }
  set innerHTML(_value) {
    throw new Error("innerHTML must not be used for feature content");
  }
}

function fakeDocument(extra = {}) {
  return {
    getElementById: () => null,
    addEventListener() {},
    dispatchEvent() {},
    createElement: tag => new FakeElement(tag),
    ...extra,
  };
}

function descendants(node) {
  return node.children.flatMap(child => [child, ...descendants(child)]);
}

const XSS_PAYLOAD = "<img src=x onerror=alert(1)>";

function loadMapSandbox(overrides = {}) {
  const sandbox = {
    AbortController,
    CustomEvent: class CustomEvent {},
    URLSearchParams,
    console,
    document: fakeDocument(),
    getFeatureDetails: () => new Promise(() => {}),
    bootstrap: { Tab: { getOrCreateInstance: () => ({ show() {} }) } },
    dispatchEvent() {},
    ...overrides,
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(formatUtilsSource, sandbox);
  vm.runInContext(mapFeatureUtilsSource, sandbox);
  vm.runInContext(source, sandbox);
  return sandbox;
}

function clickSandbox(polygons, popups) {
  class Polygon {}
  polygons.forEach(layer => Object.setPrototypeOf(layer, Polygon.prototype));
  const sandbox = loadMapSandbox({
    L: { Polygon, point: (x, y) => ({ x, y }) },
    turf: { inside: () => true },
    map: {
      openPopup(content) {
        popups.push(content);
      },
    },
  });
  const featureGroup = { eachLayer: cb => polygons.forEach(cb) };
  return { sandbox, featureGroup };
}

function polygonLayer(properties) {
  return {
    feature: { properties },
    toGeoJSON() {
      return { geometry: {} };
    },
  };
}

test("selecting a collection activates the Summary tab before details load", () => {
  let detailsRequested = false;
  let summaryTabShown = false;
  const elements = {
    "summary-container": { innerHTML: "" },
    "summary-tab": {},
  };
  const sandbox = {
    AbortController,
    CustomEvent: class CustomEvent {
      constructor(type, init) {
        this.type = type;
        this.detail = init.detail;
      }
    },
    URLSearchParams,
    console,
    document: {
      getElementById(id) {
        return elements[id] || null;
      },
      addEventListener() {},
      dispatchEvent() {},
    },
    getFeatureDetails() {
      detailsRequested = true;
      return new Promise(() => {});
    },
    bootstrap: {
      Tab: {
        getOrCreateInstance() {
          return {
            show() {
              summaryTabShown = true;
            },
          };
        },
      },
    },
    dispatchEvent() {},
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(formatUtilsSource, sandbox);
  vm.runInContext(mapFeatureUtilsSource, sandbox);
  vm.runInContext(source, sandbox);

  vm.runInContext("SelectionController", sandbox).select(42);

  assert.equal(detailsRequested, true);
  assert.equal(summaryTabShown, true);
});

test("popup links carry data-wc-select and no inline onclick handler", () => {
  const popups = [];
  const polygons = [11, 22].map(id =>
    polygonLayer({ id, catchment: "C", waste_category: "W", collection_system: "S" })
  );
  const { sandbox, featureGroup } = clickSandbox(polygons, popups);

  sandbox.featureClickHandler({ latlng: { lng: 14, lat: 55 } }, featureGroup);

  const links = descendants(popups[0]).filter(node => node.tagName === "A");
  assert.deepEqual(links.map(link => link.dataset.wcSelect), ["11", "22"]);
  links.forEach(link => assert.equal(link.getAttribute("onclick"), null));
});

test("hover tooltip and popup render the catchment name as text", () => {
  const bindings = {};
  const sandbox = loadMapSandbox();
  const featuresLayer = {
    bindTooltip(fn) {
      bindings.tooltip = fn;
    },
    bindPopup(fn) {
      bindings.popup = fn;
    },
    on() {},
  };
  sandbox.createFeatureLayerBindings(featuresLayer);
  const layer = { feature: { properties: { catchment: XSS_PAYLOAD } } };

  for (const kind of ["tooltip", "popup"]) {
    const content = bindings[kind](layer);
    assert.equal(typeof content, "object", `${kind} must be a DOM node, not an HTML string`);
    assert.equal(descendants(content).some(node => node.tagName === "IMG"), false);
    assert.equal(content.textContent, XSS_PAYLOAD);
  }
});

for (const count of [1, 2]) {
  test(`click popup renders ${count} feature name(s) as text`, () => {
    const popups = [];
    const polygons = Array.from({ length: count }, (_, i) =>
      polygonLayer({
        id: i + 1,
        catchment: XSS_PAYLOAD,
        waste_category: XSS_PAYLOAD,
        collection_system: XSS_PAYLOAD,
      })
    );
    const { sandbox, featureGroup } = clickSandbox(polygons, popups);
    vm.runInContext("SelectionController.select = () => {};", sandbox);

    sandbox.featureClickHandler({ latlng: { lng: 14, lat: 55 } }, featureGroup);

    const content = popups[0];
    assert.equal(typeof content, "object", "popup must be a DOM node, not an HTML string");
    const nodes = descendants(content);
    assert.equal(nodes.some(node => node.tagName === "IMG"), false);
    assert.equal(nodes.find(node => node.tagName === "STRONG").textContent, XSS_PAYLOAD);
    const links = nodes.filter(node => node.tagName === "A");
    assert.equal(links.length, count);
    links.forEach(link => assert.equal(link.textContent, `${XSS_PAYLOAD} - ${XSS_PAYLOAD}`));
  });
}

test("a delegated click on a popup link selects the feature without a page reload", () => {
  let clickHandler = null;
  let prevented = false;
  const sandbox = {
    AbortController,
    CustomEvent: class CustomEvent {},
    URLSearchParams,
    console,
    document: {
      getElementById: () => null,
      addEventListener(type, cb) {
        if (type === "click") clickHandler = cb;
      },
      dispatchEvent() {},
    },
    getFeatureDetails: () => new Promise(() => {}),
    bootstrap: { Tab: { getOrCreateInstance: () => ({ show() {} }) } },
    dispatchEvent() {},
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(formatUtilsSource, sandbox);
  vm.runInContext(mapFeatureUtilsSource, sandbox);
  vm.runInContext(source, sandbox);
  vm.runInContext(
    "SelectionController.select = (fid) => { window.__testSelectedId = fid; };",
    sandbox
  );

  const link = { dataset: { wcSelect: "42" } };
  const event = {
    target: { closest: () => link },
    preventDefault() {
      prevented = true;
    },
  };
  clickHandler(event);

  assert.equal(sandbox.__testSelectedId, "42");
  assert.equal(prevented, true);
  assert.equal(sandbox.__wc_selectFromPopup, undefined);
});
