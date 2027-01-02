"""GeoJSON adapter module for waste_collection sources."""

from django.db.models import Exists, OuterRef

from maps.utils import (
    generate_filter_key_part,
    geojson_version_aggregates,
    geojson_version_token,
)
from sources.waste_collection.models import Collection
from sources.waste_collection.serializers import (
    GEOMETRY_SIMPLIFY_TOLERANCE,
    WasteCollectionGeometrySerializer,
)
from utils.object_management.policy import scope_queryset


def compute_collection_dataset_version(scope="published", user=None):
    """Fingerprint just the rows visible to this audience."""
    queryset = scope_queryset(user, Collection.objects.all(), scope)
    return geojson_version_token(
        queryset.aggregate(**geojson_version_aggregates()), scope=scope
    )


def build_collection_cache_key(
    scope="published", user=None, filters=None, id_list=None
):
    """Use the same keys for collection requests and cache warm-up."""
    version = compute_collection_dataset_version(scope, user)
    if id_list:
        try:
            ids = sorted(str(int(item)) for item in id_list)
        except (ValueError, TypeError):
            ids = sorted(str(item) for item in id_list)
        return f"collection_geojson:id:{','.join(ids)}:dv:{version}"

    filter_part = generate_filter_key_part(filters)
    return f"collection_geojson:filter:{filter_part}:dv:{version}"


def exclude_published_predecessors(queryset):
    """Keep rows without a published successor, as the default map does."""
    published_successors = Collection.objects.filter(
        publication_status=Collection.STATUS_PUBLISHED,
        predecessors=OuterRef("pk"),
    )
    return queryset.annotate(has_visible_successor=Exists(published_successors)).filter(
        has_visible_successor=False
    )


__all__ = [
    "Collection",
    "GEOMETRY_SIMPLIFY_TOLERANCE",
    "WasteCollectionGeometrySerializer",
    "build_collection_cache_key",
    "compute_collection_dataset_version",
    "exclude_published_predecessors",
]
