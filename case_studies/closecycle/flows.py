"""Adapt Sötåsen inventory results to the Geo Sankey v1 document."""

from math import isfinite

from django.contrib.gis.geos import Polygon
from django.templatetags.static import static

from inventories.models import ScenarioStatus
from layer_manager.models import Layer
from sources.sotasen.inventory.algorithms import (
    AREA_SRID,
    GRASS_TO_PROTEIN_FUNCTION,
    SOURCE_MODULE_PATH,
)


def grass_flow_layers(visible_scenarios):
    """Only live, spatial grass results with an explicit showcase destination."""
    return Layer.objects.filter(
        scenario__in=visible_scenarios,
        scenario__scenariostatus__status=ScenarioStatus.Status.FINISHED,
        scenario__showcase__geom__isnull=False,
        algorithm__source_module=SOURCE_MODULE_PATH,
        algorithm__function_name=GRASS_TO_PROTEIN_FUNCTION,
        geom_type__in=("Polygon", "MultiPolygon"),
        layer_fields__field_name="dry_matter_mg_a",
    ).order_by("pk")


def _parcel_parts(feature):
    # A catchment can clip one parcel into disjoint pieces. Geo Sankey v1
    # takes one polygon per node, so apportion the yield by equal-area share.
    geom = feature.geom
    parcel = f"P{feature.pk}"
    if isinstance(geom, Polygon) or len(geom) == 1:
        polygon = geom if isinstance(geom, Polygon) else geom[0]
        yield parcel, polygon, feature.dry_matter_mg_a
        return
    projected = geom.transform(AREA_SRID, clone=True)
    for i, part in enumerate(geom, start=1):
        share = projected[i - 1].area / projected.area
        yield f"{parcel}.{i}", part, feature.dry_matter_mg_a * share


def grass_flow_network(showcase, layer):
    destination = {
        "id": f"showcase-{showcase.pk}",
        "name": showcase.code or "Showcase",
        "geometry": {"type": "Point", "coordinates": showcase.geom.coords},
    }
    nodes = [destination]
    links = []
    features = layer.get_feature_collection().objects.order_by("pk")
    for feature in features:
        value = feature.dry_matter_mg_a
        if not value or value <= 0 or not isfinite(value):
            continue
        if feature.geom.empty or not feature.geom.valid:
            continue
        for name, polygon, amount in _parcel_parts(feature):
            nodes.append(
                {
                    "id": name,
                    "name": name,
                    "geometry": {"type": "Polygon", "coordinates": polygon.coords},
                }
            )
            links.append({"source": name, "target": destination["id"], "value": amount})
    if not links:
        return None
    return {
        "schemaVersion": "1.0",
        "title": f"Grassland supply to {destination['name']}",
        "unit": "Mg DM/a",
        "nodes": nodes,
        "links": links,
    }


def sotasen_map_options():
    return {
        "showHeader": False,
        "bearing": 62,
        "basemap": {
            "image": static("closecycle/sotasen.webp"),
            "bounds": [14.025, 58.627, 14.238, 58.739],
            "attribution": "© OpenStreetMap contributors",
            "attributionUrl": "https://www.openstreetmap.org/copyright",
            "places": [
                ["Töreboda", 14.124, 58.7081, "city"],
                ["Göta kanal", 14.105, 58.665, "river"],
                ["Lövåsen", 14.0882, 58.6831],
                ["Habo", 14.1709, 58.7075],
                ["Harstensmossen", 14.1639, 58.6594],
                ["Björkäng", 14.1002, 58.7109],
            ],
        },
    }
