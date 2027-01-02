"""
Inventory algorithms for the Sötåsen case study.

The grass-to-protein demo inventory queries a local-relation GeoDataset of
agricultural land use parcels at the Sötåsen research farm (Töreboda, Sweden),
selects the grassland polygons and estimates annual biomass and recovered
protein from selectable parameters.

Parameter semantics (these are labelled the same way in the database objects
created by ``setup_sotasen_demo_inventory``):

- ``dry_matter_yield`` [t DM/ha/a]: default 9.0 is a demo assumption, not a
  measured value.
- ``crude_protein_fraction`` [kg CP / kg DM]: default 0.20 is a demo
  assumption, not a measured value.
- ``protein_recovery_fraction`` [-]: 0.04 and 0.20 are the endpoints of the
  recovery range observed in the project; 0.12 is a midpoint demo assumption
  (not a measured mean); 0.42 is a literature benchmark reported in
  Thomas 2025, "Biorefinery Modules (Swedish showcase)".

Each parameter may be passed either as a plain number or, as done by the
scenario evaluation pipeline, as a ``{"value": ..., "standard_deviation": ...}``
mapping keyed by the parameter's ``short_name``.
"""

import json
from collections.abc import Mapping
from dataclasses import replace
from functools import cache

from django.contrib.gis.geos import (
    GeometryCollection,
    GEOSGeometry,
    MultiPolygon,
    Polygon,
)
from django.core.exceptions import ImproperlyConfigured

from inventories import evaluator
from inventories.algorithms import InventoryAlgorithmsBase
from inventories.models import ScenarioInventoryConfiguration
from maps.models import Catchment, GeoDataset
from maps.runtime_adapters import get_dataset_runtime_adapter

SOURCE_MODULE_PATH = "sources.sotasen.inventory.algorithms"
GRASS_TO_PROTEIN_FUNCTION = "sotasen_grass_to_protein"

LAND_USE_FIELD = "land_use"
AREA_FIELD = "area_ha"
GRASSLAND_LAND_USE = "Grassland"
AREA_SRID = 6933

DEFAULT_DRY_MATTER_YIELD = 9.0
DEFAULT_CRUDE_PROTEIN_FRACTION = 0.20
DEFAULT_PROTEIN_RECOVERY_FRACTION = 0.12


class InventoryAlgorithms(InventoryAlgorithmsBase):
    @classmethod
    def sotasen_grass_to_protein(cls, **kwargs):
        """
        Aggregate grassland area at Sötåsen and estimate annual dry matter and
        recovered protein production.

        Required keyword arguments (supplied by the scenario execution plan):
        ``catchment_id``, ``scenario_id`` and ``feedstock_id``. The land use
        GeoDataset is resolved from the scenario's inventory configuration; it
        can be overridden for tests with ``geodataset_id``.
        """
        geodataset = cls._resolve_geodataset(kwargs)
        adapter = get_dataset_runtime_adapter(geodataset)
        if not callable(getattr(adapter, "get_geojson_feature_collection", None)):
            raise ImproperlyConfigured(
                f"GeoDataset {geodataset.pk} is not backed by a local relation "
                "and cannot be used by the Sötåsen grass-to-protein inventory."
            )

        dry_matter_yield = cls._parameter_value(
            kwargs, "dry_matter_yield", DEFAULT_DRY_MATTER_YIELD
        )
        crude_protein_fraction = cls._parameter_value(
            kwargs, "crude_protein_fraction", DEFAULT_CRUDE_PROTEIN_FRACTION
        )
        protein_recovery_fraction = cls._parameter_value(
            kwargs, "protein_recovery_fraction", DEFAULT_PROTEIN_RECOVERY_FRACTION
        )
        cls._validate_parameters(
            dry_matter_yield, crude_protein_fraction, protein_recovery_fraction
        )

        catchment_geom = None
        catchment_id = kwargs.get("catchment_id")
        if catchment_id is not None:
            catchment = Catchment.objects.select_related("region__borders").get(
                pk=catchment_id
            )
            catchment_geom = catchment.geom
            if catchment_geom is None or catchment_geom.empty:
                raise ValueError("A catchment boundary is required for evaluation.")
            catchment_geom = catchment_geom.transform(4326, clone=True)

        @cache
        def grassland_rows(geometry, filters):
            return _grassland_rows(adapter, geometry, filters)

        factors = (
            evaluator.Term("dry_matter_yield", dry_matter_yield, unit="Mg / ha / year"),
            evaluator.Term("crude_protein_fraction", crude_protein_fraction),
            evaluator.Term("protein_recovery_fraction", protein_recovery_fraction),
        )
        spec = evaluator.StreamSpec(
            base_kind=evaluator.BaseKind.COLUMN_SUM,
            geodataset=geodataset,
            base_column=AREA_FIELD,
            base_unit="ha",
            filters=(evaluator.Condition(LAND_USE_FIELD, "eq", GRASSLAND_LAND_USE),),
            factors=factors[:1],
            row_source=grassland_rows,
        )
        result = evaluator.evaluate(spec, catchment_geom)
        result["mass_basis"] = evaluator.MassBasis.DRY
        crude_protein = evaluator.evaluate(
            replace(spec, factors=factors[:2]), catchment_geom
        )
        recovered_protein = evaluator.evaluate(
            replace(spec, factors=factors), catchment_geom
        )
        area, _ = result["aggregated_values"]
        area["name"] = "Grassland area"
        for name, stream in (
            ("Crude protein in biomass", crude_protein),
            ("Recovered protein", recovered_protein),
        ):
            result["aggregated_values"].append(
                {**stream["aggregated_values"][1], "name": name, "kind": "metric"}
            )
        rows = (
            row
            for row in grassland_rows(catchment_geom, spec.filters)
            if row.geom is not None
        )
        for feature, recovered, row in zip(
            result["features"], recovered_protein["features"], rows, strict=True
        ):
            feature.update(
                land_use=str(row.attributes.get(LAND_USE_FIELD) or ""),
                area_ha=feature.pop("value"),
                dry_matter_mg_a=feature["production"],
                recovered_protein_mg_a=recovered["production"],
            )
        if catchment_geom is None:
            result.pop("geom_type")
        else:
            result["geom_type"] = "MultiPolygon"
        return result

    @classmethod
    def _polygon_parts(cls, geom: GEOSGeometry) -> list[Polygon]:
        if geom.empty:
            return []
        if isinstance(geom, Polygon):
            return [geom]
        if isinstance(geom, (MultiPolygon, GeometryCollection)):
            return [polygon for part in geom for polygon in cls._polygon_parts(part)]
        return []

    @staticmethod
    def _resolve_geodataset(kwargs):
        geodataset_id = kwargs.get("geodataset_id")
        if geodataset_id is not None:
            return GeoDataset.objects.get(id=geodataset_id)
        config_entry = (
            ScenarioInventoryConfiguration.objects.filter(
                scenario_id=kwargs.get("scenario_id"),
                inventory_algorithm__source_module=SOURCE_MODULE_PATH,
                inventory_algorithm__function_name=GRASS_TO_PROTEIN_FUNCTION,
            )
            .select_related("geodataset")
            .first()
        )
        if config_entry is None or config_entry.geodataset_id is None:
            raise ImproperlyConfigured(
                "Cannot resolve the Sötåsen land use GeoDataset: no "
                "'geodataset_id' was passed and the scenario configuration "
                f"does not reference '{GRASS_TO_PROTEIN_FUNCTION}'."
            )
        return config_entry.geodataset

    @staticmethod
    def _parameter_value(kwargs, name, default):
        raw = kwargs.get(name)
        if isinstance(raw, Mapping):
            raw = raw.get("value")
        if raw is None:
            return float(default)
        return float(raw)

    @staticmethod
    def _validate_parameters(
        dry_matter_yield, crude_protein_fraction, protein_recovery_fraction
    ):
        if dry_matter_yield <= 0:
            raise ValueError("dry_matter_yield must be greater than 0.")
        for name, fraction in (
            ("crude_protein_fraction", crude_protein_fraction),
            ("protein_recovery_fraction", protein_recovery_fraction),
        ):
            if not 0 < fraction <= 1:
                raise ValueError(f"{name} must be in the range (0, 1].")


def _grassland_rows(adapter, catchment_geom, filters):
    feature_collection = adapter.get_geojson_feature_collection(
        query_params={condition.column: condition.value for condition in filters}
    )
    rows = []
    for feature in feature_collection.get("features", []):
        properties = feature.get("properties") or {}
        area_raw = properties.get(AREA_FIELD)
        area_ha = float(area_raw) if area_raw is not None else 0.0
        geometry = feature.get("geometry")
        if geometry is None:
            if catchment_geom is None:
                rows.append(evaluator.FeatureRow(None, attributes=properties))
            continue
        geom = GEOSGeometry(
            geometry if isinstance(geometry, str) else json.dumps(geometry),
            srid=4326,
        )
        if catchment_geom is not None:
            polygons = InventoryAlgorithms._polygon_parts(
                geom.intersection(catchment_geom)
            )
            if not polygons:
                continue
            clipped = MultiPolygon(polygons, srid=4326)
            parcel_area = geom.transform(AREA_SRID, clone=True).area
            clipped_area = clipped.transform(AREA_SRID, clone=True).area
            area_ha *= clipped_area / parcel_area
            geom = clipped
        rows.append(
            evaluator.FeatureRow(geom, attributes={**properties, AREA_FIELD: area_ha})
        )
    return rows


__all__ = ["InventoryAlgorithms"]
