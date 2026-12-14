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

const source = readFileSync(new URL("./format_utils.js", import.meta.url), "utf8");

function setup() {
    const sandbox = { console, URL, document: makeFakeDocument() };
    vm.createContext(sandbox);
    vm.runInContext(source, sandbox);
    return sandbox;
}

test("formatHeader humanizes snake_case and camelCase keys", () => {
    const sandbox = setup();
    assert.equal(sandbox.formatHeader("waste_category"), "Waste Category");
    assert.equal(sandbox.formatHeader("collectionSystem"), "Collection System");
    assert.equal(sandbox.formatHeader("name"), "Name");
});

test("formatList renders a ul for separator-delimited values", () => {
    const sandbox = setup();
    const list = sandbox.formatList("paper, glass , metal", ", ");
    assert.equal(list.tagName, "UL");
    assert.equal(list.className, "list-disc pl-4");
    const items = list.querySelectorAll("li");
    assert.equal(items.length, 3);
    assert.equal(items[1].textContent, "glass");
});

test("formatList renders HTML in items as literal text", () => {
    const sandbox = setup();
    const payload = "<img src=x onerror=alert(1)>";
    const list = sandbox.formatList(`paper; ${payload}`, "; ");
    assert.equal(list.querySelectorAll("li")[1].textContent, payload);
    assert.equal(list.querySelectorAll("img").length, 0);
    assert.deepEqual(list.nonEmptyHtmlWrites(), []);
});

test("formatList returns an empty string for empty input", () => {
    const sandbox = setup();
    assert.equal(sandbox.formatList(null, ", "), "");
    assert.equal(sandbox.formatList("", ", "), "");
    assert.equal(sandbox.formatList(" , ", ", "), "");
});

test("truncateUrl shortens only overlong urls", () => {
    const sandbox = setup();
    const short = "https://example.com";
    assert.equal(sandbox.truncateUrl(short), short);
    const long = `https://example.com/${"a".repeat(60)}`;
    const truncated = sandbox.truncateUrl(long);
    assert.equal(truncated.length, 43);
    assert.ok(truncated.endsWith("..."));
});

test("formatUrls renders a list with one link per http(s) url", () => {
    const sandbox = setup();
    assert.equal(sandbox.formatUrls(""), "");
    const list = sandbox.formatUrls("https://a.example, http://b.example");
    assert.equal(list.tagName, "UL");
    assert.equal(list.querySelectorAll("li").length, 2);
    const links = list.querySelectorAll("a");
    assert.equal(links.length, 2);
    assert.equal(links[0].href, "https://a.example");
    assert.equal(links[0].title, "https://a.example");
    assert.equal(links[0].target, "_blank");
    assert.equal(links[0].rel, "noopener noreferrer");
    assert.equal(links[0].textContent, "https://a.example");
});

test("formatUrls does not link non-http schemes or parse HTML", () => {
    const sandbox = setup();
    const list = sandbox.formatUrls("javascript:alert(1), <img src=x onerror=alert(1)>");
    assert.equal(list.querySelectorAll("a").length, 0);
    assert.equal(list.querySelectorAll("img").length, 0);
    const items = list.querySelectorAll("li");
    assert.equal(items[0].textContent, "javascript:alert(1)");
    assert.equal(items[1].textContent, "<img src=x onerror=alert(1)>");
    assert.deepEqual(list.nonEmptyHtmlWrites(), []);
});

test("appendFormattedValue appends strings as text and nodes as-is", () => {
    const sandbox = setup();
    const parent = makeFakeElement("p");
    sandbox.appendFormattedValue(parent, "<img src=x onerror=alert(1)>");
    sandbox.appendFormattedValue(parent, sandbox.formatList("a, b", ", "));
    assert.equal(parent.childNodes[0].nodeType, 3);
    assert.equal(parent.childNodes[0].textContent, "<img src=x onerror=alert(1)>");
    assert.equal(parent.childNodes[1].tagName, "UL");
    assert.equal(parent.querySelectorAll("img").length, 0);
});

test("createFieldConfig expands boolean shorthand with the default format", () => {
    const sandbox = setup();
    const config = sandbox.createFieldConfig({ name: true, internal: false });
    assert.equal(config.name.include, true);
    assert.equal(config.internal.include, false);
    assert.equal(config.name.format("oak"), "oak");
    assert.equal(config.name.format(null), "");
});

test("createFieldConfig keeps custom formatters and include flags", () => {
    const sandbox = setup();
    const config = sandbox.createFieldConfig({
        population: { include: false, format: (v) => v.toLocaleString() },
    });
    assert.equal(config.population.include, false);
    assert.equal(config.population.format(1200), (1200).toLocaleString());
});

test("createFieldConfig defaults include to true and format to identity", () => {
    const sandbox = setup();
    const config = sandbox.createFieldConfig({ notes: {} });
    assert.equal(config.notes.include, true);
    assert.equal(config.notes.format("text"), "text");
});
