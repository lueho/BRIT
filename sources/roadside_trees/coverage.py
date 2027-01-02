"""Coverage of independently published roadside-tree datasets."""

import hashlib
import json
import math
import re
import uuid
from collections import Counter

from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import BadRequest
from django.db import connection, transaction
from django.db.models import F, Q
from django.db.utils import OperationalError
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

# Search terms are unindexed and each new one misses the grid cache. Let
# only one such full scan run at a time, and stop it before it ties up the
# database for every other visitor.
FILTERED_GRID_LOCK = "roadside-tree-grid:filtered-lock"
FILTERED_GRID_LOCK_SECONDS = 60
FILTERED_GRID_TIMEOUT_MS = 5000
QUERY_CANCELED = "57014"

HAMBURG = HamburgRoadsideTrees.__name__
HAMBURG_TABLE = connection.ops.quote_name(HamburgRoadsideTrees._meta.db_table)
HAMBURG_LABELS = {
    "art_latein": "Tree type",
    "pflanzjahr": "Planting year",
    "stammumfang": "Stem circumference (cm)",
    "kronendurchmesser": "Crown diameter (m)",
    "address": "Address",
}


class CoverageBusy(Exception):
    """A filtered overview is already running or took too long."""


def published_datasets():
    # Classify by the frozen import specification, not the editable title.
    # Collections have no import run and would double-count their members.
    imported = Q(
        source_slug__startswith="de-roadside-trees-",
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
    candidates = (
        GeoDataset.objects.published()
        .accessible_by_user(AnonymousUser())
        .select_related("runtime_configuration")
        .annotate(
            source_slug=F(
                "external_snapshot__import_run__extraction_specification__source__slug"
            ),
            imported_schema=F(
                "external_snapshot__import_run__extraction_specification__columns"
            ),
        )
        .filter(imported | legacy)
        .exclude(description__icontains="Publication on hold.")
        .order_by("name", "pk")
    )
    datasets = {}
    for dataset in candidates:
        config = dataset.get_runtime_configuration()
        if config and config.backend_type == "local_relation":
            relation = get_dataset_runtime_adapter(dataset).relation_identifier
            dataset.map_label = dataset.name.removeprefix("Roadside Trees — ")
        elif dataset.get_runtime_model_name() == HAMBURG:
            relation = HAMBURG_TABLE
            dataset.map_label = "Hamburg"
            dataset.filter_columns = HAMBURG_COLUMNS
        else:
            continue
        datasets.setdefault(relation, dataset)

    # The imported Hamburg dataset is a copy of the legacy model table.
    if any(d.source_slug == "de-roadside-trees-hamburg" for d in datasets.values()):
        datasets.pop(HAMBURG_TABLE, None)
    elif HAMBURG_TABLE in datasets:
        # The legacy table changes in place. Share the same version between
        # the browser revision check and Redis, with one aggregate per request.
        legacy = datasets[HAMBURG_TABLE]
        legacy.dataset_version = HamburgRoadsideTreeViewSet().get_dataset_version(None)
    imported_filter_columns(
        {d.pk: d for r, d in datasets.items() if r != HAMBURG_TABLE}
    )
    return datasets


def dataset_revision(datasets):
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
        for relation, d in datasets.items()
    ]
    # Open tabs using the previous record format must reload before reading popups.
    return hashlib.sha256(json.dumps({"datasets": entries}).encode()).hexdigest()


def dataset_record(datasets, key, filters):
    if not re.fullmatch(r"[0-9]{1,19}:[0-9]{1,19}", key):
        raise BadRequest("Expected dataset and feature IDs.")
    dataset_id, feature_id = map(int, key.split(":"))
    relations = {d.pk: r for r, d in datasets.items()}
    relation = relations.get(dataset_id)
    if relation is None or feature_id > 2**63 - 1:
        raise Http404
    dataset = datasets[relation]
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
        "dataset": dataset.name,
        "fields": [
            {"column": column, "label": label} for column, label in labels.items()
        ],
        "properties": {column: values[column] for column in labels},
        "detailsUrl": details_url,
    }


def _union(datasets, filters):
    # Only quoted relations and integer PKs from published_datasets.
    # UNION ALL lets PostGIS apply the viewport to each GiST index.
    selects, params = [], []
    for relation, dataset in datasets.items():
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
        version = "hamburg:" + dataset.dataset_version
    else:
        version = dataset.runtime_configuration.relation_name
    key = f"roadside-tree-grid:v2:{OVERVIEW_SCALE}:{version}"
    if filters:
        # Searchable fields may change even when the snapshot is immutable.
        query = json.dumps(filter_predicate(dataset, filters)).encode()
        key += ":" + hashlib.sha256(query).hexdigest()
    return key


def _viewport_datasets(datasets, bounds, cache, filters):
    # Avoid planning a UNION across the entire country for every pan.
    # Keep uncached tables and mutable Hamburg, which may have new points.
    keys = {
        r: _grid_key(r, d, filters) for r, d in datasets.items() if r != HAMBURG_TABLE
    }
    cached = cache.get_many(list(keys.values()))
    west, south, east, north = (math.floor(v * OVERVIEW_SCALE) for v in bounds)
    # Include adjacent cells since dense queries count whole grid cells.
    candidates = {}
    for relation, dataset in datasets.items():
        cells = cached.get(keys.get(relation))
        if cells is None or any(
            west - 1 <= x <= east + 1 and south - 1 <= y <= north + 1
            for x, y, _ in cells
        ):
            candidates[relation] = dataset
    return candidates


def dataset_coverage(datasets, bbox, filters):
    cache = get_geojson_cache()
    if bbox is not None:
        bounds = viewport_bounds(bbox)
        candidates = _viewport_datasets(datasets, bounds, cache, filters)
        relation, params = _union(candidates, filters)
        return point_viewport(
            relation, bounds, include_dataset=True, relation_params=params
        )

    # Cache only cell counts per dataset. Reassemble the public set on every
    # request so a publication change never needs a shared cache flush.
    keys = {d.pk: _grid_key(r, d, filters) for r, d in datasets.items()}
    grids = cache.get_many(list(keys.values()))
    missing = {r: d for r, d in datasets.items() if keys[d.pk] not in grids}
    if missing:
        fresh = {keys[d.pk]: [] for d in missing.values()}
        relation, params = _union(missing, filters)
        if filters:
            grid = _filtered_grid(cache, relation, params)
        else:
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


def _filtered_grid(cache, relation, params):
    token = uuid.uuid4().hex
    # A cache outage also refuses the search rather than running it unbounded.
    if not cache.add(FILTERED_GRID_LOCK, token, timeout=FILTERED_GRID_LOCK_SECONDS):
        raise CoverageBusy("Another search is running. Try again shortly.")
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                [f"{FILTERED_GRID_TIMEOUT_MS:d}ms"],
            )
            grid = point_grid(
                relation, OVERVIEW_SCALE, by_dataset=True, relation_params=params
            )
            cursor.execute("SET LOCAL statement_timeout TO DEFAULT")
            return grid
    except OperationalError as exc:
        if getattr(exc.__cause__, "pgcode", None) != QUERY_CANCELED:
            raise
        raise CoverageBusy("This search covers too many records.") from exc
    finally:
        if cache.get(FILTERED_GRID_LOCK) == token:
            cache.delete(FILTERED_GRID_LOCK)
