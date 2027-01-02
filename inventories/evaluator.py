"""Declarative evaluation of inventory streams.

A stream describes the arising of one material in a catchment as plain data:

    amount = base quantity x factor_1 x factor_2 x ...
           -> optionally distributed over time steps
           -> optionally split into components

The base quantity is measured from a geodataset inside the catchment (feature
count, clipped polygon area, sum of a numeric column) or entered directly.
Base and factors are named terms with a value, an optional standard deviation
and a unit. Factors may be entered manually, taken from the factor library,
read from material properties or compositions, read from a per-feature column,
or looked up in a lookup table (optionally with time and component dimensions).
"""

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ImproperlyConfigured
from django.db import models

from distributions.plots import Distribution
from maps.runtime_adapters import get_dataset_runtime_adapter
from utils.properties.units import get_unit_registry

from .algorithms import PRODUCTION_DEVIATION_NAME, InventoryAlgorithms


class BaseKind(models.TextChoices):
    FEATURE_COUNT = "feature_count", "Number of features"
    AREA = "area", "Polygon area"
    COLUMN_SUM = "column_sum", "Sum of a numeric column"
    DIRECT = "direct", "Directly entered amount"


class MassBasis(models.TextChoices):
    UNSPECIFIED = "unspecified", "Unspecified"
    FRESH = "fresh", "Fresh matter"
    DRY = "dry", "Dry matter"


class FactorOrigin(models.TextChoices):
    MANUAL = "manual", "Entered by user"
    LIBRARY = "library", "Factor library"
    MATERIAL_PROPERTY = "material_property", "Material property"
    COMPONENT_MEASUREMENT = "component_measurement", "Material composition"
    FEATURE_COLUMN = "feature_column", "Feature column"
    LOOKUP_TABLE = "lookup_table", "Lookup table"


DATASET_BASE_KINDS = frozenset(
    (BaseKind.FEATURE_COUNT, BaseKind.AREA, BaseKind.COLUMN_SUM)
)

# The base quantity each legacy generic function measures.
LEGACY_FUNCTION_BASE_KINDS = {
    "count_based_production": BaseKind.FEATURE_COUNT,
    "area_based_production": BaseKind.AREA,
}


def available_base_kinds(geodataset):
    """Base quantities that can be measured from ``geodataset``.

    The geometry decides between counting and area; a column sum needs a
    numeric attribute column. A dataset whose features cannot be read offers
    none.
    """
    try:
        get_dataset_runtime_adapter(geodataset)
    except ImproperlyConfigured:
        return []
    kinds = [
        LEGACY_FUNCTION_BASE_KINDS[function_name]
        for function_name in InventoryAlgorithms.generic_functions(geodataset)
    ]
    try:
        has_numeric_column = bool(InventoryAlgorithms.numeric_columns(geodataset))
    except Exception:
        has_numeric_column = False
    if has_numeric_column:
        kinds.append(BaseKind.COLUMN_SUM)
    return kinds


FILTER_OPERATORS = {
    "eq": "is",
    "ne": "is not",
    "in": "is one of",
    "gte": "is at least",
    "lte": "is at most",
}


@dataclass(frozen=True)
class Term:
    """A named scalar quantity of the chain."""

    symbol: str
    value: float
    standard_deviation: float | None = None
    unit: str = ""


@dataclass(frozen=True)
class ColumnFactor:
    """A per-feature numeric column factor read from the stream's dataset."""

    symbol: str
    column: str
    unit: str = ""


@dataclass(frozen=True)
class LookupEntrySpec:
    """One row of a lookup table."""

    key: tuple
    value: float
    standard_deviation: float | None = None
    timestep: object = None
    component: object = None


@dataclass(frozen=True)
class LookupFactor:
    """A per-feature attribute lookup factor, optionally with time/components."""

    symbol: str
    key_columns: tuple
    entries: tuple
    unit: str = ""
    temporal_distribution: object = None
    default_value: float | None = None
    default_standard_deviation: float | None = None


@dataclass(frozen=True)
class TemporalShareSpec:
    timestep: object
    share: float
    standard_deviation: float | None = None


@dataclass(frozen=True)
class TemporalProfileSpec:
    distribution: object
    shares: tuple


@dataclass(frozen=True)
class CompositionMeasurementSpec:
    component: object
    fraction: float
    timestep: object = None
    distribution_id: int | None = None
    distribution_name: str = ""


@dataclass(frozen=True)
class CompositionSpec:
    measurements: tuple


@dataclass(frozen=True)
class Condition:
    """Restricts the features of a dataset by one attribute column."""

    column: str
    operator: str
    value: str


@dataclass(frozen=True)
class FeatureRow:
    geom: object
    area_m2: float | None = None
    attributes: dict | None = None


@dataclass(frozen=True)
class StreamSpec:
    base_kind: str
    geodataset: object = None
    base_column: str = ""
    base_unit: str = ""
    base: Term | None = None
    filters: tuple = ()
    factors: tuple = ()
    column_factors: tuple = ()
    lookup_factors: tuple = ()
    temporal_profile: TemporalProfileSpec | None = None
    composition: CompositionSpec | None = None
    material: object = None
    # A case study can provide measurements from a custom source. The loader
    # is responsible for applying the catchment and any stream filters.
    row_source: Callable[[object, tuple], Iterable[FeatureRow]] | None = None


def chain_base_unit(base_kind, base_unit=""):
    """Unit in which the base quantity enters the chain."""
    if base_kind == BaseKind.AREA:
        return "meter ** 2"
    if base_kind in (BaseKind.COLUMN_SUM, BaseKind.DIRECT):
        return base_unit or ""
    return ""


def validate_amount_unit(base_unit, factor_units):
    """Reject a chain that does not give a mass per time.

    Amounts of several inventories are added up, so each has to be a mass
    flow; it is reported in ``Mg/a``.
    """
    registry = get_unit_registry()
    if registry is None:
        return
    quantity = registry.Quantity(1.0)
    for unit in (base_unit, *factor_units):
        if not unit:
            continue
        try:
            quantity = quantity * registry.Quantity(1.0, unit)
        except Exception:
            raise ImproperlyConfigured(f"Unknown unit '{unit}'.") from None
    if quantity.check("[mass] / [time]"):
        return
    if quantity.dimensionless:
        given = "an amount without a unit"
    else:
        given = f"an amount in '{quantity.units:~}'"
    raise ImproperlyConfigured(
        f"The base quantity and its factors give {given}. An inventory needs "
        f"a mass per year, for example a factor in 'kg / year'."
    )


def validate_units(spec):
    """Check that the chain of ``spec`` gives a mass per time."""
    factor_units = [
        *(term.unit for term in spec.factors),
        *(cf.unit for cf in spec.column_factors),
        *(lf.unit for lf in spec.lookup_factors),
    ]
    validate_amount_unit(
        chain_base_unit(
            spec.base_kind, spec.base.unit if spec.base else spec.base_unit
        ),
        factor_units,
    )


def evaluate(spec, catchment_geom):
    """Evaluate ``spec`` inside ``catchment_geom`` (EPSG:4326).

    Returns the result structure consumed by ``Layer.objects.create_or_replace``.
    """
    try:
        base_kind = BaseKind(spec.base_kind)
        measure = _BASE_MEASURES[base_kind]
    except (KeyError, ValueError):
        raise ImproperlyConfigured(
            f"Unknown base quantity '{spec.base_kind}'."
        ) from None
    if (
        base_kind in DATASET_BASE_KINDS
        and spec.geodataset is None
        and spec.row_source is None
    ):
        raise ImproperlyConfigured("This base quantity requires a geodataset.")
    per_feature = spec.column_factors or spec.lookup_factors or spec.row_source
    if base_kind == BaseKind.DIRECT and per_feature:
        raise ImproperlyConfigured(
            "Feature column and lookup table factors require a geodataset base."
        )
    temporal_lookups = [lf for lf in spec.lookup_factors if _is_temporal_lookup(lf)]
    if len(temporal_lookups) > 1:
        raise ImproperlyConfigured(
            "At most one lookup table with time steps can be used per stream."
        )
    for condition in spec.filters:
        if condition.operator not in FILTER_OPERATORS:
            raise ImproperlyConfigured(
                f"Unknown filter operator '{condition.operator}'."
            )
    if per_feature:
        result = _evaluate_per_feature(spec, catchment_geom)
    else:
        result = measure(spec, catchment_geom)
    _apply_temporal_and_composition(spec, result)
    return result


def _is_temporal_lookup(lookup_factor):
    return lookup_factor.temporal_distribution is not None or any(
        entry.timestep is not None or entry.component is not None
        for entry in lookup_factor.entries
    )


def _is_numeric_value(value):
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _normalize_lookup_value(value):
    """Normalize a feature attribute or JSON lookup key value for exact matching."""
    if value is None:
        return None
    if isinstance(value, bool):
        return ("bool", value)
    if _is_numeric_value(value):
        return ("num", float(value))
    text = str(value).strip()
    lowered = text.lower()
    if lowered == "true":
        return ("bool", True)
    if lowered == "false":
        return ("bool", False)
    return ("str", text)


def _numeric_lookup_value(value):
    """Normalize a value, also parsing finite numeric strings for numeric columns."""
    norm = _normalize_lookup_value(value)
    if norm is not None and norm[0] == "str":
        try:
            num = float(norm[1])
            if math.isfinite(num):
                return ("num", num)
        except ValueError:
            pass
    return norm


def _index_lookup_entries(lookup_factor):
    exact_index = {}
    parsed_entries = []
    for entry in lookup_factor.entries:
        exact_key = tuple(_normalize_lookup_value(v) for v in entry.key)
        numeric_key = tuple(_numeric_lookup_value(v) for v in entry.key)
        exact_index.setdefault(exact_key, []).append(entry)
        parsed_entries.append((exact_key, numeric_key, entry))
    return exact_index, parsed_entries


def _match_lookup_entries(index_pair, attrs, key_columns):
    exact_index, parsed_entries = index_pair
    raw_values = [attrs.get(c) for c in key_columns]
    exact_key = tuple(_normalize_lookup_value(v) for v in raw_values)
    matched = exact_index.get(exact_key)
    if matched is not None:
        return matched
    is_num = [_is_numeric_value(v) for v in raw_values]
    if not any(is_num):
        return []
    return [
        entry
        for entry_exact, entry_num, entry in parsed_entries
        if all(
            (entry_num[i] if is_num[i] else entry_exact[i]) == exact_key[i]
            for i in range(len(exact_key))
        )
    ]


def _chain(spec):
    return [
        {
            "name": term.symbol,
            "value": float(term.value),
            "standard_deviation": abs(float(term.standard_deviation))
            if term.standard_deviation
            else None,
            "unit": term.unit or "",
        }
        for term in spec.factors
    ]


def _total(value, unit):
    return {"kind": "total", "name": "Total production", "value": value, "unit": unit}


def _append_deviation(result, deviation, unit):
    if deviation is not None:
        result["aggregated_values"].append(
            {"name": PRODUCTION_DEVIATION_NAME, "value": deviation, "unit": unit}
        )


def _evaluate_per_feature(spec, catchment_geom):
    """Evaluate a dataset-backed stream that has per-feature column or lookup factors."""
    base_kind = BaseKind(spec.base_kind)
    if base_kind == BaseKind.COLUMN_SUM and not spec.base_column:
        raise ImproperlyConfigured("A column is required to sum feature values.")

    needed_columns = []
    if base_kind == BaseKind.COLUMN_SUM:
        needed_columns.append(spec.base_column)
    for cf in spec.column_factors:
        needed_columns.append(cf.column)
    for lf in spec.lookup_factors:
        needed_columns.extend(lf.key_columns)

    if spec.row_source is not None:
        rows = spec.row_source(catchment_geom, spec.filters)
    else:
        rows = (
            FeatureRow(*row)
            for row in InventoryAlgorithms._intersecting_feature_rows(
                spec.geodataset,
                catchment_geom,
                spec.filters,
                columns=needed_columns,
                clip_area=(base_kind == BaseKind.AREA),
            )
        )

    scalar_factors = _chain(spec)
    scalar_factors_no_std = [{**f, "standard_deviation": None} for f in scalar_factors]
    shared_rel_variance = 0.0
    shared_has_deviation = False
    for f in scalar_factors:
        if f["standard_deviation"] is not None:
            shared_has_deviation = True
            if f["value"]:
                shared_rel_variance += (f["standard_deviation"] / f["value"]) ** 2
    base_unit = chain_base_unit(base_kind, spec.base_unit)
    unit_sample_factors = [
        *scalar_factors,
        *(
            {
                "name": cf.symbol,
                "value": 1.0,
                "standard_deviation": None,
                "unit": cf.unit or "",
            }
            for cf in spec.column_factors
        ),
        *(
            {
                "name": lf.symbol,
                "value": 1.0,
                "standard_deviation": None,
                "unit": lf.unit or "",
            }
            for lf in spec.lookup_factors
        ),
    ]
    _, unit = InventoryAlgorithms._production(0.0, base_unit, unit_sample_factors)

    scalar_lookups = [lf for lf in spec.lookup_factors if not _is_temporal_lookup(lf)]
    temporal_lookups = [lf for lf in spec.lookup_factors if _is_temporal_lookup(lf)]
    temporal_lookup = temporal_lookups[0] if temporal_lookups else None

    scalar_lookup_indices = [(lf, _index_lookup_entries(lf)) for lf in scalar_lookups]
    temporal_lookup_index = (
        _index_lookup_entries(temporal_lookup) if temporal_lookup else None
    )

    distribution = None
    if (
        temporal_lookup is not None
        and temporal_lookup.temporal_distribution is not None
    ):
        has_components = any(e.component is not None for e in temporal_lookup.entries)
        dist_name = (
            "Seasonal production per component"
            if has_components
            else "Seasonal production"
        )
        distribution = Distribution(
            temporal_lookup.temporal_distribution, name=dist_name
        )

    total_production = 0.0
    total_variance = 0.0
    has_deviation = False
    total_base_raw = 0.0
    features = []
    count = 0

    for row in rows:
        count += 1
        attrs = row.attributes or {}
        if base_kind == BaseKind.FEATURE_COUNT:
            feature_base = 1.0
        elif base_kind == BaseKind.AREA:
            feature_base = float(row.area_m2 or 0.0)
        else:
            raw_val = attrs.get(spec.base_column)
            try:
                feature_base = float(raw_val or 0.0)
            except (TypeError, ValueError):
                raise ImproperlyConfigured(
                    f"Column '{spec.base_column}' is not numeric."
                ) from None
        total_base_raw += feature_base

        per_feature_factors = list(scalar_factors)
        per_feature_indep_factors = list(scalar_factors_no_std)
        for cf in spec.column_factors:
            raw_col = attrs.get(cf.column)
            try:
                col_val = float(raw_col or 0.0)
            except (TypeError, ValueError):
                raise ImproperlyConfigured(
                    f"Column '{cf.column}' is not numeric."
                ) from None
            col_factor = {
                "name": cf.symbol,
                "value": col_val,
                "standard_deviation": None,
                "unit": cf.unit or "",
            }
            per_feature_factors.append(col_factor)
            per_feature_indep_factors.append(col_factor)

        for lf, idx in scalar_lookup_indices:
            matched = _match_lookup_entries(idx, attrs, lf.key_columns)
            if matched:
                entry = matched[0]
                val = float(entry.value)
                std = (
                    abs(float(entry.standard_deviation))
                    if entry.standard_deviation
                    else None
                )
            elif lf.default_value is not None:
                val = float(lf.default_value)
                std = (
                    abs(float(lf.default_standard_deviation))
                    if lf.default_standard_deviation
                    else None
                )
            else:
                val = 0.0
                std = None
            lookup_term = {
                "name": lf.symbol,
                "value": val,
                "standard_deviation": std,
                "unit": lf.unit or "",
            }
            per_feature_factors.append(lookup_term)
            per_feature_indep_factors.append(lookup_term)

        if temporal_lookup is not None:
            matched_entries = _match_lookup_entries(
                temporal_lookup_index, attrs, temporal_lookup.key_columns
            )
            if not matched_entries and temporal_lookup.default_value is not None:
                matched_entries = [
                    LookupEntrySpec(
                        key=tuple(attrs.get(c) for c in temporal_lookup.key_columns),
                        value=temporal_lookup.default_value,
                        standard_deviation=temporal_lookup.default_standard_deviation,
                    )
                ]
            feature_prod = 0.0
            feature_var = 0.0
            feature_indep_var = 0.0
            feature_has_dev = False
            feature_has_indep_dev = False
            for entry in matched_entries:
                entry_term = {
                    "name": temporal_lookup.symbol,
                    "value": float(entry.value),
                    "standard_deviation": abs(float(entry.standard_deviation))
                    if entry.standard_deviation
                    else None,
                    "unit": temporal_lookup.unit or "",
                }
                entry_factors = [*per_feature_factors, entry_term]
                entry_indep_factors = [*per_feature_indep_factors, entry_term]
                entry_prod, _ = InventoryAlgorithms._production(
                    feature_base, base_unit, entry_factors
                )
                entry_dev = InventoryAlgorithms._production_deviation(
                    feature_base, base_unit, entry_factors
                )
                entry_indep_dev = InventoryAlgorithms._production_deviation(
                    feature_base, base_unit, entry_indep_factors
                )
                feature_prod += entry_prod
                if entry_dev is not None:
                    feature_has_dev = True
                    feature_var += entry_dev**2
                if entry_indep_dev is not None:
                    feature_has_indep_dev = True
                    feature_indep_var += entry_indep_dev**2
                if distribution is not None and entry.timestep is not None:
                    distribution.add_share(entry.timestep, entry.component, entry_prod)
            feature_dev = feature_var**0.5 if feature_has_dev else None
            feature_indep_dev = (
                feature_indep_var**0.5 if feature_has_indep_dev else None
            )
        else:
            feature_prod, _ = InventoryAlgorithms._production(
                feature_base, base_unit, per_feature_factors
            )
            feature_dev = InventoryAlgorithms._production_deviation(
                feature_base, base_unit, per_feature_factors
            )
            feature_indep_dev = InventoryAlgorithms._production_deviation(
                feature_base, base_unit, per_feature_indep_factors
            )

        total_production += feature_prod
        if feature_indep_dev is not None:
            has_deviation = True
            total_variance += feature_indep_dev**2

        if row.geom is None:
            continue
        feature = {"geom": row.geom, "production": feature_prod}
        if base_kind == BaseKind.AREA:
            feature["area_ha"] = feature_base / 10000
        elif base_kind == BaseKind.COLUMN_SUM:
            feature["value"] = feature_base
        if feature_dev is not None:
            feature["production_standard_deviation"] = feature_dev
        features.append(feature)

    aggregated_values = []
    if base_kind == BaseKind.FEATURE_COUNT:
        aggregated_values.append({"name": "Count", "value": count, "unit": ""})
        geom_type = "Point"
    elif base_kind == BaseKind.AREA:
        registry = get_unit_registry()
        total_area_ha = (
            registry.Quantity(total_base_raw, "meter ** 2").to("hectare").magnitude
            if registry is not None
            else total_base_raw / 10000
        )
        aggregated_values.append(
            {"name": "Total area", "value": total_area_ha, "unit": "ha"}
        )
        geom_type = "MultiPolygon"
    else:
        aggregated_values.append(
            {"name": "Sum", "value": total_base_raw, "unit": spec.base_unit or ""}
        )
        geom_type = (
            _GEOMETRY_TYPES.get(
                InventoryAlgorithms.geometry_family(spec.geodataset), "Point"
            )
            if spec.row_source is None
            else None
        )

    aggregated_values.append(_total(total_production, unit))
    result = {
        "aggregated_values": aggregated_values,
        "aggregated_distributions": [distribution.serialize()] if distribution else [],
        "features": features,
        "geom_type": geom_type,
    }
    if has_deviation or shared_has_deviation:
        correlated_variance = (total_production**2) * shared_rel_variance
        _append_deviation(result, (total_variance + correlated_variance) ** 0.5, unit)
    return result


def _apply_temporal_and_composition(spec, result):
    """Apply stream-level temporal profile and/or composition splitting."""
    if spec.temporal_profile is None and spec.composition is None:
        return

    total_entry = next(
        (v for v in result["aggregated_values"] if v.get("kind") == "total"),
        None,
    )
    if total_entry is None:
        return
    total_production = float(total_entry["value"])
    unit = total_entry["unit"]

    if spec.temporal_profile is not None and not result["aggregated_distributions"]:
        profile = spec.temporal_profile
        temporal_dist = profile.distribution
        share_by_ts = {s.timestep.id: float(s.share) for s in profile.shares}

        if spec.composition is not None:
            distribution = Distribution(
                temporal_dist, name="Seasonal production per component"
            )
            seasonal = [
                m
                for m in spec.composition.measurements
                if m.distribution_id == temporal_dist.id and m.timestep is not None
            ]
            if seasonal:
                for m in seasonal:
                    amount_share = share_by_ts.get(m.timestep.id)
                    if amount_share is None:
                        continue
                    distribution.add_share(
                        m.timestep,
                        m.component,
                        float(m.fraction) * amount_share * total_production,
                    )
            else:
                average = [
                    m
                    for m in spec.composition.measurements
                    if m.distribution_name == "Average" or m.timestep is None
                ]
                if not average:
                    average = list(spec.composition.measurements)
                for share_spec in profile.shares:
                    for m in average:
                        distribution.add_share(
                            share_spec.timestep,
                            m.component,
                            float(m.fraction)
                            * float(share_spec.share)
                            * total_production,
                        )
            result["aggregated_distributions"].append(distribution.serialize())
        else:
            distribution = Distribution(temporal_dist, name="Seasonal production")
            for share_spec in profile.shares:
                distribution.add_share(
                    share_spec.timestep,
                    None,
                    float(share_spec.share) * total_production,
                )
            result["aggregated_distributions"].append(distribution.serialize())
    elif spec.composition is not None and spec.composition.measurements:
        # No temporal profile: add component totals to aggregated_values.
        average = [
            m
            for m in spec.composition.measurements
            if m.distribution_name == "Average" or m.timestep is None
        ]
        if not average:
            average = list(spec.composition.measurements)
        for m in average:
            result["aggregated_values"].append(
                {
                    "name": m.component.name,
                    "component": m.component.pk,
                    "value": float(m.fraction) * total_production,
                    "unit": unit,
                }
            )


def _feature_count(spec, catchment_geom):
    """amount = (features intersecting the catchment) x product(factors)"""
    factors = _chain(spec)
    geometries = InventoryAlgorithms._intersecting_geometries(
        spec.geodataset, catchment_geom, spec.filters
    )
    count = float(len(geometries))
    per_feature, _ = InventoryAlgorithms._production(1.0, "", factors)
    total, unit = InventoryAlgorithms._production(count, "", factors)
    per_feature_deviation = InventoryAlgorithms._production_deviation(1.0, "", factors)
    result = {
        "aggregated_values": [
            {"name": "Count", "value": len(geometries), "unit": ""},
            _total(total, unit),
        ],
        "aggregated_distributions": [],
        "features": [{"geom": geom, "production": per_feature} for geom in geometries],
        "geom_type": "Point",
    }
    total_deviation = InventoryAlgorithms._production_deviation(count, "", factors)
    _append_deviation(result, total_deviation, unit)
    if total_deviation is not None:
        for feature in result["features"]:
            feature["production_standard_deviation"] = per_feature_deviation
    return result


def _area(spec, catchment_geom):
    """amount = (polygon area clipped to the catchment) x product(factors)"""
    factors = _chain(spec)
    clipped = InventoryAlgorithms._clipped_areas(
        spec.geodataset, catchment_geom, spec.filters
    )
    registry = get_unit_registry()
    total_area_m2 = sum(area for _, area in clipped)
    total_area_ha = (
        registry.Quantity(total_area_m2, "meter ** 2").to("hectare").magnitude
        if registry is not None
        else total_area_m2 / 10000
    )
    result = {
        "aggregated_values": [
            {"name": "Total area", "value": total_area_ha, "unit": "ha"},
        ],
        "aggregated_distributions": [],
        "features": [],
        "geom_type": "MultiPolygon",
    }
    # The unit is derived from the chain even for an empty layer, so it
    # matches populated layers of the same chain.
    _, unit = InventoryAlgorithms._production(0.0, "meter ** 2", factors)
    total = 0.0
    for geom, area in clipped:
        production, _unit = InventoryAlgorithms._production(area, "meter ** 2", factors)
        total += production
        feature = {"geom": geom, "area_ha": area / 10000, "production": production}
        deviation = InventoryAlgorithms._production_deviation(
            area, "meter ** 2", factors
        )
        if deviation is not None:
            feature["production_standard_deviation"] = deviation
        result["features"].append(feature)
    result["aggregated_values"].append(_total(total, unit))
    _append_deviation(
        result,
        InventoryAlgorithms._production_deviation(total_area_m2, "meter ** 2", factors),
        unit,
    )
    return result


def _column_sum(spec, catchment_geom):
    """amount = (sum of a column over features in the catchment) x product(factors)

    A feature that intersects the catchment contributes its whole value.
    """
    if not spec.base_column:
        raise ImproperlyConfigured("A column is required to sum feature values.")
    factors = _chain(spec)
    valued = InventoryAlgorithms._intersecting_values(
        spec.geodataset, catchment_geom, spec.base_column, spec.filters
    )
    base_unit = spec.base_unit or ""
    total_value = sum(value for _, value in valued)
    total, unit = InventoryAlgorithms._production(total_value, base_unit, factors)
    result = {
        "aggregated_values": [
            {"name": "Sum", "value": total_value, "unit": base_unit},
            _total(total, unit),
        ],
        "aggregated_distributions": [],
        "features": [],
        "geom_type": _GEOMETRY_TYPES.get(
            InventoryAlgorithms.geometry_family(spec.geodataset), "Point"
        ),
    }
    for geom, value in valued:
        production, _unit = InventoryAlgorithms._production(value, base_unit, factors)
        feature = {"geom": geom, "value": value, "production": production}
        deviation = InventoryAlgorithms._production_deviation(value, base_unit, factors)
        if deviation is not None:
            feature["production_standard_deviation"] = deviation
        result["features"].append(feature)
    _append_deviation(
        result,
        InventoryAlgorithms._production_deviation(total_value, base_unit, factors),
        unit,
    )
    return result


def _direct(spec, catchment_geom):
    """amount = entered amount x product(factors), located on the catchment."""
    if spec.base is None:
        raise ImproperlyConfigured("A directly entered amount is required.")
    base = spec.base
    factors = _chain(spec)
    total, unit = InventoryAlgorithms._production(base.value, base.unit, factors)
    deviation = InventoryAlgorithms._production_deviation(
        base.value, base.unit, factors, base.standard_deviation
    )
    feature = {"geom": catchment_geom, "production": total}
    if deviation is not None:
        feature["production_standard_deviation"] = deviation
    result = {
        "aggregated_values": [
            _total(total, unit),
        ],
        "aggregated_distributions": [],
        "features": [feature],
        "geom_type": catchment_geom.geom_type,
    }
    _append_deviation(result, deviation, unit)
    return result


_GEOMETRY_TYPES = {
    "point": "Point",
    "polygon": "MultiPolygon",
    "line": "MultiLineString",
}

_BASE_MEASURES = {
    BaseKind.FEATURE_COUNT: _feature_count,
    BaseKind.AREA: _area,
    BaseKind.COLUMN_SUM: _column_sum,
    BaseKind.DIRECT: _direct,
}
