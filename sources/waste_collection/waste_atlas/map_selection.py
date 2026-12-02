"""Region/theme selection registry for the Waste Atlas map selector.

``WASTE_ATLAS_MAP_SELECTIONS`` is derived from the page registry in
``pages.py`` so that every routed map page automatically appears in the
selector with a consistent label.
"""

from copy import deepcopy
from functools import lru_cache
from urllib.parse import urlencode

from django.conf import settings
from django.urls import get_urlconf

from .map_configs import MAP_CONFIGS
from .pages import MAP_PAGES, MAP_SET_LABELS

# Short selector label per theme key.
THEME_LABELS = {
    "access_control": "Access control",
    "bin_configuration": "Bin configuration",
    "biowaste_collection_amount": "Biowaste amount",
    "biowaste_collection_count": "Biowaste collection count",
    "biowaste_collection_point_count": "Biowaste collection points",
    "biowaste_collection_system": "Biowaste collection system",
    "biowaste_fee_system": "Biowaste fees",
    "biowaste_frequency": "Biowaste schedule",
    "biowaste_impurity": "Biowaste impurity",
    "biowaste_min_bin_size": "Biowaste bin size",
    "biowaste_required_bin_capacity": "Biowaste bin capacity",
    "bw_rw_kg": "Biowaste in residual waste (kg)",
    "bw_rw_percentage": "Biowaste in residual waste (%)",
    "collection_count_ratio": "Collection-count ratio",
    "collection_orga_level": "Collections: admin. level",
    "collection_point_count": "Collection points",
    "collection_point_count_ratio": "Collection-point ratio",
    "collection_support": "Collection aids",
    "collection_system": "Biowaste collection systems",
    "combined_collection_count": "Combined collection count",
    "combined_collection_system": "Combined collection system",
    "combined_fee_system": "Combined fees",
    "combined_frequency": "Combined schedule",
    "connection_rate": "Connection rate",
    "participation_policy": "Participation Policy",
    "food_waste_category": "Accepted food waste",
    "fwtot_rw_kg": "Food waste in residual waste (kg)",
    "green_waste_collection_amount": "Green waste amount",
    "green_waste_collection_system_count": "Green waste system count",
    "min_bin_size_ratio": "Minimum bin-size ratio",
    "orga_level": "Collectors: admin. level",
    "organic_collection_amount": "Organic-fraction amount",
    "organic_waste_ratio": "Organic separation rate",
    "paper_bags": "Paper products",
    "plastic_bags": "Plastic bags",
    "population_density": "Population density",
    "residual_collection_amount": "Residual waste amount",
    "residual_collection_count": "Residual waste collection count",
    "residual_collection_point_count": "Residual waste collection points",
    "residual_collection_system": "Residual waste collection system",
    "residual_fee_system": "Residual waste fees",
    "residual_frequency": "Residual waste schedule",
    "residual_min_bin_size": "Residual waste bin size",
    "residual_required_bin_capacity": "Residual waste bin capacity",
    "system_access_control": "System + access/use control",
    "target_waste_category": "Target waste category",
    "waste_ratio": "Biobin separation rate",
    "weekly_bp_access_days": "Bring-point access days",
}


def _build_selections():
    """Build the map-set/theme selection registry from ``MAP_PAGES``."""
    selections = {}
    for page in MAP_PAGES:
        map_set = page["selector_set"]
        if not map_set:
            continue
        themes = selections.setdefault(
            map_set, {"label": MAP_SET_LABELS[map_set], "themes": {}}
        )["themes"]
        themes[page["theme"]] = {
            "label": THEME_LABELS[page["theme"]],
            "route_name": page["name"],
        }
    return dict(sorted(selections.items()))


WASTE_ATLAS_MAP_SELECTIONS = _build_selections()


def _build_map_set_region_scopes():
    scopes = {}
    for page in MAP_PAGES:
        map_set = page["selector_set"]
        if not map_set or map_set in scopes:
            continue
        scopes[map_set] = {
            "country": page["country"],
            "nuts_prefix": page.get("nuts_prefix", ""),
            "nuts_level": str(page.get("nuts_level", "") or ""),
        }
    return scopes


MAP_SET_REGION_SCOPES = _build_map_set_region_scopes()

# Map sets fixed to one publication year (``year_lock`` on the region): the
# selector offers only that year and no change map exists for the set.
MAP_SET_YEAR_LOCKS = {
    page["selector_set"]: page["year"]
    for page in MAP_PAGES
    if page["selector_set"] and page.get("year_lock")
}

# ── Overview directory ──────────────────────────────────────────────────────
# Region tabs on the overview page. Each tab groups one or more map sets so the
# registry-driven directory stays browseable. ``id`` doubles as the ``?region=``
# query-string value and the tab pane id (``atlas-<id>``).
OVERVIEW_REGION_GROUPS = (
    {"id": "europe", "label": "Europe", "map_sets": ()},
    {
        "id": "germany",
        "label": "Germany",
        "map_sets": ("DE", "DE-AA2022", "DE-BW-RP", "DE-BW", "DE-RP", "DE-NW"),
    },
    {"id": "catalonia", "label": "Catalonia", "map_sets": ("ES-CT",)},
    {
        "id": "italy-south-tyrol",
        "label": "Italy & South Tyrol",
        "map_sets": ("IT", "IT-ST"),
    },
    {
        "id": "other-countries",
        "label": "Other countries",
        "map_sets": ("DK", "SE", "NL", "BE", "BE-FL-BR"),
    },
)

OVERVIEW_DEFAULT_REGION = "germany"

# Generic, non-regional Europe-wide maps shown under the "Europe" tab. An empty
# ``category`` marks a map as category-agnostic (always visible regardless of the
# waste-category filter).
OVERVIEW_EUROPE_MAPS = (
    {
        "route_name": "waste-atlas-europe-data-coverage-map",
        "title": "Data coverage",
        "category": "",
    },
    {
        "route_name": "waste-atlas-europe-biowaste-collection-amount-map",
        "title": "Biowaste amount",
        "category": "biowaste",
    },
)

# Directory sections group a region's themes under clear headings. Ordering is
# the display order; membership is keyed by the theme group (see
# ``_selection_theme_group``).
DIRECTORY_SECTION_ORDER = (
    "organisation",
    "systems",
    "bins",
    "points",
    "schedule",
    "counts",
    "fees",
    "amounts",
)

DIRECTORY_SECTION_LABELS = {
    "organisation": "Organisation & coverage",
    "systems": "Collection systems & materials",
    "bins": "Bins",
    "points": "Collection points",
    "schedule": "Schedule",
    "counts": "Collection counts",
    "fees": "Fees",
    "amounts": (
        "Waste-related quantities, ratios and compositions (Key Performance Indicators)"
    ),
}

DIRECTORY_SECTION_ICONS = {
    "organisation": "fa-sitemap",
    "systems": "fa-recycle",
    "bins": "fa-trash-alt",
    "points": "fa-map-pin",
    "schedule": "fa-calendar-alt",
    "counts": "fa-redo",
    "fees": "fa-euro-sign",
    "amounts": "fa-chart-bar",
}

DIRECTORY_THEME_GROUP_SECTIONS = {
    "orga_level": "organisation",
    "collection_orga_level": "organisation",
    "population_density": "organisation",
    "collection_system": "systems",
    "connection_rate": "systems",
    "participation_policy": "systems",
    "food_waste_category": "systems",
    "target_waste_category": "systems",
    "paper_bags": "systems",
    "plastic_bags": "systems",
    "collection_support": "systems",
    "access_control": "systems",
    "system_access_control": "systems",
    "impurity": "amounts",
    "weekly_bp_access_days": "systems",
    "bin_configuration": "bins",
    "min_bin_size": "bins",
    "min_bin_size_ratio": "bins",
    "required_bin_capacity": "bins",
    "collection_point_count": "points",
    "collection_point_count_ratio": "points",
    "collection_system_count": "points",
    "frequency": "schedule",
    "collection_count": "counts",
    "collection_count_ratio": "counts",
    "fee_system": "fees",
    "collection_amount": "amounts",
    "bw_rw_percentage": "amounts",
    "bw_rw_kg": "amounts",
    "fwtot_rw_kg": "amounts",
    "waste_ratio": "amounts",
}

MAP_SELECTION_YEARS = ("2020", "2021", "2022", "2023", "2024")

MAP_SELECTION_THEME_ORDER = {
    "orga_level": 10,
    "collection_orga_level": 11,
    "population_density": 20,
    "collection_system": 100,
    "food_waste_category": 110,
    "target_waste_category": 115,
    "paper_bags": 120,
    "plastic_bags": 130,
    "collection_support": 140,
    "residual_min_bin_size": 150,
    "biowaste_min_bin_size": 160,
    "residual_required_bin_capacity": 170,
    "biowaste_required_bin_capacity": 180,
    "collection_point_count": 190,
    "biowaste_collection_point_count": 200,
    "residual_collection_point_count": 210,
    "green_waste_collection_system_count": 220,
    "residual_frequency": 300,
    "biowaste_frequency": 310,
    "combined_frequency": 320,
    "residual_collection_count": 400,
    "biowaste_collection_count": 410,
    "combined_collection_count": 420,
    "collection_count_ratio": 430,
    "collection_point_count_ratio": 440,
    "residual_fee_system": 500,
    "biowaste_fee_system": 510,
    "combined_fee_system": 520,
    "residual_collection_amount": 600,
    "biowaste_collection_amount": 610,
    "green_waste_collection_amount": 620,
    "organic_collection_amount": 630,
    "waste_ratio": 640,
    "organic_waste_ratio": 650,
    "bw_rw_percentage": 660,
    "bw_rw_kg": 661,
    "fwtot_rw_kg": 662,
    "connection_rate": 700,
    "participation_policy": 710,
}

MAP_SELECTION_WASTE_CATEGORIES = {
    "general": "General / not waste-specific",
    "residual": "Residual waste",
    "biowaste": "Biowaste",
    "green_waste": "Green waste",
    "organic": "Organic fraction",
    "combined": "Combined waste categories",
}

MAP_SELECTION_THEME_LABELS = {
    "collection_amount": "Collected amount",
    "collection_count": "Collection count",
    "collection_point_count": "Collection points",
    "collection_system": "Collection system",
    "collection_system_count": "Collection system count",
    "fee_system": "Fees",
    "frequency": "Schedule",
    "min_bin_size": "Bin size",
    "required_bin_capacity": "Bin capacity",
}

MAP_SELECTION_EXACT_THEME_LABELS = {
    "collection_system": "Primary collection system",
    "biowaste_collection_system": "Biowaste collection system",
}

MAP_SELECTION_WASTE_CATEGORY_PREFIXES = (
    ("green_waste_", "green_waste"),
    ("residual_", "residual"),
    ("biowaste_", "biowaste"),
    ("organic_", "organic"),
    ("combined_", "combined"),
)

MAP_SELECTION_WASTE_CATEGORY_OVERRIDES = {
    "collection_system": "biowaste",
    "connection_rate": "biowaste",
    "participation_policy": "biowaste",
    "food_waste_category": "biowaste",
    "target_waste_category": "biowaste",
    "paper_bags": "biowaste",
    "plastic_bags": "biowaste",
    "collection_support": "biowaste",
    "bw_rw_percentage": "residual",
    "bw_rw_kg": "residual",
    "fwtot_rw_kg": "residual",
}

# Themes whose displayed value is derived from one deterministic primary
# collection. Themes computed from region or collector properties are
# intentionally omitted because they have no collection behind their value.
COLLECTION_DETAIL_CATEGORY_BY_THEME = {
    "access_control": "biowaste",
    "bin_configuration": "biowaste",
    "bw_rw_percentage": "residual",
    "bw_rw_kg": "residual",
    "biowaste_collection_amount": "biowaste",
    "biowaste_collection_count": "biowaste",
    "biowaste_collection_point_count": "biowaste",
    "biowaste_collection_system": "biowaste",
    "biowaste_fee_system": "biowaste",
    "biowaste_frequency": "biowaste",
    "biowaste_impurity": "biowaste",
    "biowaste_min_bin_size": "biowaste",
    "biowaste_required_bin_capacity": "biowaste",
    "collection_orga_level": "all",
    "collection_point_count": "all",
    "collection_support": "biowaste",
    "collection_system": "biowaste",
    "connection_rate": "biowaste",
    "food_waste_category": "biowaste",
    "fwtot_rw_kg": "residual",
    "green_waste_collection_amount": "green_waste",
    "green_waste_collection_system_count": "green_waste",
    "paper_bags": "biowaste",
    "participation_policy": "biowaste",
    "plastic_bags": "biowaste",
    "residual_collection_amount": "residual",
    "residual_collection_count": "residual",
    "residual_collection_point_count": "residual",
    "residual_collection_system": "residual",
    "residual_fee_system": "residual",
    "residual_frequency": "residual",
    "residual_min_bin_size": "residual",
    "residual_required_bin_capacity": "residual",
    "target_waste_category": "biowaste",
    "weekly_bp_access_days": "biowaste",
}

# Composite themes combine several streams into a single displayed value, so no
# single collection "drives" it. Clicking such a catchment offers every
# contributing collection instead of guessing one.
COMPOSITE_COLLECTION_DETAIL_CATEGORIES_BY_THEME = {
    "collection_count_ratio": ("biowaste", "residual"),
    "collection_point_count_ratio": ("biowaste", "residual"),
    "combined_collection_count": ("biowaste", "residual"),
    "combined_collection_system": ("biowaste", "residual"),
    "combined_fee_system": ("biowaste", "residual"),
    "combined_frequency": ("biowaste", "residual"),
    "min_bin_size_ratio": ("biowaste", "residual"),
    "organic_collection_amount": ("biowaste", "green_waste"),
    "organic_waste_ratio": ("biowaste", "green_waste", "residual"),
    "system_access_control": ("biowaste", "residual"),
    "waste_ratio": ("biowaste", "residual"),
}


def collection_detail_categories_for_theme(theme):
    """Return the collection categories a click on *theme* may open.

    Empty for themes computed from region properties, which have no collection
    to open at all.
    """
    composite = COMPOSITE_COLLECTION_DETAIL_CATEGORIES_BY_THEME.get(theme)
    if composite:
        return tuple(composite)
    single = COLLECTION_DETAIL_CATEGORY_BY_THEME.get(theme)
    return (single,) if single else ()


def _selection_waste_category(theme):
    if theme in MAP_SELECTION_WASTE_CATEGORY_OVERRIDES:
        return MAP_SELECTION_WASTE_CATEGORY_OVERRIDES[theme]
    for prefix, waste_category in MAP_SELECTION_WASTE_CATEGORY_PREFIXES:
        if theme.startswith(prefix):
            return waste_category
    return "general"


def _selection_theme_group(theme):
    for prefix, _waste_category in MAP_SELECTION_WASTE_CATEGORY_PREFIXES:
        if theme.startswith(prefix):
            return theme.removeprefix(prefix)
    return theme


def _selection_theme_label(theme, theme_selection):
    if theme in MAP_SELECTION_EXACT_THEME_LABELS:
        return MAP_SELECTION_EXACT_THEME_LABELS[theme]
    theme_group = _selection_theme_group(theme)
    return MAP_SELECTION_THEME_LABELS.get(theme_group, theme_selection["label"])


def _theme_sort_key(theme_item):
    theme, theme_selection = theme_item
    return (
        MAP_SELECTION_THEME_ORDER.get(theme, 1000),
        theme_selection["label"],
    )


def _selected_waste_category(selected_map_set, selected_theme, themes_by_map_set):
    selected_category = _selection_waste_category(selected_theme)
    available_categories = {
        theme["waste_category"] for theme in themes_by_map_set.get(selected_map_set, [])
    }
    if selected_category in available_categories:
        return selected_category
    for category in MAP_SELECTION_WASTE_CATEGORIES:
        if category in available_categories:
            return category
    return selected_category


def _theme_context_sort_key(theme_selection):
    return (
        MAP_SELECTION_THEME_ORDER.get(theme_selection["value"], 1000),
        theme_selection["label"],
    )


def _generic_theme_options(reverse_func):
    generic_pages_by_theme = {}
    for page in MAP_PAGES:
        if page["selector_set"] is None:
            generic_pages_by_theme.setdefault(page["theme"], page)

    return [
        {
            "value": theme,
            "theme_group": _selection_theme_group(theme),
            "waste_category": _selection_waste_category(theme),
            "label": _selection_theme_label(
                theme,
                {"label": THEME_LABELS[theme]},
            ),
            "url": reverse_func(page["name"]),
            "change_url": "",
            "generic": True,
        }
        for theme, page in generic_pages_by_theme.items()
    ]


def _add_generic_theme_fallbacks(themes_by_map_set, reverse_func):
    generic_theme_options = _generic_theme_options(reverse_func)
    for map_set, selected_themes in themes_by_map_set.items():
        if map_set in MAP_SET_YEAR_LOCKS:
            continue
        existing_themes = {theme["value"] for theme in selected_themes}
        selected_themes.extend(
            theme.copy()
            for theme in generic_theme_options
            if theme["value"] not in existing_themes
        )
        selected_themes.sort(key=_theme_context_sort_key)


def _map_set_scope_params(map_set):
    scope = MAP_SET_REGION_SCOPES.get(map_set)
    if not scope:
        return {}
    params = {"country": scope["country"]}
    if scope["nuts_prefix"]:
        params["nuts_prefix"] = scope["nuts_prefix"]
    if scope["nuts_level"]:
        params["nuts_level"] = scope["nuts_level"]
    return params


def _url_with_map_set_scope(url, map_set):
    params = _map_set_scope_params(map_set)
    if not params:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{urlencode(params)}"


def resolve_map_set(country, nuts_prefix="", nuts_level=""):
    nuts_level = str(nuts_level or "")
    for map_set, scope in MAP_SET_REGION_SCOPES.items():
        if (
            scope["country"] == country
            and scope["nuts_prefix"] == (nuts_prefix or "")
            and scope["nuts_level"] == nuts_level
        ):
            return map_set
    return country


def _resolved_map_selection(reverse_func):
    """Resolve all selector URLs — expensive, only depends on ``reverse_func``."""
    map_sets = []
    themes_by_map_set = {}
    for map_set, map_selection in WASTE_ATLAS_MAP_SELECTIONS.items():
        themes_by_map_set[map_set] = [
            {
                "value": theme,
                "theme_group": _selection_theme_group(theme),
                "waste_category": _selection_waste_category(theme),
                "label": _selection_theme_label(theme, theme_selection),
                "url": reverse_func(theme_selection["route_name"]),
                # Year-locked sets have a single fixed year; there is
                # nothing to compare, so no change map is offered.
                "change_url": ""
                if map_set in MAP_SET_YEAR_LOCKS
                else reverse_func("waste-atlas-change-map", args=[map_set, theme]),
            }
            for theme, theme_selection in sorted(
                map_selection["themes"].items(), key=_theme_sort_key
            )
        ]
        map_sets.append(
            {
                "value": map_set,
                "label": map_selection["label"],
                "country": MAP_SET_REGION_SCOPES[map_set]["country"],
                "nuts_prefix": MAP_SET_REGION_SCOPES[map_set]["nuts_prefix"],
                "nuts_level": MAP_SET_REGION_SCOPES[map_set]["nuts_level"],
            }
        )
    _add_generic_theme_fallbacks(themes_by_map_set, reverse_func)
    return map_sets, themes_by_map_set


def _resolved_urlconf():
    """The urlconf ``reverse`` would use — thread-local override or default."""
    return get_urlconf() or settings.ROOT_URLCONF


@lru_cache(maxsize=32)
def _map_selection_base(reverse_func, urlconf):
    """Resolved selector structure shared across calls.

    The registry is static, so resolving ~600 URLs once per reverse function
    and urlconf is enough; callers get a ``deepcopy`` and apply their
    per-request selection flags on top.
    """
    return _resolved_map_selection(reverse_func)


def build_map_selection_context(
    reverse_func, selected_map_set="DE", selected_theme="orga_level"
):
    map_sets, themes_by_map_set = deepcopy(
        _map_selection_base(reverse_func, _resolved_urlconf())
    )
    for entry in map_sets:
        entry["selected"] = entry["value"] == selected_map_set
    return {
        "map_selection_map_sets": map_sets,
        "map_selection_themes_by_map_set": themes_by_map_set,
        "map_selection_waste_categories": MAP_SELECTION_WASTE_CATEGORIES,
        "map_selection_years": MAP_SELECTION_YEARS,
        "atlas_urlconf": _resolved_urlconf(),
        "selected_map_set": selected_map_set,
        "selected_map_theme": selected_theme,
        "selected_waste_category": _selected_waste_category(
            selected_map_set, selected_theme, themes_by_map_set
        ),
    }


def build_conflict_maps_context(reverse_func):
    """Return context listing every map page whose config opts into the
    maintainer conflict-overlay aid (``conflictUrl`` in its stored config).

    Each entry carries the page's reverse URL, title, and the label of its
    map set so the data-conflicts overview can render a plain link list
    grouped by region.  Pages without a selector set (generic/legacy routes)
    are skipped.
    """
    conflict_maps = []
    map_configs = dict(MAP_CONFIGS.items())
    for page in MAP_PAGES:
        map_set = page["selector_set"]
        if not map_set:
            continue
        config = map_configs.get(page["config_key"], {})
        if not config.get("conflictUrl"):
            continue
        conflict_maps.append(
            {
                "url": reverse_func(page["name"]),
                "title": page["title"],
                "map_set": map_set,
                "map_set_label": MAP_SET_LABELS.get(map_set, map_set),
                "theme_label": THEME_LABELS.get(page["theme"], page["theme"]),
            }
        )
    conflict_maps.sort(key=lambda item: (item["map_set_label"], item["title"]))
    return {"conflict_maps": conflict_maps}


def _directory_section(theme):
    theme_group = _selection_theme_group(theme)
    return DIRECTORY_THEME_GROUP_SECTIONS.get(theme_group, "systems")


def _map_set_region_group(map_set):
    for group in OVERVIEW_REGION_GROUPS:
        if map_set in group["map_sets"]:
            return group["id"]
    return None


def resolve_overview_region(map_set):
    """Return the overview ``?region=`` tab id that contains ``map_set``.

    Accepts either a region-group id (returned unchanged) or a map-set key
    (resolved to its containing region group). Falls back to the default tab.
    """
    if not map_set:
        return OVERVIEW_DEFAULT_REGION
    for group in OVERVIEW_REGION_GROUPS:
        if group["id"] == map_set:
            return map_set
    return _map_set_region_group(map_set) or OVERVIEW_DEFAULT_REGION


def _directory_region_context(map_set, themes, reverse_func):
    """Group one map set's themes into ordered directory sections."""
    sections_by_key = {}
    for theme in themes:
        theme_value = theme["value"]
        url = (
            _url_with_map_set_scope(theme["url"], map_set)
            if theme.get("generic")
            else theme["url"]
        )
        entry = {
            "title": THEME_LABELS.get(theme_value, theme["label"]),
            "url": url,
            "theme": theme_value,
            "waste_category": theme["waste_category"],
        }
        sections_by_key.setdefault(_directory_section(theme_value), []).append(entry)
    sections = [
        {
            "key": key,
            "label": DIRECTORY_SECTION_LABELS[key],
            "icon": DIRECTORY_SECTION_ICONS[key],
            "maps": sections_by_key[key],
        }
        for key in DIRECTORY_SECTION_ORDER
        if key in sections_by_key
    ]
    scope = MAP_SET_REGION_SCOPES.get(map_set, {})
    return {
        "value": map_set,
        "label": MAP_SET_LABELS.get(map_set, map_set),
        "country": scope.get("country", ""),
        "nuts_prefix": scope.get("nuts_prefix", ""),
        "nuts_level": scope.get("nuts_level", ""),
        "sections": sections,
        "map_count": sum(len(section["maps"]) for section in sections),
    }


@lru_cache(maxsize=32)
def _overview_directory_base(reverse_func, urlconf):
    """Resolved directory groups shared across calls (see ``_map_selection_base``)."""
    _map_sets, themes_by_map_set = _map_selection_base(reverse_func, urlconf)

    groups = []
    for group in OVERVIEW_REGION_GROUPS:
        group_context = {
            "id": group["id"],
            "label": group["label"],
            "regions": [
                _directory_region_context(
                    map_set, themes_by_map_set.get(map_set, []), reverse_func
                )
                for map_set in group["map_sets"]
            ],
            "europe_maps": [],
        }
        if group["id"] == "europe":
            group_context["europe_maps"] = [
                {
                    "title": entry["title"],
                    "url": reverse_func(entry["route_name"]),
                    "category": entry.get("category", ""),
                }
                for entry in OVERVIEW_EUROPE_MAPS
            ]
        groups.append(group_context)
    return groups


def build_overview_directory_context(reverse_func, selected_region=None):
    """Build the registry-driven overview directory grouped by region tab.

    The directory is generated entirely from ``MAP_PAGES`` (via
    ``build_map_selection_context``) so it can never drift from the routed map
    pages. Each region tab lists its map sets, and each map set's themes are
    grouped into ordered sections using the full ``THEME_LABELS``.
    """
    return {
        "directory_region_groups": deepcopy(
            _overview_directory_base(reverse_func, _resolved_urlconf())
        ),
        "atlas_urlconf": _resolved_urlconf(),
        "directory_waste_categories": MAP_SELECTION_WASTE_CATEGORIES,
        "directory_selected_region": resolve_overview_region(selected_region),
    }
