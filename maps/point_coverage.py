"""Grid counts and bounded viewport queries for WGS84 point relations."""

import math
import re

from django.conf import settings
from django.core.cache import caches
from django.core.exceptions import BadRequest
from django.db import connection

from .point_import import SCHEMA
from .runtime_adapters import LocalRelationDatasetRuntimeAdapter

MAX_VIEWPORT_POINTS = 5000
OVERVIEW_SCALE = 100  # Hundredths of a degree. Coarser grids are derived in Leaflet.
DETAIL_SCALE = 1000


def is_point_collection(adapter):
    if not isinstance(adapter, LocalRelationDatasetRuntimeAdapter):
        return False
    config = adapter.runtime_configuration
    return (
        config.schema_name == SCHEMA
        and re.fullmatch(r"collection_[0-9a-f]{32}", config.relation_name) is not None
        and config.primary_key_column == "id"
        and config.geometry_column == "geom"
    )


def viewport_bounds(bbox):
    try:
        west, south, east, north = map(float, bbox.split(","))
    except ValueError as exc:
        raise BadRequest("Expected west,south,east,north.") from exc
    if not (
        -180 <= west < east <= 180
        and -90 <= south < north <= 90
        and east - west <= 0.5
        and north - south <= 0.5
    ):
        raise BadRequest("Expected a local WGS84 viewport up to 0.5° on each side.")
    return west, south, east, north


def _viewport_condition(bounds, *, include_east):
    # The GiST operator narrows the search but uses float bounding boxes.
    # Use half-open edges except at the last longitude in WGS84.
    west, south, east, north = bounds
    east_operator = "<=" if include_east else "<"
    return (
        " WHERE geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)"
        f" AND ST_X(geom) >= %s AND ST_X(geom) {east_operator} %s"
        " AND ST_Y(geom) >= %s AND ST_Y(geom) < %s",
        [*bounds, west, east, south, north],
    )


def point_grid(relation, scale, bounds=None, *, by_dataset=False, relation_params=()):
    # Integer indices keep cells aligned across zooms and viewport changes.
    group = ", dataset_id" if by_dataset else ""
    sql = (
        "SELECT floor(ST_X(geom) * %s)::int, floor(ST_Y(geom) * %s)::int, "
        f"count(*){group} FROM {relation}"
    )
    params = [scale, scale, *relation_params]
    if bounds:
        # Count whole cells even where the viewport cuts through one.
        west, south, east, north = bounds
        condition, edges = _viewport_condition(
            (
                math.floor(west * scale) / scale,
                math.floor(south * scale) / scale,
                math.ceil(east * scale) / scale,
                math.ceil(north * scale) / scale,
            ),
            include_east=east == 180,
        )
        sql += condition
        params.extend(edges)
    with connection.cursor() as cursor:
        cursor.execute(sql + f" GROUP BY 1, 2{group}", params)
        return {"scale": scale, "cells": cursor.fetchall()}


def point_coverage(adapter, bbox):
    relation = adapter.relation_identifier
    if bbox is None:
        # Collection names are content hashes. Only counts are shared, and
        # the view checks dataset read access before every cache lookup.
        cache = caches[getattr(settings, "GEOJSON_CACHE", "default")]
        return cache.get_or_set(
            f"point-grid:{OVERVIEW_SCALE}:{adapter.runtime_configuration.relation_name}",
            lambda: point_grid(relation, OVERVIEW_SCALE),
        )

    return point_viewport(relation, viewport_bounds(bbox))


def point_viewport(relation, bounds, *, include_dataset=False, relation_params=()):
    if not relation:
        return {"points": []}
    condition, params = _viewport_condition(bounds, include_east=bounds[2] == 180)
    dataset = ", dataset_id" if include_dataset else ""
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT ST_X(geom), ST_Y(geom), id{dataset} FROM {relation}{condition} LIMIT %s",
            [*relation_params, *params, MAX_VIEWPORT_POINTS + 1],
        )
        points = cursor.fetchall()
    if len(points) > MAX_VIEWPORT_POINTS:
        # Keep even a fully occupied viewport under 70 x 70 cells, allowing
        # for rounding at both edges. A fixed 0.001° grid can exceed 250k.
        west, south, east, north = bounds
        span = max(east - west, north - south)
        scale = next(
            s for s in (DETAIL_SCALE, 500, 250, OVERVIEW_SCALE) if span * s <= 68
        )
        return point_grid(relation, scale, bounds, relation_params=relation_params)
    return {"points": points}
