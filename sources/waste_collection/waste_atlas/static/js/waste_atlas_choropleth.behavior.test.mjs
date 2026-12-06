import assert from "node:assert";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const HERE = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(join(HERE, "waste_atlas_choropleth.js"), "utf8");

function quantile(values, probability) {
  const position = (values.length - 1) * probability;
  const lower = Math.floor(position);
  const upper = Math.ceil(position);
  const weight = position - lower;
  return values[lower] * (1 - weight) + values[upper] * weight;
}

function geoMercator() {
  const projection = (point) => point;
  projection.extent = null;
  projection.fitExtent = (extent) => {
    projection.extent = extent;
    return projection;
  };
  projection.scale = () => projection.extent[1][0] - projection.extent[0][0];
  projection.stream = (stream) => stream;
  return projection;
}

function geoStream(geometry, stream) {
  function visit(node) {
    if (!node) return;
    if (node.type === "FeatureCollection") return node.features.forEach(visit);
    if (node.type === "Feature") return visit(node.geometry);
    if (node.type === "Polygon") {
      stream.polygonStart();
      node.coordinates.forEach((ring) => {
        stream.lineStart();
        ring.forEach((point) => stream.point(point[0], point[1]));
        stream.lineEnd();
      });
      stream.polygonEnd();
    }
  }
  visit(geometry);
}

function geoPath() {
  let projection;
  return {
    projection(next) {
      projection = next;
      return this;
    },
    bounds() {
      return projection.extent;
    },
  };
}

const assignedUrls = [];
const sandbox = {
  console,
  d3: { geoMercator, geoPath, geoStream, quantile },
  window: {
    location: {
      assign(url) {
        assignedUrls.push(url);
      },
      pathname: "/current/",
    },
  },
};
vm.createContext(sandbox);
vm.runInContext(source, sandbox);

const atlas = sandbox.WasteAtlasChoropleth;
atlas.setRenderDefaults({
  changeColors: {
    boundaryChanged: "#777777",
    changed: "#666666",
    decrease: "#111111",
    increase: "#333333",
    new: "#444444",
    noChange: "#222222",
    removed: "#555555",
  },
  export: {
    dpi: 300,
    heightMm: 110,
    legendFontFamily: "sans-serif",
    legendFontSizePt: 9,
    legendMaxWidthFraction: 0.52,
    maxHeightMm: 180,
    widthMm: 160,
  },
  exportLegend: {
    columns: "auto",
    itemFlow: "column",
    mapLayout: "auto",
    maxWidthFraction: 0.52,
    placement: "auto",
  },
  noDataColor: "#cccccc",
  quartileColors: ["#1", "#2", "#3", "#4"],
});

const { changes, collections, directory, layout, legend, quartiles, selection } = atlas;

test("directory search matches query terms at word starts", () => {
  assert.equal(directory.matchesSearch("residual waste bin size", "bin"), true);
  assert.equal(directory.matchesSearch("combined schedule", "bin"), false);
  assert.equal(directory.matchesSearch("biowaste bin capacity", "bio bin"), true);
  assert.equal(directory.matchesSearch("residual waste bin size", ""), true);
  assert.equal(directory.matchesSearch("combined schedule", "sched"), true);
  assert.equal(directory.matchesSearch("baden-württemberg", "würt"), true);
});

test("quartile categories use rounded whole-number labels", () => {
  const categories = quartiles.categories([10, 20, 30, 40], ["a", "b", "c", "d"]);

  assert.deepEqual(
    categories.map((category) => category.label),
    ["10 – 18 (Q1)", "18 – 25 (Q2)", "25 – 33 (Q3)", "33 – 40 (Q4)"],
  );
});

test("quartile labels apply the configured percentage multiplier", () => {
  const categories = quartiles.categories([0.1, 0.2, 0.3, 0.4], null, 100);

  assert.deepEqual(
    categories.map((category) => category.label),
    ["10 – 18 (Q1)", "18 – 25 (Q2)", "25 – 33 (Q3)", "33 – 40 (Q4)"],
  );
});

test("legend statuses follow collection categories and overlay patterns become footnotes", () => {
  const config = {
    categories: [
      { value: "no_collection", label: "No collection", color: "#eeeeee" },
      { value: "no_data", label: "No data", color: "#dddddd" },
    ],
    _hasNoDataCategory: true,
    _hasOverlayPattern: true,
    overlayPatternField: "source",
    overlayPatternLegendLabel: "Estimated from grouped values",
  };

  assert.deepEqual(
    legend.items(config, false).map((item) => item.label),
    ["No collection", "No data"],
  );
  assert.equal(legend.footnote(config, false), "Estimated from grouped values");
});

test("no-data legend entries depend on displayed catchments", () => {
  const config = {
    categories: [{ value: "available", label: "Available", color: "#111111" }],
    dataField: "status",
    noDataLabel: "No data",
  };
  const data = {
    catchments: { features: [{ properties: { catchment_id: 1 } }] },
    thematicData: [{ catchment_id: 1, status: "available" }],
  };

  legend.annotateFeatures(data, config);
  assert.deepEqual(legend.items(config, false).map((item) => item.label), ["Available"]);

  data.catchments.features.push({ properties: { catchment_id: 2 } });
  legend.annotateFeatures(data, config);
  assert.deepEqual(
    legend.items(config, false).map((item) => item.label),
    ["Available", "No data"],
  );
});

test("numeric change records classify increases, decreases, equality, additions and removals", () => {
  const records = changes.numericRecords(
    { dataField: "category", numericField: "amount" },
    [
      { catchment_id: 1, amount: 10 },
      { catchment_id: 2, amount: 4 },
      { catchment_id: 3, amount: 7 },
      { catchment_id: 5, amount: 6 },
    ],
    [
      { catchment_id: 1, amount: 12 },
      { catchment_id: 2, amount: 1 },
      { catchment_id: 4, amount: 9 },
      { catchment_id: 5, amount: 6 },
    ],
  );

  assert.deepEqual(
    Object.fromEntries(records.map((record) => [record.catchment_id, record.change_type])),
    { 1: "increase", 2: "decrease", 3: "removed", 4: "new", 5: "no_change" },
  );
});

test("numeric and categorical change maps use distinct legend titles", () => {
  assert.equal(
    changes.renderConfig({ fromYear: 2023, numericField: "amount", year: 2024 }, "Amounts")
      .legendTitle,
    "Difference",
  );
  assert.equal(
    changes.renderConfig({ fromYear: 2023, year: 2024 }, "Systems").legendTitle,
    "Change",
  );
});

test("export legend measurement fits short content and preserves explicit title lines", () => {
  const config = {
    categories: [{ value: "yes", label: "Yes", color: "#111111" }],
    legendTitle: "First line\nSecond line",
  };
  const measured = layout.measureExportLegend(config, 900, 1, "column");

  assert.ok(measured.width < 900);
  assert.deepEqual(measured.titleLines, ["First line", "Second line"]);
});

test("fixed export layout keeps the map outside a two-column right legend", () => {
  const config = {
    categories: [
      { value: "a", label: "Available data", color: "#111111" },
      { value: "b", label: "Missing data", color: "#222222" },
    ],
    dataField: "status",
    exportLegend: {
      columns: 2,
      itemFlow: "column",
      maxWidthFraction: 0.52,
      placement: "right",
    },
    legendTitle: "Status",
  };
  const data = {
    catchments: {
      features: [{ properties: { catchment_id: 1 } }],
      type: "FeatureCollection",
    },
    countryBorder: {
      features: [{ geometry: { coordinates: [], type: "Polygon" }, properties: {} }],
      type: "FeatureCollection",
    },
    thematicData: [{ catchment_id: 1, status: "a" }],
  };

  const exported = layout.exportLayout(data, config);

  assert.equal(exported.legendPlacement, "right");
  assert.equal(exported.legendColumns, 2);
  assert.ok(exported.mapExtent[1][0] < exported.legend.x);
  assert.equal(exported.warning, null);
});

test("bottom-right fit anchors the legend and reserves non-overlapping map space", () => {
  const config = {
    categories: [{ value: "a", label: "Available data", color: "#111111" }],
    dataField: "status",
    exportLegend: {
      columns: 1,
      itemFlow: "column",
      mapLayout: "fit",
      maxWidthFraction: 0.52,
      placement: "bottom-right",
    },
    legendTitle: "Status",
  };
  const data = {
    catchments: {
      features: [{ properties: { catchment_id: 1 } }],
      type: "FeatureCollection",
    },
    countryBorder: {
      features: [{ geometry: { coordinates: [], type: "Polygon" }, properties: {} }],
      type: "FeatureCollection",
    },
    thematicData: [{ catchment_id: 1, status: "a" }],
  };

  const exported = layout.exportLayout(data, config);

  assert.equal(exported.legendPlacement, "bottom-right");
  assert.equal(exported.legend.x + exported.legend.width, exported.width - 46);
  assert.equal(exported.legend.y + exported.legend.height, exported.height - 46);
  assert.ok(
    exported.mapExtent[1][0] < exported.legend.x
      || exported.mapExtent[1][1] < exported.legend.y,
  );
  assert.equal(exported.warning, null);
});

test("selector scope uses the option ISO country and clears a missing NUTS level", () => {
  const attributes = {
    "data-country": "DE",
    "data-nuts-level": "",
    "data-nuts-prefix": "DEF",
  };
  const select = {
    options: [
      {
        getAttribute(name) {
          return attributes[name];
        },
      },
    ],
    selectedIndex: 0,
    value: "germany-schleswig-holstein",
  };
  const region = selection.regionFromSelect(select);
  const config = selection.configForSelection(
    { country: "FR", nutsLevel: 3, nutsPrefix: "FR1" },
    region,
    2024,
    false,
  );

  assert.equal(region.country, "DE");
  assert.equal(config.country, "DE");
  assert.equal(config.nutsPrefix, "DEF");
  assert.equal("nutsLevel" in config, false);
  assert.match(selection.queryString(2024, null, region), /country=DE/);
  assert.doesNotMatch(selection.queryString(2024, null, region), /germany-schleswig/);
  assert.equal(new URLSearchParams(selection.queryString(2024, null, region, 'mine')).get('scope'), 'mine');
  assert.equal(new URLSearchParams(selection.queryString(2024, null, region, 'historical')).get('scope'), 'historical');
  assert.equal(new URLSearchParams(selection.queryString(2024, 2023, region, 'review')).get('scope'), 'review');
  assert.equal(
    new URL(atlas.selectorNavigationTarget('/change/', 2024, 2023, region, 'all'), 'https://example.org').searchParams.get('scope'),
    'all',
  );
});

test("scope fallback applies only to an absent scope", () => {
  const resolve = selection.resolvedScope;
  assert.equal(resolve({}), 'historical');
  assert.equal(resolve({ scope: null }), 'historical');
  assert.equal(resolve({ scope: 'published' }), 'published');
  assert.equal(resolve({ scope: 'archived' }), 'archived');
  assert.equal(resolve({ scope: 'historical' }), 'historical');
  // An explicit blank scope is preserved verbatim so it fails closed
  // downstream instead of widening to the public historical default.
  assert.equal(resolve({ scope: '' }), '');
});

test("collection activation opens the detail URL behind the displayed feature", () => {
  const feature = { properties: { collection_detail_url: "/collections/42/" } };

  assert.equal(collections.detailUrl(feature), "/collections/42/");
  collections.openChoice({}, feature);
  assert.deepEqual(assignedUrls, ["/collections/42/"]);
  assert.equal(collections.detailUrl({ properties: {} }), null);
  assert.equal(collections.detailUrl(null), null);
});

// ---- initSelectorControls DOM harness --------------------------------------

function domOption(attrs, text) {
  return {
    _attrs: attrs,
    getAttribute(name) {
      return name in attrs ? attrs[name] : null;
    },
    textContent: text || "",
    value: attrs.value || "",
    index: 0,
    hidden: false,
    disabled: false,
  };
}

function domSelect(id, options, value) {
  const listeners = {};
  const select = {
    id,
    options,
    value:
      value === undefined ? (options[0] ? options[0].value : "") : value,
    selectedIndex: 0,
    get selectedOptions() {
      const option = this.options[this.selectedIndex];
      return option ? [option] : [];
    },
    disabled: false,
    addEventListener(event, fn) {
      (listeners[event] ||= []).push(fn);
    },
    dispatch(event, payload) {
      (listeners[event] || []).forEach((fn) =>
        fn(payload || { preventDefault() {} })
      );
    },
  };
  options.forEach((option, i) => {
    option.index = i;
  });
  return select;
}

function domElement(id) {
  const listeners = {};
  const classes = new Set();
  return {
    id,
    href: undefined,
    textContent: "",
    disabled: false,
    dataset: {},
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      toggle: (name, force) => {
        const on = force === undefined ? !classes.has(name) : force;
        if (on) classes.add(name);
        else classes.delete(name);
      },
      contains: (name) => classes.has(name),
    },
    removeAttribute(name) {
      if (name === "href") this.href = undefined;
    },
    addEventListener(event, fn) {
      (listeners[event] ||= []).push(fn);
    },
    dispatch(event, payload) {
      (listeners[event] || []).forEach((fn) =>
        fn(payload || { preventDefault() {} })
      );
    },
  };
}

function selectorDom({ scopeValue } = {}) {
  const elements = {
    "sel-country": domSelect(
      "sel-country",
      [
        domOption(
          {
            value: "DE",
            "data-country": "DE",
            "data-nuts-prefix": "",
            "data-nuts-level": "",
          },
          "Germany",
        ),
      ],
      "DE",
    ),
    "sel-theme": domSelect(
      "sel-theme",
      [
        domOption(
          {
            value: "collection_system",
            "data-url": "/map/",
            "data-change-url": "/change/",
            "data-map-set": "DE",
            "data-theme-group": "collection",
            "data-search": "collection system",
          },
          "Collection system",
        ),
      ],
      "collection_system",
    ),
    "sel-year": domSelect(
      "sel-year",
      [domOption({ value: "2024" }, "2024"), domOption({ value: "2023" }, "2023")],
      "2024",
    ),
    "btn-load": domElement("btn-load"),
    "btn-toggle-change": domElement("btn-toggle-change"),
    "atlas-selection-form": domElement("atlas-selection-form"),
    "atlas-selector-status": domElement("atlas-selector-status"),
  };
  if (scopeValue !== undefined) {
    elements["sel-scope"] = domSelect(
      "sel-scope",
      [
        domOption({ value: "historical" }, "Historical"),
        domOption({ value: "private" }, "Workspace"),
        domOption({ value: scopeValue }, "Selected"),
      ],
      scopeValue,
    );
    elements["sel-scope"].selectedIndex = 2;
  }
  const previousDocument = sandbox.document;
  sandbox.document = {
    getElementById: (id) => elements[id] || null,
  };
  sandbox.window.location.href = "";
  return {
    elements,
    restore() {
      sandbox.document = previousDocument;
    },
  };
}

test("initSelectorControls initializes without a scope select", () => {
  const dom = selectorDom();
  try {
    const controller = atlas.initSelectorControls(() => {}, {});
    assert.ok(controller, "controller must initialize for anonymous maps");
    assert.match(
      dom.elements["btn-toggle-change"].href,
      /scope=historical/,
      "absent scope falls back to the historical request default",
    );
  } finally {
    dom.restore();
  }
});

test("explicit scopes survive the change-map toggle link without a selector", () => {
  for (const scope of ["published", "archived", "bogus", ""]) {
    const dom = selectorDom();
    try {
      atlas.initSelectorControls(() => {}, { scope });
      const target = new URL(
        dom.elements["btn-toggle-change"].href,
        "https://example.org",
      );
      assert.ok(target.searchParams.has("scope"), `scope ${scope} missing`);
      assert.equal(target.searchParams.get("scope"), scope);
    } finally {
      dom.restore();
    }
  }
});

test("navigateOrLoad navigates with the configured scope", () => {
  const dom = selectorDom();
  try {
    atlas.initSelectorControls(() => {}, { scope: "archived" });
    dom.elements["atlas-selection-form"].dispatch("submit");
    const target = new URL(
      sandbox.window.location.href,
      "https://example.org",
    );
    assert.equal(target.pathname, "/map/");
    assert.equal(target.searchParams.get("scope"), "archived");
  } finally {
    dom.restore();
  }
});

test("navigateOrLoad keeps an explicit blank scope instead of widening", () => {
  const dom = selectorDom();
  try {
    atlas.initSelectorControls(() => {}, { scope: "" });
    dom.elements["atlas-selection-form"].dispatch("submit");
    const target = new URL(
      sandbox.window.location.href,
      "https://example.org",
    );
    assert.ok(target.searchParams.has("scope"));
    assert.equal(target.searchParams.get("scope"), "");
  } finally {
    dom.restore();
  }
});

test("the scope select value takes precedence over the configured scope", () => {
  const dom = selectorDom({ scopeValue: "review" });
  try {
    atlas.initSelectorControls(() => {}, { scope: "historical" });
    assert.match(
      dom.elements["btn-toggle-change"].href,
      /scope=review/,
      "selector value must win over the configured default",
    );
    dom.elements["atlas-selection-form"].dispatch("submit");
    const target = new URL(
      sandbox.window.location.href,
      "https://example.org",
    );
    assert.equal(target.searchParams.get("scope"), "review");
  } finally {
    dom.restore();
  }
});

test("selector query string preserves an explicit blank scope", () => {
  const region = { country: "DE", nutsPrefix: "", nutsLevel: "" };
  const blank = new URLSearchParams(
    selection.queryString(2024, null, region, ""),
  );
  assert.ok(blank.has("scope"));
  assert.equal(blank.get("scope"), "");
  const absent = new URLSearchParams(selection.queryString(2024, null, region));
  assert.ok(!absent.has("scope"));
  const blankTarget = new URL(
    atlas.selectorNavigationTarget("/change/", 2024, 2023, region, ""),
    "https://example.org",
  );
  assert.ok(blankTarget.searchParams.has("scope"));
  assert.equal(blankTarget.searchParams.get("scope"), "");
});

test("wasteRatio classifies no_collection from the explicit flag", () => {
  const classified = sandbox.WasteAtlasChoropleth.transforms.wasteRatio([
    { catchment_id: 1, ratio: null, bio_amount: null, residual_amount: 50, no_collection: false },
    { catchment_id: 2, ratio: null, bio_amount: null, residual_amount: null, no_collection: true },
    { catchment_id: 3, ratio: 0.6, bio_amount: 30, residual_amount: 20, no_collection: false },
    { catchment_id: 4, ratio: null, bio_amount: null, residual_amount: 50 },
  ]);
  const byCatchment = Object.fromEntries(
    classified.map((row) => [row.catchment_id, row._classified]),
  );
  assert.equal(byCatchment[1], null);
  assert.equal(byCatchment[2], "no_bio");
  assert.equal(byCatchment[3], "high");
  assert.equal(byCatchment[4], null);
});
