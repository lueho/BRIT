from types import SimpleNamespace
from urllib.parse import urlparse

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.gis.geos import MultiPolygon
from django.core.exceptions import BadRequest
from django.db.models import Q, Subquery, Value
from django.db.models.functions import Coalesce, NullIf
from django.forms import formset_factory
from django.http import Http404, JsonResponse, StreamingHttpResponse
from django.template.response import TemplateResponse
from django.urls import NoReverseMatch, reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.generic import DetailView, TemplateView
from django.views.generic.edit import FormMixin
from django_filters.views import FilterView
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed, NotFound, ParseError
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView, Response

from maps.geojson_assets import get_static_region_geojson_url
from maps.mixins import (
    GEOJSON_CONTROL_QUERY_PARAMS,
    exceeds_unbounded_geojson_limit,
    get_unbounded_geojson_rejection_response,
    has_bounded_geojson_query_param,
)
from maps.point_coverage import is_point_collection, point_coverage
from maps.runtime_adapters import (
    FEATURE_ID_PARAM,
    MAX_LOCAL_RELATION_FILTER_SEARCH_LENGTH,
    LocalRelationTableRows,
    get_dataset_runtime_adapter,
)
from maps.serializers import (
    LauRegionOptionSerializer,
    LauRegionSummarySerializer,
    MapConfigurationSerializer,
    NutsRegionCatchmentOptionSerializer,
    NutsRegionOptionSerializer,
    NutsRegionSummarySerializer,
    RegionGeoFeatureModelSerializer,
)
from utils.apps import app_contributions
from utils.forms import TomSelectFormsetHelper
from utils.object_management.permissions import filter_queryset_for_user
from utils.object_management.policy import decide, is_admin
from utils.object_management.services import (
    authorize_create,
    record_creation,
    validate_references,
)
from utils.object_management.views import (
    CreateUserObjectMixin,
    OwnedObjectModelSelectOptionsView,
    PrivateObjectFilterView,
    PublishedObjectFilterView,
    ReviewObjectFilterView,
    UserCreatedObjectAutocompleteView,
    UserCreatedObjectCreateView,
    UserCreatedObjectDetailView,
    UserCreatedObjectModalCreateView,
    UserCreatedObjectModalDeleteView,
    UserCreatedObjectModalDetailView,
    UserCreatedObjectModalUpdateView,
    UserCreatedObjectUpdateView,
    _tomselect_lookup_name,
    get_tomselect_filter_pairs,
)
from utils.views import BreadcrumbContextMixin

from .filters import (
    CatchmentFilterSet,
    GeoDataSetFilterSet,
    LocationListFilter,
    NutsRegionFilterSet,
    RegionFilterSet,
)
from .forms import (
    CatchmentCreateDrawCustomForm,
    CatchmentCreateMergeLauForm,
    CatchmentModelForm,
    GeoDataSetModelForm,
    LocationModelForm,
    RegionAttributeValueModalModelForm,
    RegionAttributeValueModelForm,
    RegionMergeForm,
    RegionMergeFormSet,
    RegionModelForm,
    build_local_relation_filter_form,
    selectable_current_lau_regions,
)
from .models import (
    Catchment,
    GeoDataset,
    GeoPolygon,
    LauRegion,
    Location,
    MapConfiguration,
    ModelMapConfiguration,
    NutsRegion,
    NutsVintage,
    Region,
    RegionAttributeValue,
    RegionProperty,
)
from .signals import clear_geojson_cache_pattern
from .throttling import GeoJSONAnonThrottle
from .validation import RegionCompositionError, validate_region_composition

# Query parameters that are navigation/control hints rather than dataset
# filters. Their mere presence must not force the features layer to load
# (e.g. a "back" breadcrumb on a detail page, or layer toggles handled below).
NON_FILTER_QUERY_PARAMS = GEOJSON_CONTROL_QUERY_PARAMS | {
    "back",
    "load_region",
    "load_catchment",
    "load_features",
    "map_config_id",
    "show_composed_of",
}


class MapMixin:
    """
    Mixin to add 'map_config' to the context.
    Retrieves MapConfiguration based on the view type and context.
    """

    map_config_related_name = "map_configuration"
    map_title = None
    model_name = None
    features_layer_api_basename = None
    api_prefix = "api-"
    api_geom_suffix = "-geojson"
    _cached_map_configuration = None

    def get_map_title(self):
        """
        Retrieves the title of the map.
        Override this method in child classes for custom retrieval logic.
        """
        return self.map_title

    def get_catchment_feature_id(self):
        """Override to provide a custom catchment ID"""
        if hasattr(self, "object"):
            if hasattr(self.object, "catchment"):
                if isinstance(self.object.catchment, Catchment):
                    return self.object.catchment.id
        return None

    def get_region_feature_id(self):
        """Override to provide a custom region ID"""
        if hasattr(self, "object"):
            if hasattr(self.object, "region"):
                if isinstance(self.object.region, Region):
                    return self.object.region.id
        return None

    def get_features_feature_id(self):
        """Feature id used to scope the features layer.

        Detail views display a single object as the features layer feature, so
        the default is that object's pk. Views whose ``object`` is not itself a
        features-layer feature (e.g. dataset/region containers, filtered maps)
        override this to return ``None`` so the whole layer is shown/filtered.
        """
        return getattr(getattr(self, "object", None), "pk", None)

    def get_features_layer_api_basename(self):
        if self.features_layer_api_basename:
            return self.features_layer_api_basename

        if hasattr(self, "object") and self.object:
            getter = getattr(self.object, "get_features_api_basename", None)
            if callable(getter):
                api_basename = getter()
                if api_basename:
                    self.features_layer_api_basename = api_basename
                    return api_basename

        if self.model_name:
            api_basename_candidate = f"{self.api_prefix}{self.model_name.lower()}"
            try:
                reverse(f"{api_basename_candidate}{self.api_geom_suffix}")
                self.features_layer_api_basename = api_basename_candidate
                return api_basename_candidate
            except NoReverseMatch:
                return None

        return None

    def get_features_geometries_url(self):
        api_basename = self.get_features_layer_api_basename()
        if api_basename:
            try:
                return reverse(f"{api_basename}{self.api_geom_suffix}")
            except NoReverseMatch:
                return None
        return None

    def get_features_layer_details_url_template(self):
        api_basename = self.get_features_layer_api_basename()
        if api_basename:
            try:
                template = (
                    reverse(f"{api_basename}-detail", kwargs={"pk": None})
                    .replace("None", "")
                    .rstrip("/")
                    + "/"
                )
                return template
            except NoReverseMatch:
                return None
        return None

    def get_features_layer_summary_url(self):
        api_basename = self.get_features_layer_api_basename()
        if api_basename:
            try:
                return reverse(f"{api_basename}-summaries")
            except NoReverseMatch:
                return None
        return None

    def get_map_configuration(self):
        """
        Retrieves the appropriate MapConfiguration instance.
        Override this method in child classes for custom retrieval logic.
        """
        if self._cached_map_configuration is not None:
            return self._cached_map_configuration

        map_config = None

        # If the object has a MapConfiguration assigned to it by attribute, use it
        if hasattr(self, "object") and self.object:
            try:
                map_config = getattr(self.object, self.map_config_related_name)
            except AttributeError:
                pass

        if map_config is not None:
            self._cached_map_configuration = (
                MapConfiguration.objects.prefetch_related("layers__style")
                .filter(pk=map_config.pk)
                .first()
            )
            return self._cached_map_configuration

        # If a model is given (e.g. in a DetailView), which has a MapConfiguration, use it
        if hasattr(self, "model") and self.model:
            self.model_name = self.model.__name__
            try:
                model_config = (
                    ModelMapConfiguration.objects.select_related("map_config")
                    .prefetch_related("map_config__layers__style")
                    .get(model_name=self.model_name)
                )
                self._cached_map_configuration = model_config.map_config
                return self._cached_map_configuration
            except ModelMapConfiguration.DoesNotExist:
                pass

        # If the model is not explicitly given (e.g. in a FilterView), find the model based on the FilterSet
        if hasattr(self, "filterset_class") and self.filterset_class:
            self.model_name = self.filterset_class.Meta.model.__name__
            try:
                model_config = (
                    ModelMapConfiguration.objects.select_related("map_config")
                    .prefetch_related("map_config__layers__style")
                    .get(model_name=self.model_name)
                )
                self._cached_map_configuration = model_config.map_config
                return self._cached_map_configuration
            except ModelMapConfiguration.DoesNotExist:
                pass

        # Alternatively, determine MapConfiguration based on request or other logic
        # For example, based on query parameters
        map_config_id = self.request.GET.get("map_config_id")
        if map_config_id:
            try:
                self._cached_map_configuration = (
                    MapConfiguration.objects.prefetch_related("layers__style").get(
                        id=map_config_id
                    )
                )
                return self._cached_map_configuration
            except MapConfiguration.DoesNotExist:
                pass

        self.get_features_layer_api_basename()

        self._cached_map_configuration = MapConfiguration.objects.prefetch_related(
            "layers__style"
        ).get(name="Default Map Configuration")
        return self._cached_map_configuration

    def get_override_params(self):
        params = {}

        # If any actual filter parameters are set, assume that features should
        # be loaded. Navigation/control params (e.g. "back") do not count.
        if any(
            self.request.GET.get(key)
            for key in self.request.GET
            if key not in NON_FILTER_QUERY_PARAMS
        ):
            params["load_features"] = True

        # Previous assumption can be overridden by explicitly setting the load_features parameter.
        for key in ["load_region", "load_catchment", "load_features"]:
            value = self.request.GET.get(key)
            if value:
                params[key] = value == "true"

        # In case no filter parameters are set, use the default load_<layer_type> values defined in the layer configurations.

        if self.get_region_feature_id():
            params["region_feature_id"] = self.get_region_feature_id()

        if self.get_catchment_feature_id():
            params["catchment_feature_id"] = self.get_catchment_feature_id()

        if self.get_features_feature_id():
            params["features_feature_id"] = self.get_features_feature_id()

        if self.get_features_geometries_url():
            params["features_geometries_url"] = self.get_features_geometries_url()

        if self.get_features_layer_details_url_template():
            params["features_layer_details_url_template"] = (
                self.get_features_layer_details_url_template()
            )

        if self.get_features_layer_summary_url():
            params["features_layer_summary_url"] = self.get_features_layer_summary_url()

        return params

    def get_map_config_serialized(self):
        """
        Serializes the MapConfiguration instance.
        Returns JSON data or None if no MapConfiguration is found.
        """
        map_config = self.get_map_configuration()
        if map_config:
            serializer = MapConfigurationSerializer(
                map_config,
                context={
                    "request": self.request,
                    "override_params": self.get_override_params(),
                },
            )
            return serializer.data
        return None

    def post_process_map_config(self, map_config):
        """
        Override this method to post-process the map configuration before returning it.
        """
        if not map_config:
            return {}
        if not map_config.get("regionId") or not map_config.get(
            "regionLayerGeometriesUrl"
        ):
            map_config["loadRegion"] = False
        if not map_config.get("catchmentId") or not map_config.get(
            "catchmentLayerGeometriesUrl"
        ):
            map_config["loadCatchment"] = False
        if not map_config.get("featuresLayerGeometriesUrl"):
            map_config["loadFeatures"] = False
        if not map_config.get("featuresLayerSummariesUrl"):
            map_config["loadFeaturesLayerSummary"] = False
        return self._swap_static_region_geometries_url(map_config)

    def _swap_static_region_geometries_url(self, map_config):
        url = map_config.get("regionLayerGeometriesUrl")
        region_id = map_config.get("regionId")
        if not url or not region_id:
            return map_config
        parsed = urlparse(str(url))
        if parsed.query or parsed.fragment or parsed.params:
            return map_config
        if parsed.netloc:
            request = getattr(self, "request", None)
            if request is None or parsed.netloc.lower() != request.get_host().lower():
                return map_config
        standard_url = reverse("api-region-geojson").rstrip("/") + "/"
        if parsed.path.rstrip("/") + "/" != standard_url:
            return map_config
        try:
            region_id = int(region_id)
        except (TypeError, ValueError):
            return map_config
        region = (
            Region.objects.filter(pk=region_id)
            .only(
                "id",
                "name",
                "country",
                "description",
                "publication_status",
                "lastmodified_at",
                "borders",
            )
            .first()
        )
        asset_url = get_static_region_geojson_url(region)
        if asset_url:
            map_config["regionLayerDynamicGeometriesUrl"] = url
            map_config["regionLayerGeometriesUrl"] = asset_url
        return map_config

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # A published dataset can still have private bibliography entries.
        sources = getattr(getattr(self, "object", None), "sources", None)
        if sources is not None:
            context["visible_sources"] = filter_queryset_for_user(
                sources.all(), self.request.user
            )
        context.update(
            {
                "map_title": self.get_map_title(),
                "map_config": self.post_process_map_config(
                    self.get_map_config_serialized()
                ),
            }
        )
        return context


class MapsExplorerView(BreadcrumbContextMixin, TemplateView):
    template_name = "maps_explorer.html"
    breadcrumb_module_label = "Maps"
    breadcrumb_page_title = "Maps"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        published = {"publication_status": "published"}
        context["dataset_count"] = GeoDataset.objects.filter(**published).count()
        context["map_explorer_cards"] = app_contributions("map_explorer_cards")
        context["region_count"] = Region.objects.filter(**published).count()
        context["catchment_count"] = Catchment.objects.filter(**published).count()
        context["location_count"] = Location.objects.filter(**published).count()
        context["nuts_count"] = (
            NutsRegion.objects.in_vintage().filter(**published).count()
        )
        return context


# ----------- GeoDataSet CRUD ------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class GeoDataSetRepresentationMixin:
    model = GeoDataset
    filterset_class = GeoDataSetFilterSet
    explorer_url = reverse_lazy("maps-explorer")

    def get_default_filters(self):
        defaults = super().get_default_filters()
        if "scope" in getattr(self.filterset_class, "base_filters", {}):
            defaults["scope"] = self.get_list_type()
        return defaults

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .select_related("region", "runtime_configuration")
            .prefetch_related("sources", "column_policies")
        )

    def get_gallery_context_urls(self):
        try:
            public_gallery_url = reverse("geodataset-gallery")
        except NoReverseMatch:
            public_gallery_url = None

        try:
            private_gallery_url = reverse("geodataset-gallery-owned")
        except NoReverseMatch:
            private_gallery_url = None

        return {
            "public_gallery_url": public_gallery_url,
            "private_gallery_url": private_gallery_url,
            "review_gallery_url": None,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        gallery_urls = self.get_gallery_context_urls()
        context.update(gallery_urls)
        if getattr(self, "representation_mode", "list") == "gallery":
            context.update(
                {
                    "representation_mode": "gallery",
                    "public_representation_url": gallery_urls["public_gallery_url"]
                    or context.get("public_url"),
                    "private_representation_url": gallery_urls["private_gallery_url"]
                    or context.get("private_url"),
                    "review_representation_url": context.get("review_url"),
                }
            )
        return context


class GeoDataSetPublishedGalleryView(
    GeoDataSetRepresentationMixin, PublishedObjectFilterView
):
    template_name = "maps/geodataset_gallery.html"
    representation_mode = "gallery"


class GeoDataSetPrivateGalleryView(
    GeoDataSetRepresentationMixin, PrivateObjectFilterView
):
    template_name = "maps/geodataset_gallery.html"
    representation_mode = "gallery"


class GeoDataSetPublishedFilterView(
    GeoDataSetRepresentationMixin, PublishedObjectFilterView
):
    template_name = "maps/geodataset_list.html"


class GeoDataSetPrivateFilterView(
    GeoDataSetRepresentationMixin, PrivateObjectFilterView
):
    template_name = "maps/geodataset_list.html"


class GeoDataSetFormMixin(FormMixin):
    filterset_class = None
    form_class = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "form": self.get_form(),
            }
        )
        return context

    def get_form(self, form_class=None):
        if self.form_class is not None:
            return self.form_class(**self.get_form_kwargs())
        if self.filterset_class is not None:
            return self.filterset_class(self.request.GET).form


class GeoDataSetCreateView(UserCreatedObjectCreateView):
    form_class = GeoDataSetModelForm
    permission_required = "maps.add_geodataset"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs


class GeoDataSetDetailView(MapMixin, UserCreatedObjectDetailView):
    model = GeoDataset
    template_name = "maps/geodataset_detail.html"

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .select_related("region", "map_configuration", "runtime_configuration")
            .prefetch_related("sources", "column_policies")
        )

    def get_map_title(self):
        return self.object.name

    def get_region_feature_id(self):
        return self.object.region_id

    def get_features_feature_id(self):
        # The detail page object is the dataset container, not a map feature.
        return None

    def get_map_configuration(self):
        if self._cached_map_configuration is not None:
            return self._cached_map_configuration

        if self.object.map_configuration_id:
            self._cached_map_configuration = (
                MapConfiguration.objects.prefetch_related("layers__style")
                .filter(pk=self.object.map_configuration_id)
                .first()
            )
            return self._cached_map_configuration

        self._cached_map_configuration = (
            MapConfiguration.objects.prefetch_related("layers__style")
            .filter(name="Default Map Configuration")
            .first()
        )
        return self._cached_map_configuration


class GeoDataSetRuntimePermissionMixin:
    _dataset = None
    _runtime_adapter = None
    apply_user_visibility_filter = True
    policy_enforced = True

    def get_runtime_adapter(self):
        if self._runtime_adapter is None:
            dataset = self.get_dataset()
            if not dataset.has_runtime:
                raise Http404("Dataset features are unavailable.")
            self._runtime_adapter = get_dataset_runtime_adapter(dataset)
        return self._runtime_adapter

    def get_dataset(self):
        if self._dataset is not None:
            return self._dataset
        dataset_pk = self.kwargs.get("pk")
        try:
            self._dataset = GeoDataset.with_map_relations().get(pk=dataset_pk)
        except GeoDataset.DoesNotExist as err:
            raise Http404(f"No GeoDataset with pk {dataset_pk} found.") from err
        return self._dataset

    def add_current_query_params(self, url):
        query_string = self.request.GET.urlencode()
        if query_string:
            return f"{url}?{query_string}"
        return url

    def get_filter_options_url(self, column_name):
        return reverse(
            "geodataset-filter-options",
            kwargs={"pk": self.get_dataset().pk, "column": column_name},
        )

    def get_features_geometries_url(self):
        adapter = self.get_runtime_adapter()
        if getattr(adapter, "uses_local_relation", False):
            return reverse(
                "geodataset-features-geojson", kwargs={"pk": self.get_dataset().pk}
            )
        return super().get_features_geometries_url()

    def get_features_layer_details_url_template(self):
        adapter = self.get_runtime_adapter()
        if getattr(adapter, "uses_local_relation", False):
            return reverse(
                "geodataset-feature-detail",
                kwargs={"pk": self.get_dataset().pk, "feature_pk": 0},
            ).replace("/0/", "/")
        return super().get_features_layer_details_url_template()

    def get_features_layer_summary_url(self):
        adapter = self.get_runtime_adapter()
        if getattr(adapter, "uses_local_relation", False):
            return None
        return super().get_features_layer_summary_url()

    def get_override_params(self):
        params = super().get_override_params()
        adapter = self.get_runtime_adapter()
        if getattr(adapter, "uses_local_relation", False):
            params["features_layer_summary_url"] = ""
        return params

    def test_func(self):
        return decide(self.request.user, "read", self.get_dataset()).allowed

    def get_queryset(self):
        adapter = self.get_runtime_adapter()
        if getattr(adapter, "uses_local_relation", False):
            return adapter.get_records(query_params=self.request.GET)
        queryset = super().get_queryset()
        if not self.apply_user_visibility_filter:
            return queryset
        return filter_queryset_for_user(queryset, self.request.user)

    def post_process_map_config(self, map_config):
        map_config = super().post_process_map_config(map_config)
        adapter = self.get_runtime_adapter()
        if map_config and getattr(adapter, "uses_local_relation", False):
            map_config["featuresIdParam"] = FEATURE_ID_PARAM
            visible_policies = self.get_visible_column_policies()
            popup_policies = [
                policy for policy in visible_policies if policy.is_popup
            ] or visible_policies
            primary_key_column = (
                self.get_dataset().runtime_configuration.primary_key_column
            )
            map_config["featuresPopupFields"] = [
                {
                    "column": policy.column_name,
                    "label": self.get_policy_label(policy),
                    "isFeatureId": policy.column_name == primary_key_column,
                }
                for policy in popup_policies
            ]
        return map_config

    def get_visible_column_policies(self):
        return self.get_runtime_adapter().get_visible_column_policies()

    def get_policy_label(self, policy):
        return self.get_runtime_adapter().get_policy_label(policy)

    def get_column_value(self, obj, column_name):
        return self.get_runtime_adapter().get_column_value(obj, column_name)


class FilteredMapMixin(MapMixin):
    model_name = None  # TODO: Remove this for pk
    template_name = "filtered_map.html"
    dataset_unavailable_template_name = "maps/dataset_unavailable.html"

    def get_features_feature_id(self):
        # Filtered maps show the whole (filtered) features layer, not a single
        # feature, even though ``self.object`` may be set to the dataset.
        return None

    def get_dataset(self):
        dataset_pk = self.kwargs.get("pk")
        queryset = GeoDataset.with_map_relations()
        if dataset_pk is not None:
            try:
                return queryset.get(pk=dataset_pk)
            except GeoDataset.DoesNotExist as err:
                raise Http404(f"No GeoDataset with pk {dataset_pk} found.") from err
        return queryset.get(model_name=self.model_name)

    def get(self, request, *args, **kwargs):
        if self.kwargs.get("pk") is None and self.model_name:
            try:
                self.get_dataset()
            except GeoDataset.DoesNotExist:
                return TemplateResponse(
                    request,
                    self.dataset_unavailable_template_name,
                    {
                        "map_title": self.get_map_title(),
                        "model_name": self.model_name,
                    },
                )
        return super().get(request, *args, **kwargs)

    def get_region_feature_id(self):
        return self.get_dataset().region_id

    def get_map_configuration(self):
        dataset = self.get_dataset()
        if dataset.map_configuration:
            return dataset.map_configuration
        else:
            return MapConfiguration.objects.get(name="Default Map Configuration")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Ensure a fast COUNT() is used rather than evaluating the queryset
        try:
            total_count = self.object_list.count()
        except Exception:
            total_count = None
        context.update(
            {
                "total_count": total_count,
            }
        )
        return context


class GeoDataSetRuntimeMapView(
    GeoDataSetRuntimePermissionMixin, UserPassesTestMixin, FilteredMapMixin, FilterView
):
    paginate_by = None

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        dataset = self.get_dataset()
        self.get_runtime_adapter().configure_view(self)
        self.object = dataset
        self.map_title = dataset.name
        self.explorer_url = dataset.get_absolute_url()

    def get(self, request, *args, **kwargs):
        adapter = self.get_runtime_adapter()
        if not getattr(adapter, "uses_local_relation", False):
            return super().get(request, *args, **kwargs)
        self.object_list = adapter.get_records(query_params=request.GET)
        context = self.get_context_data(object_list=self.object_list)
        return self.render_to_response(context)

    def test_func(self):
        return decide(self.request.user, "read", self.get_dataset()).allowed

    def get_queryset(self):
        queryset = super().get_queryset()
        if not self.apply_user_visibility_filter:
            return queryset
        return filter_queryset_for_user(queryset, self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        dataset = self.get_dataset()
        adapter = self.get_runtime_adapter()
        is_local_relation = getattr(adapter, "uses_local_relation", False)
        context_update = {
            "object": dataset,
            "dataset": dataset,
            "explorer_url": dataset.get_absolute_url(),
            "public_map_url": dataset.get_map_url(),
            "private_map_url": dataset.get_map_url(),
            "review_map_url": dataset.get_map_url(),
            "table_url": self.add_current_query_params(
                reverse("geodataset-table", kwargs={"pk": dataset.pk})
            ),
        }
        if is_local_relation:
            # A map must not start with a request the GeoJSON endpoint rejects.
            record_count = adapter.get_record_count()
            requires_filter = exceeds_unbounded_geojson_limit(record_count)
            if requires_filter:
                allowed = adapter.get_filter_query_param_names()
                config = context["map_config"]
                config["requiredFeatureFilters"] = sorted(allowed)
                if is_point_collection(adapter):
                    config["coverageUrl"] = reverse(
                        "geodataset-coverage", kwargs={"pk": dataset.pk}
                    )
                    context_update["coverage_record_count"] = record_count
                if not has_bounded_geojson_query_param(
                    self.request, bounded_query_params=allowed
                ):
                    config["loadFeatures"] = False
            filter_form = build_local_relation_filter_form(
                adapter.get_filterable_column_policies(),
                data=self.request.GET or None,
                filter_specs=adapter.get_filter_specs(),
                options_url=self.get_filter_options_url,
                feature_id_fallback=requires_filter,
            )
            context_update["filter"] = SimpleNamespace(form=filter_form)
        context.update(context_update)
        return context


class GeoDataSetRuntimeTableView(
    GeoDataSetRuntimePermissionMixin, UserPassesTestMixin, FilterView
):
    template_name = "maps/geodataset_table.html"
    paginate_by = 50

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.get_runtime_adapter().configure_view(
            self, template_name="maps/geodataset_table.html"
        )

    def get(self, request, *args, **kwargs):
        adapter = self.get_runtime_adapter()
        if not getattr(adapter, "uses_local_relation", False):
            return super().get(request, *args, **kwargs)
        self.object_list = LocalRelationTableRows(
            adapter,
            request.GET,
            feature_id=adapter.get_feature_id_from_query(request.GET),
        )
        context = self.get_context_data(object_list=self.object_list)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        dataset = self.get_dataset()
        adapter = self.get_runtime_adapter()
        is_local_relation = getattr(adapter, "uses_local_relation", False)
        column_policies = self.get_visible_column_policies()
        filter_form = build_local_relation_filter_form(
            adapter.get_filterable_column_policies(),
            data=self.request.GET or None,
            filter_specs=adapter.get_filter_specs() if is_local_relation else None,
            options_url=self.get_filter_options_url,
            feature_id_fallback=is_local_relation
            and exceeds_unbounded_geojson_limit(context["paginator"].count),
        )
        context_update = {
            "dataset": dataset,
            "column_policies": column_policies,
            "table_columns": [
                {
                    "name": policy.column_name,
                    "label": self.get_policy_label(policy),
                }
                for policy in column_policies
            ],
            "table_rows": [
                {
                    "object": obj,
                    "detail_url": reverse(
                        "geodataset-feature-detail",
                        kwargs={"pk": dataset.pk, "feature_pk": obj.pk},
                    ),
                    "values": [
                        self.get_column_value(obj, policy.column_name)
                        for policy in column_policies
                    ],
                }
                for obj in context["object_list"]
            ],
            "explorer_url": dataset.get_absolute_url(),
            "map_url": self.add_current_query_params(dataset.get_map_url()),
            "public_map_url": dataset.get_map_url(),
            "private_map_url": dataset.get_map_url(),
            "review_map_url": dataset.get_map_url(),
            "breadcrumb_module_label": "Maps",
            "breadcrumb_module_url": reverse("maps-explorer"),
            "breadcrumb_section_label": "GeoDatasets",
            "breadcrumb_section_url": reverse("geodataset-list"),
            "breadcrumb_object_label": dataset.name,
            "breadcrumb_object_url": dataset.get_absolute_url(),
            "breadcrumb_action_label": "Table",
            "breadcrumb_page_title": f"{dataset.name} table",
        }
        if is_local_relation:
            context_update.update(
                {
                    "filter": SimpleNamespace(form=filter_form),
                    "result_count": context["paginator"].count,
                    "displayed_result_count": len(context["object_list"]),
                }
            )
        context.update(context_update)
        return context


class GeoDataSetRuntimeFeatureDetailView(
    GeoDataSetRuntimePermissionMixin, UserPassesTestMixin, MapMixin, DetailView
):
    template_name = "maps/geodataset_feature_detail.html"
    pk_url_kwarg = "feature_pk"

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.get_runtime_adapter().configure_view(
            self, template_name="maps/geodataset_feature_detail.html"
        )

    def get_object(self, queryset=None):
        adapter = self.get_runtime_adapter()
        if not getattr(adapter, "uses_local_relation", False):
            return super().get_object(queryset=queryset)
        return adapter.get_record(self.kwargs[self.pk_url_kwarg])

    def get_map_title(self):
        return f"{self.get_dataset().name}: {self.object}"

    def get_region_feature_id(self):
        return self.get_dataset().region_id

    def get_features_feature_id(self):
        # This view shows a single feature, so the features layer is scoped to it.
        return self.kwargs.get(self.pk_url_kwarg)

    def get_map_configuration(self):
        dataset = self.get_dataset()
        if dataset.map_configuration:
            return dataset.map_configuration
        return MapConfiguration.objects.get(name="Default Map Configuration")

    def get_override_params(self):
        params = super().get_override_params()
        adapter = self.get_runtime_adapter()
        if getattr(adapter, "uses_local_relation", False):
            params["load_features"] = True
            params["features_layer_summary_url"] = ""
        return params

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        dataset = self.get_dataset()
        column_policies = self.get_visible_column_policies()
        context.update(
            {
                "object": dataset,
                "dataset": dataset,
                "feature": self.object,
                "field_values": [
                    {
                        "label": self.get_policy_label(policy),
                        "value": self.get_column_value(self.object, policy.column_name),
                    }
                    for policy in column_policies
                ],
                "breadcrumb_module_label": "Maps",
                "breadcrumb_module_url": reverse("maps-explorer"),
                "breadcrumb_section_label": "GeoDatasets",
                "breadcrumb_section_url": reverse("geodataset-list"),
                "breadcrumb_object_label": dataset.name,
                "breadcrumb_object_url": dataset.get_absolute_url(),
                "breadcrumb_action_label": str(self.object),
                "breadcrumb_page_title": f"{dataset.name} feature",
            }
        )
        return context


class GeoDataSetRuntimeFeatureGeoJSONView(
    GeoDataSetRuntimePermissionMixin, UserPassesTestMixin, APIView
):
    authentication_classes = [SessionAuthentication]
    permission_classes = []
    throttle_classes = [GeoJSONAnonThrottle]

    def dispatch(self, request, *args, **kwargs):
        # The visibility check in UserPassesTestMixin runs before DRF
        # authentication, so resolve a valid token user first. Invalid tokens
        # stay anonymous rather than turning public datasets into 401s.
        if not request.user.is_authenticated and "HTTP_AUTHORIZATION" in request.META:
            try:
                token_auth = TokenAuthentication().authenticate(request)
            except AuthenticationFailed:
                token_auth = None
            if token_auth is not None:
                request.user = token_auth[0]
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        adapter = self.get_runtime_adapter()
        if not getattr(adapter, "uses_local_relation", False):
            raise Http404("Dataset does not use a local relation runtime.")
        feature_id = adapter.get_feature_id_from_query(request.GET)
        count = adapter.get_record_count(query_params=request.GET, pk=feature_id)
        rejection_response = get_unbounded_geojson_rejection_response(
            request,
            count,
            bounded_query_params=adapter.get_filter_query_param_names(),
        )
        if rejection_response is not None:
            return rejection_response

        data_version = adapter.get_data_version(query_params=request.GET, pk=feature_id)
        credits = self.get_dataset().get_credits_url()
        credits_url = request.build_absolute_uri(credits) if credits else None
        response = StreamingHttpResponse(
            adapter.stream_geojson_feature_collection(
                query_params=request.GET,
                pk=feature_id,
                credits_url=credits_url,
            ),
            content_type="application/geo+json",
        )
        response["X-Cache-Status"] = "STREAM"
        response["X-Total-Count"] = str(count)
        response["X-Data-Version"] = data_version
        response["Access-Control-Expose-Headers"] = (
            "X-Total-Count, X-Cache-Status, X-Data-Version"
        )
        if credits_url:
            response["Link"] = f'<{credits_url}>; rel="describedby"'
            response["Access-Control-Expose-Headers"] += ", Link"
        return response


@method_decorator(never_cache, name="dispatch")
class GeoDataSetRuntimeCoverageView(
    GeoDataSetRuntimePermissionMixin, UserPassesTestMixin, View
):
    def get(self, request, *args, **kwargs):
        adapter = self.get_runtime_adapter()
        if not is_point_collection(adapter):
            raise Http404("Coverage requires an imported point collection.")
        return JsonResponse(point_coverage(adapter, request.GET.get("bbox")))


class GeoDataSetRuntimeFilterOptionsView(
    GeoDataSetRuntimePermissionMixin, UserPassesTestMixin, View
):
    def get(self, request, *args, **kwargs):
        adapter = self.get_runtime_adapter()
        if not getattr(adapter, "uses_local_relation", False):
            raise Http404("Dataset does not use a local relation runtime.")
        query = request.GET.get("q", "").strip()
        if len(query) > MAX_LOCAL_RELATION_FILTER_SEARCH_LENGTH:
            raise BadRequest("Search term is too long.")
        values = adapter.search_filter_values(kwargs["column"], query)
        return JsonResponse(
            {"results": [{"value": str(value), "text": str(value)} for value in values]}
        )


class GeoDataSetPublishedFilteredMapView(FilteredMapMixin, PublishedObjectFilterView):
    paginate_by = None

    # TODO: Implement method to get the model, so that the create_url can be retrieved from the CRUDUrlsMixin
    def get_create_url(self):
        return None


class GeoDataSetReviewFilteredMapView(FilteredMapMixin, ReviewObjectFilterView):
    paginate_by = None

    # TODO: Implement method to get the model, so that the create_url can be retrieved from the CRUDUrlsMixin
    def get_create_url(self):
        return None


class GeoDataSetPrivateFilteredMapView(FilteredMapMixin, PrivateObjectFilterView):
    paginate_by = None

    # TODO: Implement method to get the model, so that the create_url can be retrieved from the CRUDUrlsMixin
    def get_create_url(self):
        return None


class GeoDataSetUpdateView(UserCreatedObjectUpdateView):
    model = GeoDataset
    form_class = GeoDataSetModelForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs


class GeoDataSetModalDeleteView(UserCreatedObjectModalDeleteView):
    model = GeoDataset


# ----------- GeoDataSet Utils -----------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class GeoDataSetAutocompleteView(UserCreatedObjectAutocompleteView):
    model = GeoDataset


# ----------- Location CRUD---------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class LocationPublishedListView(PublishedObjectFilterView):
    model = Location
    filterset_class = LocationListFilter
    explorer_url = reverse_lazy("maps-explorer")


class LocationPrivateListView(PrivateObjectFilterView):
    model = Location
    filterset_class = LocationListFilter
    explorer_url = reverse_lazy("maps-explorer")


class LocationAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Location


class LocationCreateView(UserCreatedObjectCreateView):
    form_class = LocationModelForm
    permission_required = "maps.add_location"


class LocationDetailView(MapMixin, UserCreatedObjectDetailView):
    model = Location


class LocationUpdateView(UserCreatedObjectUpdateView):
    model = Location
    form_class = LocationModelForm


class LocationModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Location


# ----------- Region CRUD-----------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class RegionPublishedFilterView(PublishedObjectFilterView):
    model = Region
    filterset_class = RegionFilterSet
    explorer_url = reverse_lazy("maps-explorer")

    def get_queryset(self):
        return super().get_queryset().select_related(None).prefetch_related("owner")


class RegionPrivateFilterView(PrivateObjectFilterView):
    model = Region
    filterset_class = RegionFilterSet
    explorer_url = reverse_lazy("maps-explorer")


class RegionMapView(LoginRequiredMixin, MapMixin, FilterView):
    template_name = "region_map.html"
    filterset_class = RegionFilterSet
    map_title = "Regions"
    policy_enforced = True

    def get_queryset(self):
        return filter_queryset_for_user(Region.objects.all(), self.request.user)


class RegionDetailView(MapMixin, UserCreatedObjectDetailView):
    model = Region
    features_layer_api_basename = "api-region"

    def get_region_feature_id(self):
        return self.object.pk

    def get_features_feature_id(self):
        # The region is shown via the region layer (regionId); the features
        # layer is only used for composed-of borders, not a single feature.
        return None

    def get_override_params(self):
        params = super().get_override_params()

        show_composed = self.request.GET.get("show_composed_of") in {"1", "true"}
        if show_composed:
            params["load_features"] = True
            params["features_layer_style"] = {
                "color": "#f49a33",
                "weight": 2,
                "opacity": 1.0,
                "fillColor": "#f49a33",
                "fillOpacity": 0.0,
                "dashArray": "6, 6",
                "lineCap": "round",
                "lineJoin": "round",
                "fillRule": "evenodd",
                "className": "",
                "radius": 3,
            }
        else:
            params["load_features"] = False

        return params

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["region_attribute_values"] = (
            filter_queryset_for_user(
                RegionAttributeValue.objects.filter(region=self.object),
                self.request.user,
            )
            .select_related("property", "unit")
            .order_by("property__name", "-date")
        )
        context["show_composed_of"] = self.request.GET.get("show_composed_of") in {
            "1",
            "true",
        }
        return context

    def post_process_map_config(self, map_config):
        map_config = super().post_process_map_config(map_config)
        show_composed = self.request.GET.get("show_composed_of") in {"1", "true"}
        map_config["showComposedOf"] = show_composed
        if show_composed:
            map_config["composedOfRegionId"] = self.object.pk
        return map_config


class RegionCreateView(UserCreatedObjectCreateView):
    form_class = RegionModelForm
    permission_required = "maps.add_region"


class RegionUpdateView(UserCreatedObjectUpdateView):
    model = Region
    form_class = RegionModelForm


class RegionModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Region


# ----------- Catchment CRUD--------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CatchmentPublishedFilterView(PublishedObjectFilterView):
    model = Catchment
    filterset_class = CatchmentFilterSet
    explorer_url = reverse_lazy("maps-explorer")


class CatchmentPrivateFilterView(PrivateObjectFilterView):
    model = Catchment
    filterset_class = CatchmentFilterSet
    explorer_url = reverse_lazy("maps-explorer")


class CatchmentDetailView(MapMixin, UserCreatedObjectDetailView):
    model = Catchment

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        region = self.object.region
        if region is not None:
            context["region_attribute_values"] = (
                filter_queryset_for_user(
                    RegionAttributeValue.objects.filter(region=region),
                    self.request.user,
                )
                .select_related("property", "unit")
                .order_by("property__name", "-date")
            )
        return context


class CatchmentCreateView(CreateUserObjectMixin, TemplateView):
    template_name = "catchment_create_method_select.html"
    permission_required = "maps.add_catchment"


class CatchmentCreateSelectRegionView(UserCreatedObjectCreateView):
    template_name = "maps/catchment_form.html"
    form_class = CatchmentModelForm
    permission_required = "maps.add_catchment"


class CatchmentCreateDrawCustomView(UserCreatedObjectCreateView):
    template_name = "catchment_draw_form.html"
    form_class = CatchmentCreateDrawCustomForm
    permission_required = "maps.add_catchment"


class CatchmentCreateMergeLauView(UserCreatedObjectCreateView):
    template_name = "catchment_merge_formset.html"
    form = None
    form_class = CatchmentCreateMergeLauForm
    formset = None
    formset_model = Region
    formset_class = RegionMergeFormSet
    formset_form_class = RegionMergeForm
    formset_helper_class = TomSelectFormsetHelper
    formset_factory_kwargs = {"extra": 2}
    permission_required = "maps.add_catchment"

    def get_formset_kwargs(self, **kwargs):
        kwargs["form_kwargs"] = {"user": self.request.user}
        if self.request.method in ("POST", "PUT"):
            kwargs.update({"data": self.request.POST.copy()})
        return kwargs

    def get_formset(self):
        FormSet = formset_factory(
            self.formset_form_class,
            formset=self.formset_class,
            **self.formset_factory_kwargs,
        )
        return FormSet(**self.get_formset_kwargs())

    def get_region_name(self):
        # The region will get the same custom name as the catchment
        if self.object:
            return self.object.name
        return None

    def get_member_regions(self):
        return [
            form["region"]
            for form in self.formset.cleaned_data
            if form.get("region") is not None
        ]

    def create_region_borders(self):
        geoms = [
            form.get("region").borders.geom
            for form in self.formset.cleaned_data
            if form.get("region") is not None
        ]
        if not geoms:
            raise ValueError("Cannot create region borders: no regions selected.")
        new_geom = geoms[0]
        for geom in geoms[1:]:
            new_geom = new_geom.union(geom)
        new_geom.normalize()
        if not isinstance(new_geom, MultiPolygon):
            new_geom = MultiPolygon(new_geom)
        return GeoPolygon.objects.create(geom=new_geom)

    def get_region(self):
        # Called inside the authorized write boundary: owner and audit are
        # attributed to the fresh actor returned by ``authorize_create``.
        region = Region.objects.create(
            name=self.get_region_name(),
            borders=self.create_region_borders(),
            owner=self.request.user,
        )
        region.composed_of.set(self.get_member_regions())
        return region

    def get_context_data(self, **kwargs):
        if "formset" not in kwargs:
            kwargs["formset"] = self.get_formset()
        kwargs["formset_helper"] = self.formset_helper_class()
        return super().get_context_data(**kwargs)

    def form_valid(self, form):
        self.formset = self.get_formset()
        if not self.formset.is_valid():
            return self.form_invalid(form)
        try:
            validate_region_composition(self.get_member_regions())
        except RegionCompositionError as error:
            for message in error.messages:
                form.add_error(None, message)
            return self.form_invalid(form)
        return super().form_valid(form)

    def _call_super_form_valid(self, form):
        # Runs inside the bound create's atomic boundary. The sibling
        # Region (plus its GeoPolygon borders and ``composed_of`` edges)
        # and the catchment linkage used to be written after the boundary
        # with no owner or audit; they are now authorized, referenced, and
        # persisted inside it.
        response = super()._call_super_form_valid(form)
        actor = authorize_create(self.request.user, Region)
        self.request.user = actor
        validate_references(actor, {"composed_of": self.get_member_regions()})
        region = self.get_region()
        record_creation(actor, region)
        self.object.region = region
        self.object.type = "custom"
        self.object.save(update_fields=("region", "type"))
        return response


class CatchmentUpdateView(UserCreatedObjectUpdateView):
    model = Catchment
    form_class = CatchmentModelForm


class CatchmentModalDeleteView(UserCreatedObjectModalDeleteView):
    model = Catchment
    include_scope_in_redirect = True


# ----------- Catchment utilities---------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CatchmentAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Catchment
    geodataset_model_name = None
    # Matches a region's own catchment and the catchments created inside it.
    IN_REGION_LOOKUP = "in_region"
    filter_lookups = (f"region__{IN_REGION_LOOKUP}", "region__name")

    def filter_by_lookup(self, queryset, lookup, value):
        if _tomselect_lookup_name(lookup) == self.IN_REGION_LOOKUP:
            return queryset.filter(Q(region_id=value) | Q(parent_region_id=value))
        return super().filter_by_lookup(queryset, lookup, value)

    def get_region(self):
        try:
            return GeoDataset.objects.get(model_name=self.geodataset_model_name).region
        except GeoDataset.DoesNotExist:
            return None

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.geodataset_model_name:
            region = self.get_region()
            if region is None:
                return queryset.none()
            queryset = queryset.filter(region__borders__geom__within=region.geom)
        return queryset


# ----------- Region Utils ---------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


# The picker label is annotated under an alias because Django assigns
# annotations onto model instances, which fails on the read-only
# ``display_name`` property when a form validates a selected value.
DISPLAY_LABEL_ALIAS = "display_label"


def expose_display_name(results):
    for item in results:
        item["display_name"] = item.pop(DISPLAY_LABEL_ALIAS, None)
    return results


class RegionAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Region
    search_lookups = ["name__icontains", "name_en__icontains"]
    value_fields = ["id", DISPLAY_LABEL_ALIAS, "name"]

    def hook_queryset(self, queryset):
        """Offer each territory once even while several NUTS vintages are held.

        A NUTS region of another vintage is the same territory under another
        code, and the two are indistinguishable in a picker.
        """
        queryset = (
            super()
            .hook_queryset(queryset)
            .annotate(
                **{DISPLAY_LABEL_ALIAS: Coalesce(NullIf("name_en", Value("")), "name")}
            )
        )
        vintage = NutsVintage.default()
        if vintage is None:
            return queryset
        return queryset.exclude(
            Q(nutsregion__isnull=False) & ~Q(nutsregion__version=vintage)
        )

    def hook_prepare_results(self, results):
        return expose_display_name(results)


class NutsRegionAutocompleteView(UserCreatedObjectAutocompleteView):
    model = NutsRegion
    # Lookups that cannot take a search term (an id, an integer level) make
    # django-tomselect drop the whole search and list everything instead.
    search_lookups = [
        "name__icontains",
        "name_latn__icontains",
        "name_en__icontains",
        "nuts_id__icontains",
    ]
    value_fields = [
        "id",
        DISPLAY_LABEL_ALIAS,
        "name_latn",
        "levl_code",
        "parent_id",
        "nuts_id",
    ]

    def hook_queryset(self, queryset):
        """Offer each territory once, from the vintage the map is showing."""
        queryset = super().hook_queryset(queryset)
        return queryset.in_vintage(NutsVintage.from_request(self.request)).annotate(
            **{
                DISPLAY_LABEL_ALIAS: Coalesce(
                    NullIf("name_en", Value("")),
                    NullIf("name_latn", Value("")),
                    NullIf("nuts_name", Value("")),
                    "name",
                )
            }
        )

    def hook_prepare_results(self, results):
        return expose_display_name(results)

    def apply_filters(self, queryset):
        # Check for ancestor filtering (nuts_id prefix matching)
        # When ancestor is provided, skip the standard filter_by (parent_id) logic
        # since we're filtering by ancestor instead of immediate parent
        ancestor_nuts_id = self.request.GET.get("ancestor")
        if ancestor_nuts_id:
            return queryset.filter(nuts_id__startswith=ancestor_nuts_id)

        filter_pairs = get_tomselect_filter_pairs(self)
        if not filter_pairs:
            return queryset

        for lookup, value in filter_pairs:
            if not value:
                continue

            try:
                dependent_field, _dependent_field_lookup = lookup.split("__", 1)
                levl_code = int(dependent_field.split("_")[-1]) + 1
            except (IndexError, ValueError):
                continue

            return queryset.filter(levl_code=levl_code, parent_id=value)

        return queryset


class NutsRegionLevel0AutocompleteView(NutsRegionAutocompleteView):
    def hook_queryset(self, queryset):
        return super().hook_queryset(queryset).filter(levl_code=0)


class NutsRegionLevel1AutocompleteView(NutsRegionAutocompleteView):
    def hook_queryset(self, queryset):
        return super().hook_queryset(queryset).filter(levl_code=1)


class NutsRegionLevel2AutocompleteView(NutsRegionAutocompleteView):
    def hook_queryset(self, queryset):
        return super().hook_queryset(queryset).filter(levl_code=2)


class NutsRegionLevel3AutocompleteView(NutsRegionAutocompleteView):
    def hook_queryset(self, queryset):
        return super().hook_queryset(queryset).filter(levl_code=3)


class RegionOfLauAutocompleteView(UserCreatedObjectAutocompleteView):
    model = Region
    search_lookups = [
        "name__icontains",
        "name_en__icontains",
        "lauregion__lau_id__contains",
    ]
    value_fields = ["name", "name_en", "lauregion__lau_id", "lauregion__lau_name"]

    def hook_queryset(self, queryset):
        """
        Filter Regions to only show those that have a corresponding LAU Region.
        """
        return queryset.filter(
            pk__in=Subquery(
                selectable_current_lau_regions(self.request.user).values("pk")
            )
        )

    def hook_prepare_results(self, results):
        """
        Customize the display label to include the LAU ID code, similar to
        LauRegion.__str__ method: f"{self.display_name} ({self.lau_id})"
        """
        for item in results:
            # Get the LAU ID from the related LauRegion object
            lau_id = item.get("lauregion__lau_id")
            lau_name = (
                item.get("name_en")
                or item.get("lauregion__lau_name")
                or item.get("name")
            )
            item["text"] = f"{lau_name} ({lau_id})"
        return results


class RegionPropertyAutocompleteView(UserCreatedObjectAutocompleteView):
    model = RegionProperty


# ----------- NutsRegions ----------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CatchmentRegionGeometryAPI(APIView):
    """
    Similar to RegionGeometryAPI. Instead of taking the id of the requested region, this takes a catchment id as input
    and returns the geometry of the associated Region.
    """

    policy_enforced = True
    permission_classes = [AllowAny]

    @staticmethod
    def get(request, *args, **kwargs):
        if "pk" in request.query_params:
            try:
                # select_related needed for geometry serialization
                catchment = filter_queryset_for_user(
                    Catchment.objects.select_related("region", "region__borders"),
                    request.user,
                ).get(pk=request.query_params.get("pk"))
            except (Catchment.DoesNotExist, ValueError, TypeError) as err:
                raise NotFound(
                    "A catchment with the provided id does not exist."
                ) from err
            regions = filter_queryset_for_user(
                Region.objects.select_related("borders").filter(catchment=catchment),
                request.user,
            )
            serializer = RegionGeoFeatureModelSerializer(regions, many=True)
            return JsonResponse({"geoJson": serializer.data})

        return JsonResponse({})


class CatchmentRegionSummaryAPIView(APIView):
    policy_enforced = True
    permission_classes = [AllowAny]

    @staticmethod
    def get(request, *args, **kwargs):
        if "pk" in request.query_params:
            try:
                catchment = filter_queryset_for_user(
                    Catchment.objects.all(), request.user
                ).get(pk=request.query_params.get("pk"))
            except (Catchment.DoesNotExist, ValueError, TypeError) as err:
                raise NotFound(
                    "A catchment with the provided id does not exist."
                ) from err
            region = (
                filter_queryset_for_user(Region.objects.all(), request.user)
                .filter(pk=catchment.region_id)
                .first()
            )
            if region is None:
                return Response({})

            try:
                region = region.nutsregion
                serializer = NutsRegionSummarySerializer(
                    region, field_labels_as_keys=True, context={"request": request}
                )
                return Response({"summaries": [serializer.data]})
            except Region.nutsregion.RelatedObjectDoesNotExist:
                pass

            try:
                region = catchment.region.lauregion
                serializer = LauRegionSummarySerializer(
                    region, field_labels_as_keys=True, context={"request": request}
                )
                return Response({"summaries": [serializer.data]})
            except Region.lauregion.RelatedObjectDoesNotExist:
                pass

        return Response({})


# ----------- NUTS Map -------------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class NutsRegionPublishedMapView(GeoDataSetPublishedFilteredMapView):
    model = NutsRegion
    model_name = "NutsRegion"
    template_name = "nuts_region_map.html"
    filterset_class = NutsRegionFilterSet
    features_layer_api_basename = "api-nuts-region"
    map_title = "NUTS Regions"


class BasePedigreeAPI(APIView):
    """Shared validation and traversal helpers for the pedigree option APIs."""

    policy_enforced = True
    permission_classes = [AllowAny]

    @staticmethod
    def validate_params(request, object_label):
        if "id" not in request.query_params:
            raise ParseError(
                f'Query parameter "id" missing. Must provide valid {object_label}.'
            )
        if "direction" not in request.query_params or request.query_params[
            "direction"
        ] not in ("children", "parents"):
            raise ParseError(
                'Missing or wrong query parameter "direction". Options: "parents", "children"'
            )
        return request.query_params["direction"]

    @staticmethod
    def traverse_children(instance, serializer_cls, user, prefetch=None):
        data = {}
        for lvl in range(instance.levl_code + 1, 4):
            qs = filter_queryset_for_user(
                NutsRegion.objects.filter(
                    levl_code=lvl,
                    nuts_id__startswith=instance.nuts_id,
                    version=instance.version_id,
                ),
                user,
            )
            if prefetch:
                qs = qs.prefetch_related(prefetch)
            data[f"id_level_{lvl}"] = serializer_cls(qs, many=True).data
        return data

    @staticmethod
    def traverse_parents(instance, serializer_cls, user):
        data = {}
        for lvl in range(instance.levl_code - 1, -1, -1):
            if instance.parent_id is None:
                break
            instance = (
                filter_queryset_for_user(NutsRegion.objects.all(), user)
                .filter(pk=instance.parent_id)
                .first()
            )
            if instance is None:
                break
            data[f"id_level_{lvl}"] = serializer_cls(instance).data
        return data


class NutsRegionPedigreeAPI(BasePedigreeAPI):
    """
    This API is used to reduce options in select widgets of filters. It returns only the ID and name of the
    region and not the geometry.
    """

    @staticmethod
    def get(request):
        direction = BasePedigreeAPI.validate_params(request, "id of NUTS region")
        try:
            instance = filter_queryset_for_user(
                NutsRegion.objects.all(), request.user
            ).get(id=request.query_params["id"])
        except NutsRegion.DoesNotExist as err:
            raise NotFound(
                "A NUTS region with the provided id does not exist."
            ) from err

        if direction == "children":
            data = BasePedigreeAPI.traverse_children(
                instance, NutsRegionOptionSerializer, request.user
            )
        else:
            data = BasePedigreeAPI.traverse_parents(
                instance, NutsRegionOptionSerializer, request.user
            )
        return Response(data)


class NutsAndLauCatchmentPedigreeAPI(BasePedigreeAPI):
    """
    This API is used to reduce options in select widgets of filters. It returns only the ID and name of the
    region and not the geometry.
    """

    @staticmethod
    def get(request):
        direction = BasePedigreeAPI.validate_params(request, "catchment id")
        try:
            catchment = filter_queryset_for_user(
                Catchment.objects.all(), request.user
            ).get(id=request.query_params["id"])
            instance = filter_queryset_for_user(
                NutsRegion.objects.all(), request.user
            ).get(pk=catchment.region_id)
            instance = instance.region_ptr.nutsregion
        except (Catchment.DoesNotExist, NutsRegion.DoesNotExist, AttributeError) as err:
            raise NotFound(
                "A NUTS region with the provided id does not exist."
            ) from err

        if direction == "children":
            # Prefetch needed: serializer accesses region_ptr.catchment_set in get_id
            data = BasePedigreeAPI.traverse_children(
                instance,
                NutsRegionCatchmentOptionSerializer,
                request.user,
                prefetch="region_ptr__catchment_set",
            )
            data["id_level_4"] = []
            if instance.levl_code == 3:
                # Prefetch needed: serializer accesses region_ptr.catchment_set
                qs = filter_queryset_for_user(
                    LauRegion.objects.filter(nuts_parent=instance), request.user
                ).prefetch_related("region_ptr__catchment_set")
                data["id_level_4"] = LauRegionOptionSerializer(qs, many=True).data
        else:
            data = BasePedigreeAPI.traverse_parents(
                instance, NutsRegionCatchmentOptionSerializer, request.user
            )
        return Response(data)


# ----------- Region Attribute Value CRUD ------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class RegionAttributeValueCreateView(UserCreatedObjectCreateView):
    form_class = RegionAttributeValueModelForm
    permission_required = "maps.add_regionattributevalue"


class RegionAttributeValueModalCreateView(UserCreatedObjectModalCreateView):
    form_class = RegionAttributeValueModalModelForm
    permission_required = "maps.add_regionattributevalue"


class RegionAttributeValueDetailView(UserCreatedObjectDetailView):
    model = RegionAttributeValue


class RegionAttributeValueModalDetailView(UserCreatedObjectModalDetailView):
    model = RegionAttributeValue


class RegionAttributeValueUpdateView(UserCreatedObjectUpdateView):
    model = RegionAttributeValue
    form_class = RegionAttributeValueModelForm


class RegionAttributeValueModalUpdateView(UserCreatedObjectModalUpdateView):
    model = RegionAttributeValue
    form_class = RegionAttributeValueModalModelForm


class RegionAttributeValueModalDeleteView(UserCreatedObjectModalDeleteView):
    model = RegionAttributeValue

    def get_success_url(self):
        return reverse("region-detail", kwargs={"pk": self.object.region.pk})


class RegionChildCatchmentOptions(OwnedObjectModelSelectOptionsView):
    model = Catchment


class ClearGeojsonCacheView(UserPassesTestMixin, View):
    def test_func(self):
        return is_admin(self.request.user)

    def get(self, request, *args, **kwargs):
        pattern = request.GET.get("pattern", "*")
        clear_geojson_cache_pattern(pattern)
        return JsonResponse(
            {
                "status": "success",
                "message": f"Cache cleared with pattern: {pattern}",
            }
        )
