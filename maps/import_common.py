"""Helpers shared by the operator import APIs (NUTS, LAU).

Lives outside either import package so a second importer does not copy the
geometry handling, the dry-run rollback, the truthy query-param check, or the
large-body JSON parser.
"""

import json

from django.conf import settings
from django.contrib.gis.gdal.error import GDALException
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon
from django.contrib.gis.geos.error import GEOSException
from rest_framework import serializers
from rest_framework.exceptions import APIException, ParseError
from rest_framework.parsers import BaseParser, get_encoding

from maps.models import GeoPolygon, Region
from maps.signals import clear_geojson_cache_pattern


class ImportBodyTooLarge(APIException):
    """An import request body exceeded ``IMPORT_API_MAX_BODY_SIZE``."""

    status_code = 413
    default_detail = "Request body exceeded the import size limit."
    default_code = "request_too_large"


class ImportJSONParser(BaseParser):
    """JSON parser for the bulk import endpoints.

    Deliberately NOT a ``JSONParser`` subclass: DRF wraps ``self.body`` in a
    ``BytesIO`` for ``JSONParser`` instances, and reading ``request.body``
    enforces the site-wide ``DATA_UPLOAD_MAX_MEMORY_SIZE``. Import payloads
    legitimately exceed it (a single Norway NUTS-0 geometry is ~3.2 MB), so
    this parser reads the stream itself and enforces the import-only limit
    ``IMPORT_API_MAX_BODY_SIZE`` instead.
    """

    media_type = "application/json"

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        limit = settings.IMPORT_API_MAX_BODY_SIZE
        request = parser_context.get("request")
        if request is not None:
            try:
                content_length = int(request.META.get("CONTENT_LENGTH") or 0)
            except (TypeError, ValueError):
                content_length = 0
            if content_length > limit:
                raise ImportBodyTooLarge

        raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ImportBodyTooLarge

        encoding = get_encoding(parser_context)
        try:
            return json.loads(raw.decode(encoding))
        except (UnicodeDecodeError, ValueError) as error:
            raise ParseError("JSON parse error.") from error


class GeometryField(serializers.JSONField):
    """A GeoJSON polygon, stored as the MultiPolygon BRIT keeps borders in."""

    def to_internal_value(self, data):
        data = super().to_internal_value(data)
        raw = data if isinstance(data, str) else json.dumps(data)
        try:
            geometry = GEOSGeometry(raw, srid=4326)
        except (GDALException, GEOSException, ValueError, TypeError) as error:
            raise serializers.ValidationError("Invalid geometry.") from error
        if geometry.hasz:
            ogr = geometry.ogr.clone()
            ogr.set_3d(False)
            geometry = ogr.geos
            geometry.srid = 4326
        if geometry.geom_type == "Polygon":
            geometry = MultiPolygon(geometry, srid=4326)
        if geometry.geom_type != "MultiPolygon":
            raise serializers.ValidationError(
                f"Expected a Polygon or MultiPolygon, got {geometry.geom_type}."
            )
        if geometry.empty:
            raise serializers.ValidationError("A geometry without any parts.")
        return geometry


def _truthy(value):
    return str(value).lower() in ("1", "true", "yes", "on")


class _Rollback(Exception):
    """Raised to undo a dry run or a failed import inside its transaction."""


class GeometryRepairError(Exception):
    """An invalid geometry cannot be repaired without changing its area."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


REPAIRABLE_VALID_REASONS = ("Ring Self-intersection", "Self-intersection")


def _polygonal_parts(geometry):
    """Flatten a repair result to its Polygon members."""
    members = geometry if geometry.geom_type == "GeometryCollection" else [geometry]
    polygons = []
    for member in members:
        if member.geom_type == "MultiPolygon":
            polygons.extend(member)
        elif member.geom_type == "Polygon":
            polygons.append(member)
    return polygons


def repair_geometry(geometry):
    """Repair an invalid polygonal geometry whose footprint is unambiguous.

    Only ring self-intersections (``Ring Self-intersection`` /
    ``Self-intersection``, e.g. the point-touch slits GISCO LAU/NUTS
    releases carry) are repaired; every other defect raises
    :class:`GeometryRepairError`. Each input polygon part is made valid on
    its own and must keep its area within 1e-6 relatively — a point-touch
    or slit repair keeps the same point set exactly — and the repaired
    parts must not overlap each other: their union must keep the summed
    area. Matching net area alone is never accepted: overlapping parts
    plus a detached hole can keep the total while moving land. Returns
    ``(geometry, None)`` for valid input and ``(union, reason)`` for a
    repaired one, coerced to the ``MultiPolygon`` a ``GeoPolygon`` stores.
    """
    if geometry.valid:
        return geometry, None
    reason = geometry.valid_reason
    if not reason or not reason.startswith(REPAIRABLE_VALID_REASONS):
        raise GeometryRepairError(reason)
    parts = geometry if geometry.geom_type == "MultiPolygon" else [geometry]
    repaired_parts = []
    for part in parts:
        polygons = _polygonal_parts(part.make_valid())
        repaired_area = sum(polygon.area for polygon in polygons)
        if (
            not polygons
            or part.area <= 0
            or any(polygon.empty or not polygon.valid for polygon in polygons)
            or abs(repaired_area - part.area) > 1e-6 * part.area
        ):
            raise GeometryRepairError(reason)
        repaired_parts.extend(polygons)
    total = sum(polygon.area for polygon in repaired_parts)
    union = MultiPolygon(*repaired_parts, srid=geometry.srid).unary_union
    if (
        union.geom_type not in ("Polygon", "MultiPolygon")
        or not union.valid
        or total <= 0
        or abs(union.area - total) > 1e-6 * total
    ):
        raise GeometryRepairError(reason)
    if union.geom_type == "Polygon":
        union = MultiPolygon(union, srid=geometry.srid)
    union.srid = geometry.srid
    return union, reason


def _upsert_geometry(region, geometry):
    """Store the borders, returning whether they changed.

    A GeoPolygon shared with another Region is never edited in place: writing
    the new geometry into the shared row would silently move every other
    region's borders. A fresh GeoPolygon is created instead; the old one stays
    with the region that still references it.
    """
    if geometry is None:
        return False
    if (
        region.borders is not None
        and region.borders.geom is not None
        and region.borders.geom.equals_exact(geometry)
    ):
        return False
    if region.borders is None or (
        Region.objects.filter(borders_id=region.borders_id)
        .exclude(pk=region.pk)
        .exists()
    ):
        region.borders = GeoPolygon.objects.create(geom=geometry)
    else:
        region.borders.geom = geometry
        region.borders.save(update_fields=["geom"])
    # The GeoPolygon post_save receiver misses a fresh polygon (no Region
    # references it yet), so a changed border always invalidates the
    # region-level tiles itself.
    clear_geojson_cache_pattern("region_geojson:*")
    clear_geojson_cache_pattern("catchment_geojson:*")
    return True
