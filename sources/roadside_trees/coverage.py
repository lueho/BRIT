"""Coverage of independently published roadside-tree inventories."""

import hashlib
import json
import math
import re
from collections import Counter

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import BadRequest
from django.db import connection
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse

from maps.models import GeoDataset, GeoDatasetImportRun
from maps.point_coverage import (
    OVERVIEW_SCALE,
    point_grid,
    point_viewport,
    viewport_bounds,
)
from maps.point_import import SCHEMA
from maps.runtime_adapters import get_dataset_runtime_adapter
from maps.signals import get_geojson_cache
from sources.roadside_trees.coverage_filters import (
    HAMBURG_COLUMNS,
    filter_predicate,
    imported_filter_columns,
)
from sources.roadside_trees.models import HamburgRoadsideTrees
from sources.roadside_trees.serializers import HamburgRoadsideTreeSimpleModelSerializer
from sources.roadside_trees.viewsets import HamburgRoadsideTreeViewSet

HAMBURG = HamburgRoadsideTrees.__name__
HAMBURG_TABLE = connection.ops.quote_name(HamburgRoadsideTrees._meta.db_table)
HAMBURG_LABELS = {
    "art_latein": "Tree type",
    "pflanzjahr": "Planting year",
    "stammumfang": "Stem circumference (cm)",
    "kronendurchmesser": "Crown diameter (m)",
    "address": "Address",
}


def published_inventories():
    # Classify by the frozen import specification, not the editable title.
    # Collections have no import run and would double-count their members.
    imported = Q(
        inventory_slug__startswith="de-roadside-trees-",
        external_snapshot__import_run__status=GeoDatasetImportRun.Status.SUCCEEDED,
        runtime_configuration__backend_type="local_relation",
        runtime_configuration__schema_name=SCHEMA,
        runtime_configuration__relation_name__regex=r"^points_[0-9a-f]{32}$",
        runtime_configuration__primary_key_column="id",
        runtime_configuration__geometry_column="geom",
    )
    legacy = (
        Q(model_name=HAMBURG) | Q(runtime_configuration__runtime_model_name=HAMBURG)
    ) & ~Q(runtime_configuration__backend_type="local_relation")
    datasets = (
        GeoDataset.objects.published()
        .accessible_by_user(AnonymousUser())
        .select_related("runtime_configuration")
        .annotate(
            inventory_slug=F(
                "external_snapshot__import_run__extraction_specification__source__slug"
            ),
            inventory_schema=F(
                "external_snapshot__import_run__extraction_specification__columns"
            ),
        )
        .filter(imported | legacy)
        .exclude(description__icontains="Publication on hold.")
        .order_by("name", "pk")
    )
    inventories = {}
    for dataset in datasets:
        config = dataset.get_runtime_configuration()
        if config and config.backend_type == "local_relation":
            relation = get_dataset_runtime_adapter(dataset).relation_identifier
            dataset.inventory_label = dataset.name.removeprefix("Roadside Trees — ")
        elif dataset.get_runtime_model_name() == HAMBURG:
            relation = HAMBURG_TABLE
            dataset.inventory_label = "Hamburg"
            dataset.filter_columns = HAMBURG_COLUMNS
        else:
            continue
        inventories.setdefault(relation, dataset)

    # The imported Hamburg inventory is a copy of the legacy model table.
    if any(
        d.inventory_slug == "de-roadside-trees-hamburg" for d in inventories.values()
    ):
        inventories.pop(HAMBURG_TABLE, None)
    elif HAMBURG_TABLE in inventories:
        # The legacy table changes in place. Share the same version between
        # the browser revision check and Redis, with one aggregate per request.
        legacy = inventories[HAMBURG_TABLE]
        legacy.inventory_version = HamburgRoadsideTreeViewSet().get_dataset_version(
            None
        )
    imported_filter_columns(
        {d.pk: d for r, d in inventories.items() if r != HAMBURG_TABLE}
    )
    return inventories


def inventory_revision(inventories):
    # Bind viewport and detail requests to the credits shown on the page.
    # Bibliography links always resolve against the live dataset detail.
    entries = [
        (
            _grid_key(relation, d),
            d.pk,
            d.content_revision,
            d.name,
            d.display_attribution,
            d.description,
            d.filter_columns,
        )
        for relation, d in inventories.items()
    ]
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


def inventory_record(inventories, key, filters):
    if not re.fullmatch(r"[0-9]{1,19}:[0-9]{1,19}", key):
        raise BadRequest("Expected dataset and feature IDs.")
    dataset_id, feature_id = map(int, key.split(":"))
    relations = {d.pk: r for r, d in inventories.items()}
    relation = relations.get(dataset_id)
    if relation is None or feature_id > 2**63 - 1:
        raise Http404
    dataset = inventories[relation]
    if filters:
        predicate, params = filter_predicate(dataset, filters)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT 1 FROM {relation} WHERE id = %s AND {predicate}",
                [feature_id, *params],
            )
            if not cursor.fetchone():
                raise Http404
    if relation == HAMBURG_TABLE:
        tree = get_object_or_404(HamburgRoadsideTrees, pk=feature_id)
        values = HamburgRoadsideTreeSimpleModelSerializer(tree).data
        labels = HAMBURG_LABELS
        details_url = dataset.get_absolute_url()
    else:
        adapter = get_dataset_runtime_adapter(dataset)
        record = adapter.get_record(feature_id)
        visible = adapter.get_visible_column_policies()
        popup = [policy for policy in visible if policy.is_popup] or visible
        labels = {
            policy.column_name: adapter.get_policy_label(policy) for policy in popup
        }
        values = {column: adapter.get_column_value(record, column) for column in labels}
        details_url = reverse(
            "geodataset-feature-detail", args=[dataset_id, feature_id]
        )
    return {
        "inventory": dataset.name,
        "fields": [
            {"column": column, "label": label} for column, label in labels.items()
        ],
        "properties": {column: values[column] for column in labels},
        "detailsUrl": details_url,
    }


def _union(inventories, filters):
    # Only quoted relations and integer PKs from published_inventories.
    # UNION ALL lets PostGIS apply the viewport to each GiST index.
    selects, params = [], []
    for relation, dataset in inventories.items():
        sql = f"SELECT geom, id, {dataset.pk:d} AS dataset_id FROM {relation}"
        predicate, values = filter_predicate(dataset, filters)
        conditions = [predicate] if predicate else []
        if relation == HAMBURG_TABLE:
            conditions.append("geom IS NOT NULL AND NOT ST_IsEmpty(geom)")
        if conditions:
            sql += " WHERE " + " AND ".join(conditions)
        selects.append(sql)
        params.extend(values)
    union = "(" + " UNION ALL ".join(selects) + ") AS trees" if selects else None
    return union, params


def _grid_key(relation, dataset, filters=None):
    # Imported tables are immutable and content-addressed.
    if relation == HAMBURG_TABLE:
        version = "hamburg:" + dataset.inventory_version
    else:
        version = dataset.runtime_configuration.relation_name
    key = f"roadside-tree-grid:v2:{OVERVIEW_SCALE}:{version}"
    if filters:
        # Searchable fields may change even when the snapshot is immutable.
        query = json.dumps(filter_predicate(dataset, filters)).encode()
        key += ":" + hashlib.sha256(query).hexdigest()
    return key


def _viewport_inventories(inventories, bounds, cache, filters):
    # Avoid planning a UNION across the entire country for every pan.
    # Keep uncached tables and mutable Hamburg, which may have new points.
    keys = {
        r: _grid_key(r, d, filters)
        for r, d in inventories.items()
        if r != HAMBURG_TABLE
    }
    cached = cache.get_many(list(keys.values()))
    west, south, east, north = (math.floor(v * OVERVIEW_SCALE) for v in bounds)
    # Include adjacent cells since dense queries count whole grid cells.
    candidates = {}
    for relation, dataset in inventories.items():
        cells = cached.get(keys.get(relation))
        if cells is None or any(
            west - 1 <= x <= east + 1 and south - 1 <= y <= north + 1
            for x, y, _ in cells
        ):
            candidates[relation] = dataset
    return candidates


def inventory_coverage(inventories, bbox, filters):
    cache = get_geojson_cache()
    if bbox is not None:
        bounds = viewport_bounds(bbox)
        candidates = _viewport_inventories(inventories, bounds, cache, filters)
        relation, params = _union(candidates, filters)
        return point_viewport(
            relation, bounds, include_dataset=True, relation_params=params
        )

    # Cache only cell counts per inventory. Reassemble the public set on every
    # request so a publication change never needs a shared cache flush.
    keys = {d.pk: _grid_key(r, d, filters) for r, d in inventories.items()}
    grids = cache.get_many(list(keys.values()))
    missing = {r: d for r, d in inventories.items() if keys[d.pk] not in grids}
    if missing:
        fresh = {keys[d.pk]: [] for d in missing.values()}
        relation, params = _union(missing, filters)
        grid = point_grid(
            relation, OVERVIEW_SCALE, by_dataset=True, relation_params=params
        )
        for x, y, count, dataset_id in grid["cells"]:
            fresh[keys[dataset_id]].append((x, y, count))
        if filters:
            # User-entered searches have high cardinality. Keep them short-lived.
            cache.set_many(fresh, timeout=180)
        else:
            cache.set_many(fresh)
        grids.update(fresh)

    counts = Counter()
    for cells in grids.values():
        for x, y, count in cells:
            counts[x, y] += count
    return {
        "scale": OVERVIEW_SCALE,
        "cells": [(x, y, count) for (x, y), count in counts.items()],
    }
