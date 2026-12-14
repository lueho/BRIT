// Feature details must render API values as text, never as parsed HTML.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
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

const formatUtilsSource = readFileSync(
    new URL("../../../utils/static/js/format_utils.js", import.meta.url),
    "utf8",
);
const mapsSource = readFileSync(new URL("./maps.js", import.meta.url), "utf8");

const PAYLOAD = "<img src=x onerror=alert(1)>";

function setup(fieldConfigSource) {
    const container = makeFakeElement("div");
    const sandbox = {
        console,
        URL,
        URLSearchParams,
        AbortController,
        document: makeFakeDocument({ "summary-container": container }),
        addEventListener() {},
        dispatchEvent() {},
        mapConfig: {},
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(formatUtilsSource, sandbox);
    vm.runInContext(mapsSource, sandbox);
    vm.runInContext(fieldConfigSource, sandbox);
    return { sandbox, container };
}

test("renderFeatureDetails renders an HTML name as literal text", () => {
    const { sandbox, container } = setup(
        "var fieldConfig = createFieldConfig({ catchment: true, collector: true, fee_system: true });",
    );

    sandbox.renderFeatureDetails({
        catchment: PAYLOAD,
        collector: "Collector <b>bold</b>",
        fee_system: "Pay-as-you-throw",
    });

    assert.equal(container.querySelectorAll("img").length, 0);
    assert.equal(container.querySelectorAll("b").length, 0);
    assert.deepEqual(container.nonEmptyHtmlWrites(), []);
    assert.ok(container.textContent.includes(PAYLOAD));
    assert.ok(container.textContent.includes("Collector <b>bold</b>"));
    assert.ok(container.textContent.includes("Pay-as-you-throw"));
    assert.equal(container.querySelectorAll("p").length, 3);
    assert.equal(container.querySelectorAll("strong")[0].textContent, "Catchment:");
});

test("renderFeatureDetails appends list formatter nodes with escaped items", () => {
    const { sandbox, container } = setup(
        "var fieldConfig = createFieldConfig({ comments: { format: (v) => formatList(v, '; ') } });",
    );

    sandbox.renderFeatureDetails({ comments: `first; ${PAYLOAD}` });

    const items = container.querySelectorAll("li");
    assert.equal(items.length, 2);
    assert.equal(items[1].textContent, PAYLOAD);
    assert.equal(container.querySelectorAll("img").length, 0);
    assert.deepEqual(container.nonEmptyHtmlWrites(), []);
});

test("renderFeatureDetails renders numeric formatter output as text", () => {
    const { sandbox, container } = setup(
        "var fieldConfig = createFieldConfig({ population: { format: (v) => v.toLocaleString() } });",
    );

    sandbox.renderFeatureDetails({ population: 1200 });

    assert.ok(container.textContent.includes((1200).toLocaleString()));
});
