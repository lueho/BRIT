from datetime import date
from types import SimpleNamespace

from django.db.models import Count, Max, OuterRef, Prefetch, Q, Subquery, Sum
from django.http import HttpResponseRedirect
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from utils.object_management.viewsets import UserCreatedObjectViewSet

from .filters import CatchmentFilterSet, RegionFilterSet
from .geojson_assets import (
    get_static_region_geojson_url,
    get_static_region_geojson_version,
    is_static_region_geojson_eligible,
)
from .mixins import CachedGeoJSONMixin, get_unbounded_geojson_rejection_response
from .models import (
    Catchment,
    CatchmentRevision,
    Location,
    NutsRegion,
    NutsVintage,
    Region,
    RegionAttributeTextValue,
    RegionAttributeValue,
    RegionBoundary,
    dated_catchment_geom_expression,
    dated_catchment_revisions,
    dated_region_geom_expression,
)
from .serializers import (
    CatchmentDatedGeoFeatureSerializer,
    CatchmentGeoFeatureModelSerializer,
    CatchmentModelSerializer,
    LocationGeoFeatureModelSerializer,
    LocationModelSerializer,
    NutsRegionGeometrySerializer,
    NutsRegionSummarySerializer,
    RegionDatedGeoFeatureSerializer,
    RegionGeoFeatureModelSerializer,
    RegionModelSerializer,
)
from .throttling import GeoJSONAnonThrottle
from .utils import (
    geojson_version_token,
    get_catchment_cache_key,
    get_nuts_region_cache_key,
    get_region_cache_key,
)


class LocationViewSet(UserCreatedObjectViewSet):
    queryset = Location.objects.all()
    serializer_class = LocationModelSerializer
    filterset_fields = ("id",)

    @action(detail=False, methods=["get"])
    def geojson(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        rejection_response = get_unbounded_geojson_rejection_response(
            request, queryset.count()
        )
        if rejection_response is not None:
            return rejection_response

        serializer = LocationGeoFeatureModelSerializer(
            queryset, many=True, context={"request": request}
        )
        return Response(serializer.data)


def _parse_geojson_date(request):
    """Parse the optional ``?date=YYYY-MM-DD`` geometry resolution date."""
    raw = request.query_params.get("date") if request else None
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except (TypeError, ValueError) as err:
        raise ValidationError({"date": "Expected an ISO date (YYYY-MM-DD)."}) from err


class DatedRegionGeoJSONMixin(CachedGeoJSONMixin):
    """Resolve the same region boundary for rendering, viewport and size checks."""

    region_path = ""
    dated_serializer_class = None

    @property
    def geojson_geometry_field(self):
        return self.geojson_bbox_geometry_field or self.geojson_defer_field

    @property
    def geojson_bbox_geometry_field(self):
        if getattr(self, "_geojson_date", None) is not None:
            return "dated_geom"
        return None

    def get_geojson_queryset(self):
        queryset = super().get_queryset()
        self._geojson_date = _parse_geojson_date(self.request)
        if self._geojson_date is None:
            return queryset
        return queryset.annotate(
            dated_geom=self._dated_geom_expression(self._geojson_date)
        ).exclude(dated_geom__isnull=True)

    def _dated_geom_expression(self, on_date):
        return dated_region_geom_expression(on_date, self.region_path)

    def get_geojson_serializer_class(self):
        if getattr(self, "_geojson_date", None) is not None:
            return self.dated_serializer_class
        return super().get_geojson_serializer_class()

    def get_stats_queryset(self, request):
        queryset = super().get_stats_queryset(request)
        if self._geojson_date is None:
            return queryset
        # Resolve the correlated lookup on the feature row before Django wraps
        # the dated geometry query to aggregate its vertices.
        boundaries = RegionBoundary.objects.filter(
            region=OuterRef(self.region_path or "pk"),
            publication_status__in=RegionBoundary.IMMUTABLE_STATUSES,
        )
        return queryset.annotate(
            boundary_modified=Subquery(
                boundaries.order_by("-lastmodified_at").values("lastmodified_at")[:1]
            )
        )

    def _version_aggregates(self):
        aggregates = super()._version_aggregates()
        if getattr(self, "_geojson_date", None) is not None:
            aggregates["max_boundary_mod"] = Max("boundary_modified")
        return aggregates

    def _version_token(self, agg):
        if "max_boundary_mod" in agg:
            # Preserve subsecond precision and track each dependency independently.
            timestamps = tuple(
                agg.get(k) for k in ("max_mod", "max_region_mod", "max_boundary_mod")
            )
            return geojson_version_token(agg, timestamps)
        return super()._version_token(agg)

    def _audience_cache_key(self, request, cache_key):
        scoped = super()._audience_cache_key(request, cache_key)
        if scoped is not None and request.query_params.get("date"):
            # A reader finishing after invalidation can only refill its old version.
            return f"{scoped}:dv:{self.get_dataset_version(request)}"
        return scoped


class RegionViewSet(DatedRegionGeoJSONMixin, UserCreatedObjectViewSet):
    queryset = Region.objects.select_related("borders").all()
    serializer_class = RegionModelSerializer
    filterset_class = RegionFilterSet
    geojson_throttle_classes = (GeoJSONAnonThrottle,)
    geojson_defer_field = "borders__geom"
    dated_serializer_class = RegionDatedGeoFeatureSerializer

    def get_cache_key(self, request):
        filters = request.query_params.dict()
        return get_region_cache_key(filters.get("id"), filters)

    def get_serializer_class(self):
        if self.action == "geojson":
            return RegionGeoFeatureModelSerializer
        return RegionModelSerializer

    def _static_geojson_region_candidate(self, request):
        params = request.query_params
        if not set(params.keys()) <= {"id", "format"}:
            return None
        values = [v for v in params.getlist("id") if str(v).strip()]
        if len(values) != 1:
            return None
        try:
            region_id = int(values[0])
        except (TypeError, ValueError):
            return None
        row = (
            self.filter_queryset(self.get_queryset())
            .filter(pk=region_id)
            .values(
                "pk",
                "name",
                "country",
                "description",
                "publication_status",
                "borders_id",
                "lastmodified_at",
            )
            .first()
        )
        if row is None:
            return None
        region = SimpleNamespace(**row)
        if not is_static_region_geojson_eligible(region):
            return None
        return region

    @action(detail=False, methods=["get"])
    def geojson(self, request, *args, **kwargs):
        region = self._static_geojson_region_candidate(request)
        if region is not None:
            version = get_static_region_geojson_version(region)
            response = HttpResponseRedirect(
                get_static_region_geojson_url(region), status=302
            )
            response["Cache-Control"] = "no-cache"
            response["X-Data-Version"] = version
            response["X-Total-Count"] = "1"
            response["Access-Control-Expose-Headers"] = "X-Total-Count, X-Data-Version"
            return response
        return super().geojson(request, *args, **kwargs)

    @action(detail=False, methods=["get", "head"])
    def version(self, request, *args, **kwargs):
        region = self._static_geojson_region_candidate(request)
        if region is not None:
            version = get_static_region_geojson_version(region)
            response = Response({"version": version})
            response["X-Data-Version"] = version
            response["Cache-Control"] = "no-cache"
            return response
        return super().version(request, *args, **kwargs)

    @action(detail=False, methods=["get"])
    def summaries(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        summary_data = queryset.aggregate(
            total_count=Count("id"),
        )
        return Response(summary_data)


class CatchmentViewSet(DatedRegionGeoJSONMixin, UserCreatedObjectViewSet):
    queryset = Catchment.objects.select_related("region", "region__borders").all()
    serializer_class = CatchmentModelSerializer
    filterset_class = CatchmentFilterSet
    geojson_throttle_classes = (GeoJSONAnonThrottle,)

    region_path = "region"
    geojson_defer_field = "region__borders__geom"
    dated_serializer_class = CatchmentDatedGeoFeatureSerializer

    def get_cache_key(self, request):
        filters = request.query_params.dict()
        catchment_id = filters.get("id")
        return get_catchment_cache_key(catchment_id, filters)

    def _dated_revisions(self, on_date):
        return dated_catchment_revisions(
            on_date, Q(publication_status__in=CatchmentRevision.IMMUTABLE_STATUSES)
        )

    def _dated_geom_expression(self, on_date):
        return dated_catchment_geom_expression(on_date, self._dated_revisions(on_date))

    def get_stats_queryset(self, request):
        queryset = super().get_stats_queryset(request)
        if self._geojson_date is None:
            return queryset
        revisions = self._dated_revisions(self._geojson_date)
        return queryset.annotate(
            revision_id=Subquery(revisions.values("pk")[:1]),
            revision_modified=Subquery(revisions.values("lastmodified_at")[:1]),
        )

    def _version_aggregates(self):
        """Catchment geometries derive from the related Region geometry, so the
        version additionally tracks the related Region modification time."""
        aggregates = {
            **super()._version_aggregates(),
            "max_region_mod": Max("region__lastmodified_at"),
        }
        if getattr(self, "_geojson_date", None) is not None:
            aggregates["revision_id_sum"] = Sum("revision_id")
            aggregates["max_revision_mod"] = Max("revision_modified")
        return aggregates

    def _version_token(self, agg):
        version = super()._version_token(agg)
        if "revision_id_sum" in agg:
            return geojson_version_token(
                agg, (version, agg["revision_id_sum"], agg["max_revision_mod"])
            )
        return version

    def _version_timestamp(self, agg):
        ts = super()._version_timestamp(agg)
        region_mod = agg.get("max_region_mod")
        if region_mod:
            ts = max(ts, int(region_mod.timestamp()))
        return ts

    def get_serializer_class(self):
        if self.action == "geojson":
            return CatchmentGeoFeatureModelSerializer
        return CatchmentModelSerializer


class NutsRegionViewSet(CachedGeoJSONMixin, UserCreatedObjectViewSet):
    geojson_geometry_field = "borders__geom"
    queryset = (
        NutsRegion.objects.select_related("borders", "parent")
        .prefetch_related(
            Prefetch(
                "regionattributevalue_set",
                queryset=RegionAttributeValue.objects.select_related(
                    "property", "unit"
                ).order_by("-date"),
                to_attr="ordered_attribute_values",
            ),
            Prefetch(
                "regionattributetextvalue_set",
                queryset=RegionAttributeTextValue.objects.select_related(
                    "categorical_attribute"
                ),
                to_attr="region_text_values",
            ),
        )
        .all()
    )
    serializer_class = NutsRegionSummarySerializer
    filterset_fields = ("id", "levl_code", "cntr_code", "parent_id")
    geojson_throttle_classes = (GeoJSONAnonThrottle,)

    def get_vintage(self):
        """The vintage this request is scoped to; the current one by default."""
        label = self.request.query_params.get("version")
        if not label:
            return NutsVintage.current()
        vintage = NutsVintage.resolve(label)
        if vintage is None:
            raise ValidationError(
                {"version": f"Unknown NUTS vintage '{label}'."},
            )
        return vintage

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.action == "retrieve":
            # A primary key already names one row of one vintage; scoping it
            # would only turn a valid lookup into a 404.
            return queryset
        return queryset.in_vintage(self.get_vintage())

    def get_cache_key(self, request):
        filters = request.query_params.dict()
        vintage = self.get_vintage()
        return get_nuts_region_cache_key(
            level=filters.get("levl_code"),
            parent_id=filters.get("parent_id"),
            nuts_id=filters.get("id"),
            filters=filters,
            version=vintage.year if vintage else None,
        )

    def get_serializer_class(self):
        if self.action == "geojson":
            return NutsRegionGeometrySerializer
        return NutsRegionSummarySerializer
