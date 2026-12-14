import assert from "node:assert";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

// Minimal DOM stand-in for dependency-free node:test suites.
//
// Assigning innerHTML records the raw string and turns every `<tag` it
// contains into a child element, so a test can detect markup that a real
// browser would have parsed (e.g. an injected <img onerror=...>).

class FakeNode {
    constructor(nodeType, tagName = null, text = "") {
        this.nodeType = nodeType;
        this.tagName = tagName;
        this.childNodes = [];
        this.attributes = {};
        this.htmlWrites = [];
        this.classList = { add() {}, remove() {} };
        this._text = text;
    }

    appendChild(child) {
        if (child.nodeType === 11) {
            this.childNodes.push(...child.childNodes);
            child.childNodes = [];
        } else {
            this.childNodes.push(child);
        }
        return child;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    get textContent() {
        if (this.nodeType === 3) {
            return this._text;
        }
        return this.childNodes.map((child) => child.textContent).join("");
    }

    set textContent(value) {
        if (this.nodeType === 3) {
            this._text = String(value);
        } else {
            this.childNodes = [new FakeNode(3, null, String(value))];
        }
    }

    get innerHTML() {
        return "";
    }

    set innerHTML(value) {
        const html = String(value);
        this.htmlWrites.push(html);
        this.childNodes = [];
        for (const match of html.matchAll(/<([a-zA-Z][a-zA-Z0-9]*)/g)) {
            this.childNodes.push(new FakeNode(1, match[1].toUpperCase()));
        }
    }

    descendants() {
        return this.childNodes.flatMap((child) => [child, ...child.descendants()]);
    }

    querySelectorAll(tagName) {
        const wanted = tagName.toUpperCase();
        return this.descendants().filter((node) => node.tagName === wanted);
    }

    nonEmptyHtmlWrites() {
        return [this, ...this.descendants()]
            .flatMap((node) => node.htmlWrites)
            .filter((html) => html !== "");
    }
}

function makeFakeDocument(elementsById = {}) {
    return {
        createElement: (tagName) => new FakeNode(1, tagName.toUpperCase()),
        createTextNode: (text) => new FakeNode(3, null, String(text)),
        createDocumentFragment: () => new FakeNode(11),
        getElementById: (id) => elementsById[id] || null,
        querySelector: () => null,
        addEventListener() {},
        dispatchEvent() {},
    };
}

function makeFakeElement(tagName = "div") {
    return new FakeNode(1, tagName.toUpperCase());
}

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
  const popupHtml = [];
  const polygons = [11, 22].map(id => ({
    feature: {
      properties: { id, catchment: "C", waste_category: "W", collection_system: "S" },
    },
    toGeoJSON() {
      return { geometry: {} };
    },
  }));
  class Polygon {}
  const sandbox = {
    AbortController,
    CustomEvent: class CustomEvent {},
    URLSearchParams,
    console,
    L: { Polygon, point: (x, y) => ({ x, y }) },
    turf: { inside: () => true },
    map: {
      openPopup(html) {
        popupHtml.push(html);
      },
    },
    document: {
      getElementById: () => null,
      addEventListener() {},
      dispatchEvent() {},
    },
    getFeatureDetails: () => new Promise(() => {}),
    bootstrap: { Tab: { getOrCreateInstance: () => ({ show() {} }) } },
  };
  polygons.forEach(layer => Object.setPrototypeOf(layer, Polygon.prototype));
  const featureGroup = { eachLayer: cb => polygons.forEach(cb) };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(formatUtilsSource, sandbox);
  vm.runInContext(mapFeatureUtilsSource, sandbox);
  vm.runInContext(source, sandbox);

  sandbox.featureClickHandler({ latlng: { lng: 14, lat: 55 } }, featureGroup);

  assert.match(popupHtml[0], /data-wc-select="11"/);
  assert.match(popupHtml[0], /data-wc-select="22"/);
  assert.doesNotMatch(popupHtml[0], /onclick=/);
});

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

test("fieldConfig sources formatter builds safe link nodes", () => {
  const sandbox = {
    AbortController,
    CustomEvent: class CustomEvent {},
    URL,
    URLSearchParams,
    console,
    document: makeFakeDocument(),
    dispatchEvent() {},
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(formatUtilsSource, sandbox);
  vm.runInContext(mapFeatureUtilsSource, sandbox);
  vm.runInContext(source, sandbox);

  const fieldConfig = vm.runInContext("fieldConfig", sandbox);
  const list = fieldConfig.sources.format([
    "https://example.org/a",
    "javascript:alert(1)",
    "<img src=x onerror=alert(1)>",
  ]);

  assert.equal(list.tagName, "UL");
  const links = list.querySelectorAll("a");
  assert.equal(links.length, 1);
  assert.equal(links[0].href, "https://example.org/a");
  assert.equal(list.querySelectorAll("img").length, 0);
  assert.deepEqual(list.nonEmptyHtmlWrites(), []);
  assert.equal(fieldConfig.sources.format([]), "");

  const comments = fieldConfig.comments.format("ok; <img src=x onerror=alert(1)>");
  assert.equal(comments.querySelectorAll("li")[1].textContent, "<img src=x onerror=alert(1)>");
  assert.equal(comments.querySelectorAll("img").length, 0);
});
