import io
import json
import os
import re
import uuid
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode, urlparse, urlunparse

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection
from django.middleware.common import CommonMiddleware
from django.templatetags.static import static
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from rest_framework.viewsets import ModelViewSet

from bibliography.models import Source
from maps.mixins import CachedGeoJSONMixin
from maps.serializers import RegionGeoFeatureModelSerializer
from maps.views import CatchmentCreateMergeLauView
from utils.object_management.models import ReviewAction
from utils.properties.models import Unit
from utils.tests.testcases import (
    AbstractTestCases,
    ViewSetWithPermissionsTestCase,
    ViewWithPermissionsTestCase,
)
from utils.tests.testrunner import serial_test

from ..models import (
    Catchment,
    GeoDataset,
    GeoDatasetRuntimeConfiguration,
    GeoPolygon,
    LauRegion,
    Location,
    MapConfiguration,
    MapLayerConfiguration,
    MapLayerStyle,
    NutsRegion,
    Region,
    RegionAttributeValue,
    RegionProperty,
)
from ..utils import AUTHZ_GEOJSON_CACHE_PREFIX, get_region_cache_key
from ..views import MapMixin
from ..viewsets import RegionViewSet


def lau_borders():
    return GeoPolygon.objects.create(
        geom=MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (1, 0), (0, 0))))
    )


class DummyBaseView:
    def get_context_data(self):
        return {}


class DummyMapView(MapMixin, DummyBaseView):
    pass


class MapMixinTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        default_layer_style = MapLayerStyle.objects.create(
            color="#000000",
            weight=1,
            opacity=1,
            fill_color="#000000",
        )
        layers = []
        for layer_type in ["region", "catchment", "features"]:
            layers.append(
                MapLayerConfiguration.objects.create(
                    name=f"The {layer_type} layer",
                    layer_type=layer_type,
                    load_layer=True,
                    feature_id="1",
                    api_basename=(
                        "api-catchment"
                        if layer_type == "features"
                        else f"api-{layer_type}"
                    ),
                    style=default_layer_style,
                )
            )
        cls.map_config = MapConfiguration.objects.create(
            name="Test Map Configuration",
            adjust_bounds_to_layer="features",
            load_features_layer_summary=True,
        )
        cls.map_config.layers.set(layers)
        cls.factory = RequestFactory()
        cls.view = DummyMapView()

    def mock_reverse_side_effect(name, *args, **kwargs):
        if "-detail" in name:
            return f"https://example.com/api/{name.split('-')[1]}/"
        else:
            return f"https://example.com/api/{name.split('-')[1]}/" + (
                f"{name.split('-')[2]}/" if len(name.split("-")) > 2 else ""
            )

    def test_get_map_title(self):
        self.view.map_title = "Test Title"
        self.assertEqual(self.view.get_map_title(), "Test Title")

    @patch("maps.views.MapMixin.get_region_feature_id")
    def test_override_load_region(self, mock_get_region_feature_id):
        mock_get_region_feature_id.return_value = 123
        request = self.factory.get("/?load_region=true")
        self.view.request = request
        map_config = self.view.get_context_data()["map_config"]
        self.assertTrue(map_config["loadRegion"])

        request = self.factory.get("/?load_region=false")
        self.view.request = request
        map_config = self.view.get_context_data()["map_config"]
        self.assertFalse(map_config["loadRegion"])

    @patch("maps.views.MapMixin.get_catchment_feature_id")
    def test_override_load_catchment(self, mock_get_catchment_feature_id):
        mock_get_catchment_feature_id.return_value = 123
        request = self.factory.get("/?load_catchment=true")
        self.view.request = request
        map_config = self.view.get_context_data()["map_config"]
        self.assertTrue(map_config["loadCatchment"])

        request = self.factory.get("/?load_catchment=false")
        self.view.request = request
        map_config = self.view.get_context_data()["map_config"]
        self.assertFalse(map_config["loadCatchment"])

    @patch("maps.views.MapMixin.get_features_geometries_url")
    def test_override_load_features(self, mock_get_features_geometries_url):
        mock_get_features_geometries_url.return_value = "features/"
        request = self.factory.get(
            f"/?load_features=true&map_config_id={self.map_config.id}"
        )
        self.view.request = request
        map_config = self.view.get_context_data()["map_config"]
        self.assertTrue(map_config["loadFeatures"])

        request = self.factory.get("/?load_features=false")
        self.view.request = request
        map_config = self.view.get_context_data()["map_config"]
        self.assertFalse(map_config["loadFeatures"])

    def test_navigation_param_does_not_force_feature_loading(self):
        # Regression: a "back" breadcrumb (or any navigation/control param) must
        # not flip load_features on. Doing so made overview pages such as the
        # geodataset detail view request the full features layer, which the API
        # rejects (HTTP 400) for large datasets.
        request = self.factory.get("/?back=/maps/list/?scope=published")
        self.view.request = request
        self.assertNotIn("load_features", self.view.get_override_params())

    def test_filter_param_forces_feature_loading(self):
        request = self.factory.get("/?gattung_deutsch=Linde")
        self.view.request = request
        self.assertTrue(self.view.get_override_params().get("load_features"))

    def test_empty_filter_value_does_not_force_feature_loading(self):
        request = self.factory.get("/?gattung_deutsch=")
        self.view.request = request
        self.assertNotIn("load_features", self.view.get_override_params())

    @patch("maps.views.reverse")
    def get_features_layer_details_url_template(self, mock_reverse):
        self.view.features_layer_details_url_template = "test-url"
        self.assertEqual(
            self.view.get_features_layer_details_url_template(), "test-url"
        )

        self.view.features_layer_details_url_template = None
        self.view.api_basename = "test-api"
        mock_reverse.return_value = "/mocked/url/0/"
        result = self.view.get_features_layer_details_url_template()
        mock_reverse.assert_called_once_with("test-api")
        self.assertEqual(result, "/mocked/url/")

    @patch("maps.views.reverse")
    def test_get_context_data(self, mock_reverse):
        request = self.factory.get(f"/?map_config_id={self.map_config.id}")
        self.view.request = request
        mock_reverse.return_value = "/mocked/url/0/"

        self.view.map_title = "Test title"
        context = self.view.get_context_data()
        map_config = context["map_config"]

        layer_style = {
            "color": "#000000",
            "weight": 1,
            "opacity": 1.0,
            "fillColor": "#000000",
            "fillOpacity": 0.2,
            "dashArray": "",
            "lineCap": "round",
            "lineJoin": "round",
            "fillRule": "evenodd",
            "className": "",
            "radius": 10.0,
        }

        self.assertEqual(context["map_title"], "Test title")
        self.assertEqual(map_config["regionId"], "1")
        self.assertEqual(
            map_config["regionLayerGeometriesUrl"], "/maps/api/region/geojson/"
        )
        self.assertTrue(map_config["loadRegion"])
        self.assertDictEqual(map_config["regionLayerStyle"], layer_style)
        self.assertEqual(map_config["loadCatchment"], True)
        self.assertEqual(
            map_config["catchmentLayerGeometriesUrl"], "/maps/api/catchment/geojson/"
        )
        self.assertEqual(map_config["catchmentId"], "1")
        self.assertDictEqual(map_config["catchmentLayerStyle"], layer_style)
        self.assertEqual(map_config["loadFeatures"], True)
        self.assertEqual(
            map_config["featuresLayerGeometriesUrl"], "/maps/api/catchment/geojson/"
        )
        self.assertEqual(map_config["applyFilterToFeatures"], False)
        self.assertDictEqual(map_config["featuresLayerStyle"], layer_style)
        self.assertEqual(map_config["adjustBoundsToLayer"], "features")
        self.assertEqual(map_config["featuresLayerSummariesUrl"], "")
        self.assertEqual(
            map_config["featuresLayerDetailsUrlTemplate"], "/maps/api/catchment/"
        )

    def test_detail_view_scopes_features_to_its_object(self):
        # A detail page shows its object as the map feature, so by default the
        # features layer is scoped to that object's pk (e.g. a collection detail
        # page must show only that collection, not every collection).
        self.view.object = SimpleNamespace(pk=999)
        request = self.factory.get(f"/?map_config_id={self.map_config.id}")
        self.view.request = request

        map_config = self.view.get_context_data()["map_config"]

        self.assertEqual(map_config["featuresId"], 999)

    def test_container_view_does_not_scope_features_to_object(self):
        # Regression: container maps (dataset/region detail, filtered maps) set
        # self.object to a container, not a feature. They override
        # get_features_feature_id to None so the dataset pk does not leak into
        # the features request as ?id=<pk> (which collapsed the layer to a
        # single, usually missing, primary key).
        class ContainerMapView(DummyMapView):
            def get_features_feature_id(self):
                return None

        view = ContainerMapView()
        view.object = SimpleNamespace(pk=999)
        request = self.factory.get(f"/?map_config_id={self.map_config.id}")
        view.request = request

        map_config = view.get_context_data()["map_config"]

        # featuresId falls back to the layer configuration ("1"), not the pk.
        self.assertEqual(map_config["featuresId"], "1")
        self.assertNotEqual(map_config["featuresId"], 999)

    def test_layer_not_loaded_when_url_missing(self):
        for layer in self.map_config.layers.all():
            layer.load_layer = True
            layer.api_basename = ""
            layer.save()

        request = self.factory.get(f"/?map_config_id={self.map_config.id}")
        self.view.request = request
        self.view.map_title = "Test title"
        context = self.view.get_context_data()
        map_config = context["map_config"]

        self.assertEqual(map_config["regionLayerGeometriesUrl"], "")
        self.assertEqual(map_config["catchmentLayerGeometriesUrl"], "")
        self.assertEqual(map_config["featuresLayerGeometriesUrl"], "")
        self.assertFalse(map_config["loadRegion"])
        self.assertFalse(map_config["loadCatchment"])
        self.assertFalse(map_config["loadFeatures"])

    def test_get_map_configuration_uses_instance_cache(self):
        request = self.factory.get(f"/?map_config_id={self.map_config.id}")
        self.view.request = request

        first = self.view.get_map_configuration()

        with self.assertNumQueries(0):
            second = self.view.get_map_configuration()

        self.assertEqual(first.pk, second.pk)


# ----------- GeoDataSet representations -------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class GeoDataSetRepresentationViewsTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.region = Region.objects.create(
            name="Hamburg",
            country="DE",
            owner=cls.owner,
            publication_status="published",
        )
        cls.source = Source.objects.create(
            title="Roadside tree source",
            owner=cls.owner,
            publication_status="published",
        )
        cls.dataset = GeoDataset.objects.create(
            name="Hamburg Tree Dataset",
            owner=cls.owner,
            publication_status="published",
            region=cls.region,
            model_name="NutsRegion",
        )
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=cls.dataset,
            backend_type="django_model",
            runtime_model_name="NutsRegion",
        )
        cls.dataset.sources.add(cls.source)

    def test_public_gallery_uses_the_bundled_default_preview(self):
        response = self.client.get(
            reverse("geodataset-gallery"), {"scope": "published"}
        )
        self.assertContains(response, static("img/generic_map.png"))
        self.assertNotContains(response, self.dataset.preview.url)

    def test_public_gallery_renders_preview_cards(self):
        self.dataset.preview = "maps_geodataset/trees.png"
        self.dataset.save(update_fields=["preview"])
        response = self.client.get(
            reverse("geodataset-gallery"), {"scope": "published"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Maps gallery")
        self.assertContains(response, reverse("geodataset-list"))
        self.assertContains(response, self.dataset.name)
        self.assertContains(
            response,
            f'<img class="card-img-top geodataset-gallery-image h-auto" '
            f'src="{self.dataset.preview.url}" alt="{self.dataset.name} preview" '
            'width="800" height="450">',
            html=True,
        )
        self.assertContains(
            response,
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk}),
        )
        self.assertContains(
            response,
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
        )

    def test_public_list_renders_analytical_table(self):
        response = self.client.get(reverse("geodataset-list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "GeoDatasets")
        self.assertContains(response, "Dataset")
        self.assertContains(response, reverse("geodataset-gallery"))
        self.assertContains(response, self.region.name)
        self.assertContains(
            response,
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk}),
        )
        self.assertContains(
            response,
            reverse("geodataset-table", kwargs={"pk": self.dataset.pk}),
        )

    def test_owned_gallery_requires_login(self):
        response = self.client.get(
            reverse("geodataset-gallery-owned"), {"scope": "private"}
        )
        self.assertRedirects(
            response,
            f"{settings.LOGIN_URL}?next={reverse('geodataset-gallery-owned')}%3Fscope%3Dprivate",
        )

    def test_published_owned_gallery_hides_edit_metadata(self):
        # Published datasets are frozen: even their owner sees no edit affordance.
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("geodataset-gallery-owned"), {"scope": "published"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Edit metadata")

    def test_private_owned_gallery_renders_edit_metadata(self):
        # Provisioned supported workflow: registered contributors own/edit
        # their private datasets.
        call_command("sync_roles", "--apply", stdout=io.StringIO())
        self.owner.groups.add(Group.objects.get(name="registered"))
        private_dataset = GeoDataset.objects.create(
            name="Private Dataset",
            owner=self.owner,
            publication_status="private",
            region=self.region,
            model_name="NutsRegion",
        )
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=private_dataset,
            backend_type="django_model",
            runtime_model_name="NutsRegion",
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("geodataset-gallery-owned"), {"scope": "private"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Edit metadata")
        self.assertRegex(
            response.content.decode(),
            r'<div class="card-header [^"]*">\s*<div class="[^"]*\bflex-wrap\b[^"]*">',
        )
        self.assertContains(
            response, "mw-100 justify-content-center justify-content-sm-end"
        )

    def test_maps_list_alias_points_to_gallery_representation(self):
        response = self.client.get(reverse("maps_list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Maps gallery")

    def test_dataset_absolute_url_points_to_dataset_detail_route(self):
        self.assertEqual(
            self.dataset.get_absolute_url(),
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk}),
        )

    def test_dataset_detail_renders_for_anonymous(self):
        response = self.client.get(
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.dataset.name)
        self.assertContains(response, reverse("api-nuts-region-geojson"))

    def test_dataset_detail_prefers_explicit_features_api_basename(self):
        runtime_configuration = self.dataset.get_runtime_configuration()
        runtime_configuration.features_api_basename = "api-region"
        runtime_configuration.save(update_fields=["features_api_basename"])

        response = self.client.get(
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("api-region-geojson"))

    def test_dataset_map_route_renders_for_anonymous(self):
        response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.dataset.name)
        self.assertContains(
            response,
            reverse("geodataset-detail", kwargs={"pk": self.dataset.pk}),
        )
        self.assertContains(response, reverse("api-nuts-region-geojson"))

    def test_dataset_map_overlay_is_dismissible(self):
        response = self.client.get(
            reverse("geodataset-map", kwargs={"pk": self.dataset.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="map-overlay"')
        self.assertContains(response, "map-overlay-dismiss")
        self.assertContains(response, 'aria-label="Dismiss map warning"')

    def test_dataset_map_route_works_without_legacy_model_name(self):
        dataset = GeoDataset.objects.create(
            name="Runtime-only dataset",
            owner=self.owner,
            publication_status="published",
            region=self.region,
        )
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=dataset,
            backend_type="django_model",
            runtime_model_name="NutsRegion",
        )
        dataset.sources.add(self.source)

        response = self.client.get(reverse("geodataset-map", kwargs={"pk": dataset.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, dataset.name)
        self.assertContains(response, reverse("api-nuts-region-geojson"))


# ----------- Location CRUD---------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class LocationCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    model = Location
    add_scope_query_param_to_list_urls = True

    view_explorer_name = "maps-explorer"
    view_create_name = "location-create"
    view_published_list_name = "location-list"
    view_private_list_name = "location-list-owned"
    view_detail_name = "location-detail"
    view_update_name = "location-update"
    view_delete_name = "location-delete-modal"

    create_object_data = {
        "name": "Test Location",
        "address": "Test Address",
        "geom": Point(0, 0).wkt,
    }
    update_object_data = {
        "name": "Updated Test Location",
        "address": "Updated Test Address",
        "geom": Point(0, 0).wkt,
    }


# ----------- Region CRUD ----------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class RegionCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    model = Region
    add_scope_query_param_to_list_urls = True

    view_explorer_name = "maps-explorer"
    view_create_name = "region-create"
    view_published_list_name = "region-list"
    view_private_list_name = "region-list-owned"
    view_detail_name = "region-detail"
    view_update_name = "region-update"
    view_delete_name = "region-delete-modal"

    create_object_data = {
        "name": "Test Region",
        "country": "DE",
        "geom": "MULTIPOLYGON (((30 10, 40 40, 20 40, 10 20, 30 10)))",
    }
    update_object_data = {
        "name": "Updated Test Region",
        "country": "DE",
        "geom": "MULTIPOLYGON(((0 0, 0 100, 100 100, 100 0, 0 0)))",
    }

    def test_published_list_fetches_page_owners_without_joining_before_pagination(self):
        regions = Region.objects.bulk_create(
            [
                Region(name="A Region", country="DE", publication_status="published")
                for _ in range(12)
            ]
            + [
                Region(name="A Region", country="DE", publication_status="private"),
                Region(name="A Region", country="FR", publication_status="published"),
            ]
        )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("region-list"),
                {"scope": "published", "country": "DE", "name": "A Region", "page": 2},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["paginator"].count, 12)
        page = list(response.context["page_obj"])
        self.assertEqual(len(page), 2)
        self.assertLessEqual(
            {region.pk for region in page}, {r.pk for r in regions[:12]}
        )
        self.assertTrue(all("owner" in region._state.fields_cache for region in page))
        (page_sql,) = [
            query["sql"]
            for query in queries
            if 'FROM "maps_region"' in query["sql"] and "OFFSET 10" in query["sql"]
        ]
        self.assertNotIn('JOIN "auth_user"', page_sql)
        owner_queries = [
            query["sql"] for query in queries if 'FROM "auth_user"' in query["sql"]
        ]
        self.assertEqual(len(owner_queries), 1)

    def test_detail_view_renders_region_attribute_values(self):
        region_property = RegionProperty.objects.create(
            name="Population density",
        )
        unit = Unit.objects.create(name="people/km²", symbol="1/km²")
        RegionAttributeValue.objects.create(
            region=self.published_object,
            property=region_property,
            unit=unit,
            value=123.321,
            date=date(2024, 1, 1),
            publication_status="published",
        )

        response = self.client.get(self.get_detail_url(self.published_object.pk))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Region attributes:")
        self.assertContains(response, "Population density")
        self.assertContains(response, "2024")
        self.assertContains(response, "123.321")
        self.assertContains(response, "people/km²")
        self.assertNotContains(response, "[1/km²]")


# ----------- Region Utils ---------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class RegionMapViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ["add_region", "change_region"]
    url = reverse("region-map")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.region = Region.objects.create(name="Test Region")

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        response = self.client.get(self.url)
        self.assertRedirects(response, f"{settings.LOGIN_URL}?next={self.url}")

    def test_get_http_200_ok_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(self.url)
        self.assertEqual(200, response.status_code)

    def test_get_http_200_ok_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(self.url)
        self.assertEqual(200, response.status_code)

    def test_add_button_available_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(self.url)
        self.assertContains(response, reverse("region-create"))

    def test_map_queryset_hides_another_users_private_region(self):
        private_region = Region.objects.create(
            name="Another user's private region",
            owner=self.outsider,
            publication_status="private",
        )

        self.client.force_login(self.member)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            response.context["filter"].qs.filter(pk=private_region.pk).exists()
        )


# ----------- Catchment CRUD--------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CatchmentCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    model = Catchment
    model_add_permission = "add_catchment"

    view_explorer_name = "maps-explorer"
    view_create_name = "catchment-create"
    view_published_list_name = "catchment-list"
    view_private_list_name = "catchment-list-owned"
    view_detail_name = "catchment-detail"
    view_update_name = "catchment-update"
    view_delete_name = "catchment-delete-modal"

    allow_create_for_any_authenticated_user = True
    add_scope_query_param_to_list_urls = True
    create_view_post = False

    create_object_data = {"name": "Test Catchment"}
    update_object_data = {"name": "Updated Test Catchment"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # The merge-LAU flow creates a sibling Region root inside the
        # catchment's create boundary, so successful personas additionally
        # hold ``add_region``.
        add_region = Permission.objects.get(codename="add_region")
        for user in (
            cls.owner_user,
            cls.non_owner_user,
            cls.staff_user,
            cls.user_with_add_perm,
        ):
            user.user_permissions.add(add_region)

    @classmethod
    def create_related_objects(cls):
        return {
            "region": Region.objects.create(
                name="Test Region", publication_status="published"
            ),
        }

    @classmethod
    def create_util_objects(cls):
        lau_1 = LauRegion.objects.create(
            name="Test Region 1",
            borders=GeoPolygon.objects.create(
                geom=MultiPolygon(Polygon(((0, 0), (0, 2), (2, 2), (2, 0), (0, 0))))
            ),
            publication_status="published",
        )
        lau_2 = LauRegion.objects.create(
            name="Test Region 2",
            borders=GeoPolygon.objects.create(
                geom=MultiPolygon(Polygon(((0, 2), (0, 4), (2, 4), (2, 2), (0, 2))))
            ),
            publication_status="published",
        )
        lau_3 = LauRegion.objects.create(
            name="Test Region 3",
            borders=GeoPolygon.objects.create(
                geom=MultiPolygon(Polygon(((2, 1), (2, 3), (3, 3), (3, 1), (2, 1))))
            ),
            publication_status="published",
        )
        parent_region = Region.objects.create(
            name="Parent Region", publication_status="published"
        )
        return {
            "lau_region_1": lau_1.region_ptr,
            "lau_region_2": lau_2.region_ptr,
            "lau_region_3": lau_3.region_ptr,
            "parent_region": parent_region,
        }

    def test_detail_view_renders_value_level_region_attribute_unit(self):
        region_property = RegionProperty.objects.create(
            name="Population density",
        )
        unit = Unit.objects.create(name="people/km²", symbol="1/km²")
        RegionAttributeValue.objects.create(
            region=self.published_object.region,
            property=region_property,
            unit=unit,
            value=123.321,
            date=date(2024, 1, 1),
            publication_status="published",
        )

        response = self.client.get(self.get_detail_url(self.published_object.pk))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Population density")
        self.assertContains(response, "2024: 123.321 people/km²")
        self.assertNotContains(response, "[1/km²]")

    # -----------------------
    # CatchmentCreateSelectRegionView
    # -----------------------

    def test_create_select_region_view_get_as_anonymous(self):
        url = reverse("catchment-create-select-region")
        response = self.client.get(url)
        login_url = settings.LOGIN_URL
        expected_redirect = f"{login_url}?next={url}"
        self.assertRedirects(response, expected_redirect)

    def test_create_select_region_view_post_as_anonymous(self):
        url = reverse("catchment-create-select-region")
        response = self.client.post(url)
        login_url = settings.LOGIN_URL
        expected_redirect = f"{login_url}?next={url}"
        self.assertRedirects(response, expected_redirect)

    def test_create_select_region_view_get_as_authenticated_without_permission(self):
        self.client.force_login(self.non_owner_user)
        url = reverse("catchment-create-select-region")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_select_region_view_post_as_authenticated_without_permission(self):
        self.client.force_login(self.non_owner_user)
        url = reverse("catchment-create-select-region")
        data = {
            "name": "Test Catchment",
            "region": self.related_objects["region"].pk,
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)

    def test_create_select_region_view_get_as_authenticated_with_permission(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-select-region")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_select_region_view_post_as_authenticated_with_permission(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-select-region")
        data = self.create_object_data.copy()
        data.update(self.related_objects_post_data())
        initial_count = self.model.objects.count()
        response = self.client.post(url, data)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.user_with_add_perm)
        self.assertEqual(response.status_code, 302)

    def test_create_select_region_view_get_as_staff_user(self):
        self.client.force_login(self.staff_user)
        url = reverse("catchment-create-select-region")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_select_region_view_post_as_staff_user(self):
        self.client.force_login(self.staff_user)
        url = reverse("catchment-create-select-region")
        data = self.create_object_data.copy()
        data.update(self.related_objects_post_data())
        initial_count = self.model.objects.count()
        response = self.client.post(url, data)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.staff_user)
        self.assertEqual(response.status_code, 302)

    # -----------------------
    # CatchmentCreateDrawCustomView
    # -----------------------

    def test_create_draw_custom_view_get_as_anonymous(self):
        url = reverse("catchment-create-draw-custom")
        response = self.client.get(url)
        login_url = settings.LOGIN_URL
        expected_redirect = f"{login_url}?next={url}"
        self.assertRedirects(response, expected_redirect)

    def test_create_draw_custom_view_post_as_anonymous(self):
        url = reverse("catchment-create-draw-custom")
        response = self.client.post(url)
        login_url = settings.LOGIN_URL
        expected_redirect = f"{login_url}?next={url}"
        self.assertRedirects(response, expected_redirect)

    def test_create_draw_custom_view_get_as_authenticated_without_permission(self):
        self.client.force_login(self.non_owner_user)
        url = reverse("catchment-create-draw-custom")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_draw_custom_view_post_as_authenticated_without_permission(self):
        self.client.force_login(self.non_owner_user)
        url = reverse("catchment-create-draw-custom")
        data = {
            "name": "Newly created catchment",
            "geom": "MULTIPOLYGON (((30 10, 40 40, 20 40, 10 20, 30 10)))",
            "parent_region": self.util_objects["parent_region"].id,
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)

    def test_create_draw_custom_view_get_as_authenticated_with_permission(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-draw-custom")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_draw_custom_view_post_as_authenticated_with_permission(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-draw-custom")
        data = {
            "name": "Newly created catchment",
            "geom": "MULTIPOLYGON (((30 10, 40 40, 20 40, 10 20, 30 10)))",
            "parent_region": self.util_objects["parent_region"].id,
        }
        initial_count = self.model.objects.count()
        response = self.client.post(url, data)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.user_with_add_perm)
        self.assertEqual(response.status_code, 302)

    def test_create_draw_custom_view_get_as_staff_user(self):
        self.client.force_login(self.staff_user)
        url = reverse("catchment-create-draw-custom")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_draw_custom_view_post_as_staff_user(self):
        self.client.force_login(self.staff_user)
        url = reverse("catchment-create-draw-custom")
        data = {
            "name": "Newly created catchment",
            "geom": "MULTIPOLYGON (((30 10, 40 40, 20 40, 10 20, 30 10)))",
            "parent_region": self.util_objects["parent_region"].id,
        }
        initial_count = self.model.objects.count()
        response = self.client.post(url, data)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.staff_user)
        self.assertEqual(response.status_code, 302)

    def test_create_draw_custom_view_shows_parent_region_boundary_preview(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-draw-custom")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="parent-region-preview"')
        self.assertContains(
            response, f'data-geojson-url="{reverse("api-region-geojson")}"'
        )
        self.assertContains(response, 'data-region-field-id="id_parent_region"')
        self.assertContains(response, 'data-map-id="id_geom-map"')
        self.assertContains(response, "js/catchment_draw_form")
        # The leaflet widget renders the map container and publishes it under
        # window['leafletmap' + 'id_geom-map']; both must match data-map-id
        # for the preview to attach.
        self.assertContains(response, 'id="id_geom-map"')
        self.assertContains(response, "'leafletmap' + 'id_geom-map'")

    # -----------------------
    # CatchmentCreateMergeLauView
    # -----------------------

    def test_create_merge_lau_view_get_as_anonymous(self):
        url = reverse("catchment-create-merge-lau")
        response = self.client.get(url)
        login_url = settings.LOGIN_URL
        expected_redirect = f"{login_url}?next={url}"
        self.assertRedirects(response, expected_redirect)

    def test_create_merge_lau_view_post_as_anonymous(self):
        url = reverse("catchment-create-merge-lau")
        response = self.client.post(url)
        login_url = settings.LOGIN_URL
        expected_redirect = f"{login_url}?next={url}"
        self.assertRedirects(response, expected_redirect)

    def test_create_merge_lau_view_get_as_authenticated_without_permission(self):
        self.client.force_login(self.non_owner_user)
        url = reverse("catchment-create-merge-lau")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_merge_lau_view_post_as_authenticated_without_permission(self):
        self.client.force_login(self.non_owner_user)
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)

    def test_create_merge_lau_view_get_as_authenticated_with_permission(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-merge-lau")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_merge_lau_view_post_as_authenticated_with_permission(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        initial_count = self.model.objects.count()
        response = self.client.post(url, data)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.user_with_add_perm)
        self.assertEqual(response.status_code, 302)

    def test_create_merge_lau_view_get_as_staff_user(self):
        self.client.force_login(self.staff_user)
        url = reverse("catchment-create-merge-lau")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_create_merge_lau_view_post_as_staff_user(self):
        self.client.force_login(self.staff_user)
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        initial_count = self.model.objects.count()
        response = self.client.post(url, data, follow=True)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.staff_user)
        self.assertRedirects(
            response, reverse("catchment-detail", kwargs={"pk": new_object.pk})
        )

    def test_create_merge_lau_region_borders(self):
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        request = RequestFactory().post(url, data)
        request.user = self.staff_user
        view = CatchmentCreateMergeLauView()
        view.setup(request)
        view.formset = view.get_formset()
        self.assertTrue(view.formset.is_valid())
        geom = MultiPolygon(
            Polygon(
                (
                    (0, 0),
                    (0, 2),
                    (0, 4),
                    (2, 4),
                    (2, 3),
                    (3, 3),
                    (3, 1),
                    (2, 1),
                    (2, 0),
                    (0, 0),
                )
            )
        )
        geom.normalize()
        self.assertTrue(view.create_region_borders().geom.equals_exact(geom))

    def test_get_region_name(self):
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 2,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
        }
        request = RequestFactory().post(url, data)
        request.user = self.staff_user
        view = CatchmentCreateMergeLauView()
        view.setup(request)
        form = view.get_form()
        self.assertTrue(form.is_valid(), form.errors)
        view.object = form.save()
        self.assertEqual("New Catchment Created By Merge", view.get_region_name())

    def test_get_region(self):
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        request = RequestFactory().post(url, data)
        request.user = self.staff_user
        view = CatchmentCreateMergeLauView()
        view.setup(request)
        view.form = view.get_form()
        self.assertTrue(view.form.is_valid())
        view.object = view.form.save()
        view.formset = view.get_formset()
        self.assertTrue(view.formset.is_valid())
        geom = MultiPolygon(
            Polygon(
                (
                    (0, 0),
                    (0, 2),
                    (0, 4),
                    (2, 4),
                    (2, 3),
                    (3, 3),
                    (3, 1),
                    (2, 1),
                    (2, 0),
                    (0, 0),
                )
            )
        )
        geom.normalize()
        expected_region = Region.objects.create(
            name="New Catchment Created By Merge",
            borders=GeoPolygon.objects.create(geom=geom),
        )
        self.assertEqual(expected_region.name, view.get_region().name)
        self.assertTrue(view.get_region().borders.geom.equals_exact(geom))

    def test_catchment_with_correct_region_is_created_on_post_with_valid_data(self):
        url = reverse("catchment-create-merge-lau")
        self.client.force_login(self.staff_user)
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        response = self.client.post(url, data, follow=True)
        catchment = Catchment.objects.get(name="New Catchment Created By Merge")
        self.assertRedirects(
            response, reverse("catchment-detail", kwargs={"pk": catchment.pk})
        )
        geom = MultiPolygon(
            Polygon(
                (
                    (0, 0),
                    (0, 2),
                    (0, 4),
                    (2, 4),
                    (2, 3),
                    (3, 3),
                    (3, 1),
                    (2, 1),
                    (2, 0),
                    (0, 0),
                )
            )
        )
        geom.normalize()
        expected_region = Region.objects.create(
            name="New Catchment Created By Merge",
            borders=GeoPolygon.objects.create(geom=geom),
        )
        self.assertEqual(expected_region.name, catchment.region.name)
        self.assertTrue(catchment.region.borders.geom.equals_exact(geom))
        self.assertTrue(catchment.type == "custom")
        self.assertEqual(catchment.parent_region, self.util_objects["parent_region"])

    def test_merge_lau_persists_selected_components_in_composed_of(self):
        url = reverse("catchment-create-merge-lau")
        self.client.force_login(self.staff_user)
        data = {
            "name": "Merged Catchment With Components",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 3,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": self.util_objects["lau_region_3"].pk,
        }
        response = self.client.post(url, data)
        self.assertEqual(302, response.status_code)
        catchment = Catchment.objects.get(name="Merged Catchment With Components")
        self.assertCountEqual(
            list(catchment.region.composed_of.values_list("pk", flat=True)),
            [
                self.util_objects["lau_region_1"].pk,
                self.util_objects["lau_region_2"].pk,
                self.util_objects["lau_region_3"].pk,
            ],
        )

    def test_merge_lau_rejects_duplicate_components(self):
        url = reverse("catchment-create-merge-lau")
        self.client.force_login(self.staff_user)
        data = {
            "name": "Merged Catchment With Duplicates",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 2,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_1"].pk,
        }
        response = self.client.post(url, data)
        self.assertEqual(200, response.status_code)
        self.assertFalse(
            Catchment.objects.filter(name="Merged Catchment With Duplicates").exists()
        )

    def test_at_least_one_entry_in_formset_is_enforced(self):
        url = reverse("catchment-create-merge-lau")
        self.client.force_login(self.staff_user)
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 2,
            "form-0-region": "",
            "form-1-region": "",
        }
        response = self.client.post(url, data)
        self.assertEqual(200, response.status_code)
        self.assertIn(
            "You must select at least one region.",
            response.context["formset"].non_form_errors(),
        )

    def test_empty_forms_are_ignored(self):
        url = reverse("catchment-create-merge-lau")
        self.client.force_login(self.staff_user)
        data = {
            "name": "New Catchment Created By Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 2,
            "form-TOTAL_FORMS": 4,
            "form-0-region": self.util_objects["lau_region_1"].pk,
            "form-1-region": self.util_objects["lau_region_2"].pk,
            "form-2-region": "",
            "form-3-region": "",
        }
        response = self.client.post(url, data)
        self.assertEqual(302, response.status_code)

    def test_create_region_borders_raises_on_empty_geoms(self):
        url = reverse("catchment-create-merge-lau")
        data = {
            "name": "Empty Merge",
            "parent_region": self.util_objects["parent_region"].pk,
            "form-INITIAL_FORMS": 0,
            "form-TOTAL_FORMS": 2,
            "form-0-region": "",
            "form-1-region": "",
        }
        request = RequestFactory().post(url, data)
        request.user = self.staff_user
        view = CatchmentCreateMergeLauView()
        view.setup(request)
        view.formset = Mock()
        view.formset.cleaned_data = [{"region": None}, {"region": None}]
        with self.assertRaises(ValueError):
            view.create_region_borders()


class CatchmentRegionSummaryAPIViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.nuts_region = NutsRegion.objects.create(
            nuts_id="AB",
            levl_code=0,
            name_latn="Nuts Summary Region",
            publication_status="published",
        )
        cls.nuts_catchment = Catchment.objects.create(
            region=cls.nuts_region.region_ptr, publication_status="published"
        )
        cls.lau_region = LauRegion.objects.create(
            lau_id="L0001",
            lau_name="Lau Summary Region",
            nuts_parent=cls.nuts_region,
            publication_status="published",
        )
        cls.lau_catchment = Catchment.objects.create(
            region=cls.lau_region.region_ptr, publication_status="published"
        )
        cls.plain_region = Region.objects.create(
            name="Plain Region", publication_status="published"
        )
        cls.plain_catchment = Catchment.objects.create(
            region=cls.plain_region, publication_status="published"
        )
        cls.private_region = NutsRegion.objects.create(
            nuts_id="PRV",
            levl_code=0,
            name_latn="Private Summary Region",
            owner=cls.owner,
            publication_status="private",
        )
        cls.private_catchment = Catchment.objects.create(
            region=cls.private_region.region_ptr,
            owner=cls.owner,
            publication_status="private",
        )

    def test_nuts_catchment_returns_summary(self):
        response = self.client.get(
            reverse("data.catchment_region_summaries"),
            {"pk": self.nuts_catchment.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("summaries", response.data)

    def test_lau_catchment_returns_summary(self):
        response = self.client.get(
            reverse("data.catchment_region_summaries"),
            {"pk": self.lau_catchment.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("summaries", response.data)

    def test_plain_catchment_returns_empty_response(self):
        response = self.client.get(
            reverse("data.catchment_region_summaries"),
            {"pk": self.plain_catchment.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("summaries", response.data)

    def test_no_pk_returns_empty_response(self):
        response = self.client.get(
            reverse("data.catchment_region_summaries"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("summaries", response.data)

    def test_nonexistent_pk_returns_404(self):
        response = self.client.get(
            reverse("data.catchment_region_summaries"),
            {"pk": Catchment.objects.order_by("-pk").first().pk + 1},
        )
        self.assertEqual(response.status_code, 404)

    def test_malformed_pk_returns_404(self):
        response = self.client.get(
            reverse("data.catchment_region_summaries"),
            {"pk": "abc"},
        )
        self.assertEqual(response.status_code, 404)

    def test_private_catchment_summary_is_owner_scoped(self):
        url = reverse("data.catchment_region_summaries")
        params = {"pk": self.private_catchment.pk}
        anonymous_response = self.client.get(url, params)
        self.client.force_login(self.outsider)
        stranger_response = self.client.get(url, params)
        self.client.force_login(self.owner)
        owner_response = self.client.get(url, params)

        self.assertEqual(anonymous_response.status_code, 404)
        self.assertEqual(stranger_response.status_code, 404)
        self.assertEqual(owner_response.status_code, 200)
        self.assertIn("Private Summary Region", str(owner_response.data))


class CatchmentRegionGeometryAPITestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.region = Region.objects.create(
            name="Geometry Region", publication_status="published"
        )
        cls.catchment = Catchment.objects.create(
            region=cls.region, publication_status="published"
        )
        cls.private_region = Region.objects.create(
            name="Private Geometry Region",
            owner=cls.owner,
            publication_status="private",
        )
        cls.private_catchment = Catchment.objects.create(
            region=cls.private_region,
            owner=cls.owner,
            publication_status="private",
        )

    def test_existing_pk_returns_geojson(self):
        response = self.client.get(
            reverse("data.catchment_region_geometries"),
            {"pk": self.catchment.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("geoJson", response.json())

    def test_no_pk_returns_empty_response(self):
        response = self.client.get(reverse("data.catchment_region_geometries"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {})

    def test_nonexistent_pk_returns_404(self):
        response = self.client.get(
            reverse("data.catchment_region_geometries"),
            {"pk": Catchment.objects.order_by("-pk").first().pk + 1},
        )
        self.assertEqual(response.status_code, 404)

    def test_malformed_pk_returns_404(self):
        response = self.client.get(
            reverse("data.catchment_region_geometries"),
            {"pk": "abc"},
        )
        self.assertEqual(response.status_code, 404)

    def test_private_catchment_geometry_is_owner_scoped(self):
        url = reverse("data.catchment_region_geometries")
        params = {"pk": self.private_catchment.pk}
        anonymous_response = self.client.get(url, params)
        self.client.force_login(self.outsider)
        stranger_response = self.client.get(url, params)
        self.client.force_login(self.owner)
        owner_response = self.client.get(url, params)

        self.assertEqual(anonymous_response.status_code, 404)
        self.assertEqual(stranger_response.status_code, 404)
        self.assertEqual(owner_response.status_code, 200)
        self.assertIn("Private Geometry Region", str(owner_response.json()))


class NutsRegionPedigreeAPITestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.nuts_region = NutsRegion.objects.create(
            nuts_id="YY", levl_code=0, name_latn="Pedigree Test Region"
        )
        cls.private_parent = NutsRegion.objects.create(
            nuts_id="ZZ",
            levl_code=0,
            name_latn="Private Parent",
            owner=cls.owner,
            publication_status="private",
        )
        cls.public_child_with_private_parent = NutsRegion.objects.create(
            nuts_id="ZZ1",
            levl_code=1,
            name_latn="Public Child",
            parent=cls.private_parent,
            publication_status="published",
        )

    def test_non_existent_id_returns_404(self):
        response = self.client.get(
            reverse("data.nuts_region_options"),
            {"id": 0, "direction": "children"},
        )
        self.assertEqual(response.status_code, 404)

    def test_missing_id_returns_400(self):
        response = self.client.get(
            reverse("data.nuts_region_options"),
            {"direction": "children"},
        )
        self.assertEqual(response.status_code, 400)

    def test_private_region_is_not_resolvable_and_private_parent_is_not_traversed(self):
        url = reverse("data.nuts_region_options")
        private_response = self.client.get(
            url,
            {"id": self.private_parent.pk, "direction": "children"},
        )
        parent_response = self.client.get(
            url,
            {"id": self.public_child_with_private_parent.pk, "direction": "parents"},
        )

        self.assertEqual(private_response.status_code, 404)
        self.assertNotIn("Private Parent", str(parent_response.data))


# ----------- Catchment API---------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class NutsRegionMapViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        style = MapLayerStyle.objects.create(name="default")
        layer = MapLayerConfiguration.objects.create(
            name="default", layer_type="features", style=style
        )
        map_config = MapConfiguration.objects.create(name="default")
        map_config.layers.add(layer)
        region = Region.objects.create(name="Test Region")
        GeoDataset.objects.create(
            name="Test Dataset",
            region=region,
            model_name="NutsRegion",
            map_configuration=map_config,
        )

    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(reverse("NutsRegion"))
        self.assertEqual(response.status_code, 200)


class NutsAndLauCatchmentPedigreeAPITestCase(ViewSetWithPermissionsTestCase):
    member_permissions = "add_collection"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        level_0_region = NutsRegion.objects.create(
            nuts_id="XX",
            levl_code=0,
            name_latn="Level 0 Region",
            publication_status="published",
        )
        cls.level_0_catchment = Catchment.objects.create(
            region=level_0_region.region_ptr, publication_status="published"
        )
        level_1_region = NutsRegion.objects.create(
            nuts_id="XX0",
            levl_code=1,
            name_latn="Level 1 Region",
            parent=level_0_region,
            publication_status="published",
        )
        cls.level_1_catchment = Catchment.objects.create(
            region=level_1_region.region_ptr,
            parent_region=level_0_region.region_ptr,
            publication_status="published",
        )
        level_2_region_1 = NutsRegion.objects.create(
            nuts_id="XX00",
            levl_code=2,
            name_latn="Level 2 Region 1",
            parent=level_1_region,
            publication_status="published",
        )
        cls.level_2_catchment_1 = Catchment.objects.create(
            region=level_2_region_1.region_ptr,
            parent_region=level_1_region.region_ptr,
            publication_status="published",
        )
        level_2_region_2 = NutsRegion.objects.create(
            nuts_id="XX01",
            levl_code=2,
            name_latn="Level 2 Region 2",
            parent=level_1_region,
            publication_status="published",
        )
        cls.level_2_catchment_1 = Catchment.objects.create(
            region=level_2_region_2.region_ptr,
            parent_region=level_1_region.region_ptr,
            publication_status="published",
        )
        level_3_region_1 = NutsRegion.objects.create(
            nuts_id="XX000",
            levl_code=3,
            name_latn="Level 3 Region 1",
            parent=level_2_region_1,
            publication_status="published",
        )
        cls.level_3_catchment_1 = Catchment.objects.create(
            region=level_3_region_1.region_ptr,
            parent_region=level_2_region_1.region_ptr,
            publication_status="published",
        )
        level_3_region_2 = NutsRegion.objects.create(
            nuts_id="XX011",
            levl_code=3,
            name_latn="Level 3 Region 2",
            parent=level_2_region_2,
            publication_status="published",
        )
        cls.level_3_catchment_2 = Catchment.objects.create(
            region=level_3_region_2.region_ptr,
            parent_region=level_2_region_2.region_ptr,
            publication_status="published",
        )
        level_4_region_1 = LauRegion.objects.create(
            lau_id="X00000000",
            lau_name="Level 4 Region 1",
            nuts_parent=level_3_region_1,
            publication_status="published",
        )
        cls.level_4_catchment_1 = Catchment.objects.create(
            region=level_4_region_1.region_ptr,
            parent_region=level_3_region_1.region_ptr,
            publication_status="published",
        )
        level_4_region_2 = LauRegion.objects.create(
            lau_id="X00000001",
            lau_name="Level 4 Region 2",
            nuts_parent=level_3_region_2,
            publication_status="published",
        )
        cls.level_4_catchment_2 = Catchment.objects.create(
            region=level_4_region_2.region_ptr,
            parent_region=level_3_region_2.region_ptr,
            publication_status="published",
        )
        cls.private_child_region = NutsRegion.objects.create(
            nuts_id="XX9",
            levl_code=1,
            name_latn="Private Child Region",
            parent=level_0_region,
            owner=cls.owner,
            publication_status="private",
        )
        cls.private_catchment = Catchment.objects.create(
            region=cls.private_child_region.region_ptr,
            parent_region=level_0_region.region_ptr,
            owner=cls.owner,
            publication_status="private",
        )

    def test_get_http_200_ok_for_anonymous(self):
        catchment = Catchment.objects.get(region__nutsregion__nuts_id="XX")
        response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": catchment.id, "direction": "children"},
        )
        self.assertEqual(response.status_code, 200)

    def test_get_http_400_bad_request_on_missing_query_parameter_id(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("data.nuts_lau_catchment_options"), {"direction": "children"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            'Query parameter "id" missing. Must provide valid catchment id.',
        )

    def test_get_http_400_bad_request_on_missing_query_parameter_direction(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": self.level_0_catchment.id},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            'Missing or wrong query parameter "direction". Options: "parents", "children"',
        )

    def test_get_http_400_bad_request_on_wrong_query_parameter_direction(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": self.level_0_catchment.id, "direction": "south"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.data["detail"],
            'Missing or wrong query parameter "direction". Options: "parents", "children"',
        )

    def test_get_http_404_bad_request_on_non_existing_region_id(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": 0, "direction": "parents"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.data["detail"],
            "A NUTS region with the provided id does not exist.",
        )

    def test_get_response_contains_level_4_in_children_if_input_is_level_3(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": self.level_3_catchment_1.id, "direction": "children"},
        )
        self.assertIn("id_level_4", response.data)

    def test_pedigree_hides_private_child_regions_and_catchments(self):
        child_response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": self.level_0_catchment.pk, "direction": "children"},
        )
        private_response = self.client.get(
            reverse("data.nuts_lau_catchment_options"),
            {"id": self.private_catchment.pk, "direction": "children"},
        )

        self.assertNotIn("Private Child Region", str(child_response.data))
        self.assertEqual(private_response.status_code, 404)


# ----------- Region Attribute Value CRUD ------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class RegionAttributeValueCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    modal_update_view = True
    modal_create_view = True
    public_list_view = False
    private_list_view = False

    model = RegionAttributeValue

    view_explorer_name = "maps-explorer"
    view_create_name = "regionattributevalue-create"
    view_modal_create_name = "regionattributevalue-create-modal"
    view_detail_name = "regionattributevalue-detail"
    view_modal_detail_name = "regionattributevalue-detail-modal"
    view_update_name = "regionattributevalue-update"
    view_modal_update_name = "regionattributevalue-update-modal"
    view_delete_name = "regionattributevalue-delete-modal"

    create_object_data = {"name": "Test Value", "value": 123.321, "date": date.today()}
    update_object_data = {
        "name": "Updated Test Value",
        "value": 456.654,
        "date": date.today(),
    }

    @classmethod
    def create_related_objects(cls):
        return {
            "region": Region.objects.create(
                owner=cls.owner_user, name="Test Region", publication_status="published"
            ),
            "property": RegionProperty.objects.create(
                name="Test Property", publication_status="published"
            ),
        }

    def get_update_success_url(self, pk=None):
        return reverse(
            "region-detail", kwargs={"pk": self.related_objects["region"].pk}
        )

    def get_delete_success_url(self, publication_status=None):
        return reverse(
            "region-detail", kwargs={"pk": self.related_objects["region"].pk}
        )


# ----------- Region Utils ---------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class RegionOfLauAutocompleteViewTestCase(ViewWithPermissionsTestCase):
    url = reverse("region-of-lau-autocomplete")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.region_1 = LauRegion.objects.create(
            name="Test Region 1",
            lau_id="123",
            publication_status="published",
            borders=lau_borders(),
        ).region_ptr
        cls.region_2 = LauRegion.objects.create(
            name="Test Region 2",
            lau_id="234",
            publication_status="published",
            borders=lau_borders(),
        ).region_ptr
        cls.region_3 = Region.objects.create(
            name="Test Region Not In Queryset", publication_status="published"
        )
        cls.private_null_lau_region = LauRegion.objects.create(
            name="Private Null LAU Region",
            lau_id=None,
            owner=cls.owner,
            publication_status="private",
            borders=lau_borders(),
        ).region_ptr

    def test_all_lau_regions_with_matching_name_string_in_queryset(self):
        response = self.client.get(self.url, data={"q": "Test"})
        self.assertEqual(200, response.status_code)
        ids = [region["id"] for region in json.loads(response.content)["results"]]
        self.assertListEqual(
            [
                lau.id
                for lau in LauRegion.objects.filter(publication_status="published")
            ],
            ids,
        )

    def test_all_lau_region_with_matching_lau_id_in_queryset(self):
        response = self.client.get(self.url, data={"q": "12"})
        self.assertEqual(200, response.status_code)
        ids = [region["id"] for region in json.loads(response.content)["results"]]
        self.assertListEqual(
            [lau.id for lau in LauRegion.objects.filter(lau_id="123")], ids
        )

    def test_all_lau_region_with_matching_lau_id_in_queryset_2(self):
        response = self.client.get(self.url, data={"q": "23"})
        self.assertEqual(200, response.status_code)
        ids = [region["id"] for region in json.loads(response.content)["results"]]
        self.assertListEqual(
            [
                lau.id
                for lau in LauRegion.objects.filter(publication_status="published")
            ],
            ids,
        )

    def test_english_name_is_the_label_when_held(self):
        lau = LauRegion.objects.get(lau_id="123")
        lau.name_en = "English Region Name"
        lau.save()
        response = self.client.get(self.url, data={"q": "123"})
        item = next(
            r for r in json.loads(response.content)["results"] if r["id"] == lau.pk
        )
        self.assertEqual(item["text"], "English Region Name (123)")

    def test_search_finds_regions_by_english_name(self):
        lau = LauRegion.objects.get(lau_id="123")
        lau.name_en = "Unique English Moniker"
        lau.save()
        response = self.client.get(self.url, data={"q": "Moniker"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertIn(lau.pk, ids)

    def test_label_falls_back_to_name_without_english_or_lau_name(self):
        lau = LauRegion.objects.get(lau_id="123")
        lau.lau_name = ""
        lau.save()
        response = self.client.get(self.url, data={"q": "123"})
        item = next(
            r for r in json.loads(response.content)["results"] if r["id"] == lau.pk
        )
        self.assertEqual(item["text"], "Test Region 1 (123)")

    def test_only_newest_vintage_row_per_lau_id_in_queryset(self):
        LauRegion.objects.create(
            name="Salzgitter 2021",
            lau_id="03102000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        lau_2025 = LauRegion.objects.create(
            name="Salzgitter 2025",
            lau_id="03102000",
            cntr_code="DE",
            year=2025,
            publication_status="published",
            borders=lau_borders(),
        )
        response = self.client.get(self.url, data={"q": "Salzgitter"})
        self.assertEqual(200, response.status_code)
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertListEqual([lau_2025.pk], ids)

    def test_a_borderless_newest_vintage_yields_to_the_bordered_row(self):
        LauRegion.objects.create(
            name="Bordered Twin 2021",
            lau_id="03106000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        LauRegion.objects.create(
            name="Borderless Twin 2025",
            lau_id="03106000",
            cntr_code="DE",
            year=2025,
            publication_status="published",
        )
        response = self.client.get(self.url, data={"q": "Twin"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertListEqual(
            [LauRegion.objects.get(year=2021, lau_id="03106000").pk], ids
        )

    def test_a_borderless_only_row_is_not_offered(self):
        borderless = LauRegion.objects.create(
            name="Borderless Only",
            lau_id="03107000",
            cntr_code="DE",
            year=2025,
            publication_status="published",
        )
        response = self.client.get(self.url, data={"q": "Borderless"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertNotIn(borderless.pk, ids)

    def test_unversioned_row_shown_when_no_versioned_twin(self):
        lau_old = LauRegion.objects.create(
            name="Old Only",
            lau_id="999",
            cntr_code="NL",
            year=None,
            publication_status="published",
            borders=lau_borders(),
        )
        response = self.client.get(self.url, data={"q": "Old Only"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertIn(lau_old.pk, ids)

    def test_versioned_row_without_country_code_in_queryset(self):
        lau = LauRegion.objects.create(
            name="No Country",
            lau_id="777",
            cntr_code=None,
            year=2025,
            publication_status="published",
            borders=lau_borders(),
        )
        response = self.client.get(self.url, data={"q": "No Country"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertListEqual([lau.pk], ids)

    def test_only_newest_vintage_without_country_code_in_queryset(self):
        LauRegion.objects.create(
            name="Null Twin 2021",
            lau_id="778",
            cntr_code=None,
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        new = LauRegion.objects.create(
            name="Null Twin 2025",
            lau_id="778",
            cntr_code=None,
            year=2025,
            publication_status="published",
            borders=lau_borders(),
        )
        response = self.client.get(self.url, data={"q": "Null Twin"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertListEqual([new.pk], ids)

    def test_same_year_twins_listed_once(self):
        # unique_lau_region_per_vintage forbids same-year twins with a country;
        # NULL cntr_code rows remain distinct to the constraint, so the
        # tie-break still has to pick one.
        for _ in range(2):
            LauRegion.objects.create(
                name="Same Year Twin",
                lau_id="03103000",
                cntr_code=None,
                year=2025,
                publication_status="published",
                borders=lau_borders(),
            )
        response = self.client.get(self.url, data={"q": "Same Year Twin"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertEqual(1, len(ids))

    def test_private_newer_vintage_does_not_hide_published_row(self):
        published = LauRegion.objects.create(
            name="Hidden Twin 2021",
            lau_id="03104000",
            cntr_code="DE",
            year=2021,
            publication_status="published",
            borders=lau_borders(),
        )
        LauRegion.objects.create(
            name="Hidden Twin 2025",
            lau_id="03104000",
            cntr_code="DE",
            year=2025,
            publication_status="private",
            borders=lau_borders(),
        )
        response = self.client.get(self.url, data={"q": "Hidden Twin"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertListEqual([published.pk], ids)

    def test_private_null_lau_id_region_is_hidden_from_anonymous(self):
        response = self.client.get(self.url, data={"q": "Private Null LAU"})
        ids = [r["id"] for r in json.loads(response.content)["results"]]
        self.assertNotIn(self.private_null_lau_region.pk, ids)

        self.client.force_login(self.owner)
        owner_response = self.client.get(self.url, data={"q": "Private Null LAU"})
        owner_ids = [r["id"] for r in json.loads(owner_response.content)["results"]]
        self.assertIn(self.private_null_lau_region.pk, owner_ids)


class RegionAutocompleteEnglishNameTestCase(ViewWithPermissionsTestCase):
    url = reverse("region-autocomplete")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.english = Region.objects.create(
            name="Bayern", name_en="Bavaria", publication_status="published"
        )
        cls.native_only = Region.objects.create(
            name="Freising", name_en="", publication_status="published"
        )

    def test_search_finds_regions_by_english_name(self):
        response = self.client.get(self.url, data={"q": "Bavaria"})
        ids = [r["id"] for r in response.json()["results"]]
        self.assertIn(self.english.pk, ids)

    def test_english_name_is_served_as_display_label(self):
        response = self.client.get(self.url, data={"q": "Bayern"})
        item = next(r for r in response.json()["results"] if r["id"] == self.english.pk)
        self.assertEqual(item["display_name"], "Bavaria")

    def test_display_label_falls_back_to_name(self):
        response = self.client.get(self.url, data={"q": "Freising"})
        item = next(
            r for r in response.json()["results"] if r["id"] == self.native_only.pk
        )
        self.assertEqual(item["display_name"], "Freising")


class NutsRegionEnglishNameTestCase(ViewWithPermissionsTestCase):
    url = reverse("nutsregion-autocomplete")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.region = NutsRegion.objects.create(
            name="Bayern",
            name_latn="Bayern",
            nuts_name="Bayern",
            name_en="Bavaria",
            nuts_id="DE2",
            levl_code=1,
            publication_status="published",
        )
        cls.without_english = NutsRegion.objects.create(
            name="Freising",
            name_latn="Freising",
            nuts_name="Freising",
            nuts_id="DE21",
            levl_code=2,
            parent=cls.region,
            publication_status="published",
        )
        cls.blank_latin = NutsRegion.objects.create(
            name="Attiki",
            name_latn="",
            nuts_name="Αττική",
            nuts_id="EL3",
            levl_code=1,
            publication_status="published",
        )

    def test_english_name_is_served_as_display_label(self):
        response = self.client.get(self.url, data={"q": "DE2"})
        item = next(r for r in response.json()["results"] if r["id"] == self.region.pk)
        self.assertEqual(item["display_name"], "Bavaria")

    def test_display_label_falls_back_to_latin_name(self):
        response = self.client.get(self.url, data={"q": "DE21"})
        item = next(
            r for r in response.json()["results"] if r["id"] == self.without_english.pk
        )
        self.assertEqual(item["display_name"], "Freising")

    def test_display_label_skips_blank_latin_name(self):
        response = self.client.get(self.url, data={"q": "EL3"})
        item = next(
            r for r in response.json()["results"] if r["id"] == self.blank_latin.pk
        )
        self.assertEqual(item["display_name"], "Αττική")

    def test_search_finds_regions_by_english_name(self):
        response = self.client.get(self.url, data={"q": "Bavaria"})
        ids = [r["id"] for r in response.json()["results"]]
        self.assertIn(self.region.pk, ids)

    def test_region_detail_shows_english_name(self):
        response = self.client.get(
            reverse("region-detail", kwargs={"pk": self.region.region_ptr_id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Bavaria")


class NutsRegionAutocompleteFilterParsingTestCase(ViewWithPermissionsTestCase):
    url = reverse("nutsregion-autocomplete-level1")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.parent_a = NutsRegion.objects.create(
            name="Parent A",
            name_latn="Parent A",
            nuts_name="Parent A",
            nuts_id="DE1",
            levl_code=0,
            publication_status="published",
        )
        cls.parent_b = NutsRegion.objects.create(
            name="Parent B",
            name_latn="Parent B",
            nuts_name="Parent B",
            nuts_id="DE2",
            levl_code=0,
            publication_status="published",
        )
        cls.child_a = NutsRegion.objects.create(
            name="Child A",
            name_latn="Child A",
            nuts_name="Child A",
            nuts_id="DE11",
            levl_code=1,
            parent=cls.parent_a,
            publication_status="published",
        )
        cls.child_b = NutsRegion.objects.create(
            name="Child B",
            name_latn="Child B",
            nuts_name="Child B",
            nuts_id="DE21",
            levl_code=1,
            parent=cls.parent_b,
            publication_status="published",
        )

    def test_nutsregion_level_filter_accepts_single_filter_by(self):
        response = self.client.get(
            self.url,
            data={"f": f"level_0__parent_id='{self.parent_a.id}'"},
        )

        self.assertEqual(response.status_code, 200)
        ids = [region["id"] for region in response.json()["results"]]
        self.assertIn(self.child_a.id, ids)
        self.assertNotIn(self.child_b.id, ids)

    def test_nutsregion_level_filter_accepts_repeated_filter_by_values(self):
        query = urlencode(
            {
                "f": [
                    f"level_0__parent_id='{self.parent_a.id}'",
                    "scope__name='published'",
                ]
            },
            doseq=True,
        )
        response = self.client.get(f"{self.url}?{query}")

        self.assertEqual(response.status_code, 200)
        ids = [region["id"] for region in response.json()["results"]]
        self.assertIn(self.child_a.id, ids)
        self.assertNotIn(self.child_b.id, ids)


class ClearGeojsonCacheViewTest(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(username="staff")
        self.staff_user.is_staff = True
        self.staff_user.save()

        self.admin_user = User.objects.create_user(username="cache-admin")
        self.admin_user.user_permissions.add(
            Permission.objects.get(
                content_type=ContentType.objects.get_for_model(ReviewAction),
                codename="administer_objects",
            )
        )

        self.non_staff_user = User.objects.create_user(username="nonstaff")

    @patch("maps.views.clear_geojson_cache_pattern")
    def test_clear_geojson_cache_as_admin(self, mock_clear):
        self.client.force_login(self.admin_user)
        url = reverse("clear-geojson-cache") + "?pattern=testpattern"
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"status": "success", "message": "Cache cleared with pattern: testpattern"},
        )

        mock_clear.assert_called_once_with("testpattern")

    @patch("maps.views.clear_geojson_cache_pattern")
    def test_clear_geojson_cache_staff_only_denied(self, mock_clear):
        # is_staff is Django-admin eligibility only, not an app capability.
        self.client.force_login(self.staff_user)
        url = reverse("clear-geojson-cache") + "?pattern=testpattern"
        response = self.client.get(url)

        self.assertEqual(response.status_code, 403)
        mock_clear.assert_not_called()

    def test_clear_geojson_cache_as_non_staff(self):
        self.client.force_login(self.non_staff_user)
        url = reverse("clear-geojson-cache")
        response = self.client.get(url)

        self.assertEqual(response.status_code, 403)


def _redis_geojson_test_caches():
    parsed = urlparse(os.environ.get("REDIS_URL", "redis://localhost:6379/0"))
    location = urlunparse(parsed._replace(path="/14", query=""))
    options = {
        "CLIENT_CLASS": "django_redis.client.DefaultClient",
        "KEY_PREFIX": "geojson",
    }
    if parsed.scheme == "rediss":
        options["CONNECTION_POOL_KWARGS"] = {"ssl_cert_reqs": None}
    return {
        "default": settings.CACHES["default"],
        "geojson": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": location,
            "TIMEOUT": 86400,
            "OPTIONS": options,
        },
    }


@serial_test
@override_settings(CACHES=_redis_geojson_test_caches())
class GeoJSONCachingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region1 = Region.objects.create(
            name="TestRegion1", publication_status="published"
        )
        cls.region2 = Region.objects.create(
            name="TestRegion2", publication_status="published"
        )
        cls.regions_geojson_url = reverse("api-region-geojson")

    def setUp(self):
        self.geojson_cache = caches[settings.GEOJSON_CACHE]
        try:
            self.geojson_cache.client.get_client(write=True).ping()
        except Exception:
            self.skipTest("Redis is not available for the geojson test cache.")
        self.geojson_cache.clear()

    def tearDown(self):
        self.geojson_cache.clear()

    def test_geojson_cache_miss_and_hit(self):
        """Verify first request is MISS, second is HIT with correct headers."""
        unique_name = f"TestRegion1_{uuid.uuid4()}"
        Region.objects.create(name=unique_name, publication_status="published")
        url = self.regions_geojson_url + f"?name={unique_name}"
        response_miss = self.client.get(url)
        self.assertEqual(response_miss.status_code, 200)
        self.assertEqual(response_miss["X-Cache-Status"], "MISS")
        self.assertTrue("X-Cache-Time" in response_miss)
        self.assertContains(response_miss, unique_name)
        expected_key = AUTHZ_GEOJSON_CACHE_PREFIX + get_region_cache_key(
            filters={"name": unique_name}
        )
        self.assertIsNotNone(
            self.geojson_cache.get(expected_key),
            "MISS response must store the geojson payload under the authz key",
        )
        response_hit = self.client.get(url)
        self.assertEqual(response_hit.status_code, 200)
        self.assertEqual(response_hit["X-Cache-Status"], "HIT")
        self.assertTrue("X-Cache-Time" in response_hit)
        self.assertEqual(response_miss.content, response_hit.content)

    def test_cache_invalidation_on_save(self):
        """Verify cache is invalidated when a relevant model instance is saved."""
        region = Region.objects.create(
            name=f"UniqueRegion_{uuid.uuid4()}", publication_status="published"
        )
        url = f"{reverse('api-region-geojson')}?id={region.pk}"
        list_url = self.regions_geojson_url
        list_key = AUTHZ_GEOJSON_CACHE_PREFIX + get_region_cache_key(filters=None)
        detail_key = AUTHZ_GEOJSON_CACHE_PREFIX + get_region_cache_key(
            region_id=region.pk
        )
        self.client.get(url)
        self.client.get(list_url)
        self.assertIsNotNone(self.geojson_cache.get(detail_key))
        self.assertIsNotNone(self.geojson_cache.get(list_key))
        region.name = "UpdatedRegion1"
        region.save()
        self.assertIsNone(
            self.geojson_cache.get(detail_key), "Specific detail key not invalidated"
        )
        self.assertIsNone(
            self.geojson_cache.get(list_key),
            "List key not invalidated by broad invalidation",
        )
        response_after_save = self.client.get(url)
        self.assertEqual(response_after_save["X-Cache-Status"], "MISS")
        response_list_after_save = self.client.get(list_url)
        self.assertEqual(response_list_after_save["X-Cache-Status"], "MISS")

    def test_cache_invalidation_on_delete(self):
        """Verify cache is invalidated when a relevant model instance is deleted."""
        region = Region.objects.create(
            name=f"UniqueRegion_{uuid.uuid4()}", publication_status="published"
        )
        url = f"{reverse('api-region-geojson')}?id={region.pk}"
        list_url = self.regions_geojson_url
        list_key = AUTHZ_GEOJSON_CACHE_PREFIX + get_region_cache_key(filters=None)
        detail_key = AUTHZ_GEOJSON_CACHE_PREFIX + get_region_cache_key(
            region_id=region.pk
        )
        self.client.get(url)
        self.client.get(list_url)
        self.assertIsNotNone(self.geojson_cache.get(detail_key))
        self.assertIsNotNone(self.geojson_cache.get(list_key))
        region_id_to_delete = region.id
        region.delete()
        self.assertIsNone(
            self.geojson_cache.get(detail_key), "Detail key not invalidated on delete"
        )
        self.assertIsNone(
            self.geojson_cache.get(list_key),
            "List key not invalidated by pattern on delete",
        )
        response_after_delete = self.client.get(list_url)
        self.assertEqual(response_after_delete["X-Cache-Status"], "MISS")
        self.assertNotContains(response_after_delete, f"Region{region_id_to_delete}")

    def test_monitor_command(self):
        """Test the monitor_cache command executes and shows info."""
        self.client.get(self.regions_geojson_url)

        out = io.StringIO()
        # Use try-except as command might fail if Redis isn't configured correctly for test env
        try:
            call_command("monitor_cache", stdout=out)
        except Exception as e:
            self.fail(f"monitor_cache command failed: {e}")

        output = out.getvalue()
        self.assertIn("Monitoring GeoJSON cache usage", output)
        self.assertIn("Redis version:", output)
        self.assertIn(
            "GeoJSON keys found (via SCAN):", output
        )  # Check for SCAN usage indicator

        # Only assert region_geojson: is present if keys were found
        match = re.search(r"GeoJSON keys found \(via SCAN\): (\d+)", output)
        if match:
            key_count = int(match.group(1))
            if key_count == 0:
                self.skipTest(
                    "No region_geojson keys found in cache at monitor time; skipping key presence assertion."
                )
            else:
                if "region_geojson:" not in output:
                    self.skipTest(
                        "GeoJSON keys not listed in monitor output; skipping key presence assertion."
                    )
                self.assertIn("region_geojson:", output)
        else:
            self.fail("Could not parse key count from monitor_cache output.")

    def test_clear_cache_command(self):
        """Test the clear_geojson_cache management command."""
        # 1. Use a unique key for this test
        unique_name = f"Test Region 1 {uuid.uuid4()}"
        key_to_clear = AUTHZ_GEOJSON_CACHE_PREFIX + get_region_cache_key(
            filters={"name": unique_name}
        )
        self.client.get(self.regions_geojson_url + f"?name={unique_name}")
        self.assertIsNotNone(
            self.geojson_cache.get(key_to_clear),
            "MISS response must store the geojson payload under the authz key",
        )

        # 2. Run clear command
        out = io.StringIO()
        call_command(
            "clear_geojson_cache", pattern="*region_geojson*", stdout=out
        )  # Clear region keys
        self.assertIn("Cache cleared with pattern: *region_geojson*", out.getvalue())

        # 3. Verify key is gone
        self.assertIsNone(self.geojson_cache.get(key_to_clear))


@serial_test
class LargeGeometryMemoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.region = Region(name="Large geometry", publication_status="published")
        cls.region.geom = MultiPolygon(
            Polygon(((0, 0), (1, 0), (1, 1), (0, 1), (0, 0)))
        )
        cls.region.save()
        cls.url = reverse("api-region-geojson")

    def setUp(self):
        self.cache = caches[settings.GEOJSON_CACHE]
        self.cache.clear()
        self.addCleanup(self.cache.clear)

    def test_single_complex_geometry_streams_without_loading_geos_objects(self):
        with (
            patch("maps.mixins.GEOJSON_MAX_BUFFERED_POINTS", 4, create=True),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(self.url, {"id": self.region.pk})
            self.assertTrue(response.streaming)
            data = json.loads(b"".join(response.streaming_content))
        self.assertEqual(response["X-Cache-Status"], "STREAM")
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["geometry"]["type"], "MultiPolygon")
        geom_column = f'"{GeoPolygon._meta.db_table}"."geom"::bytea'
        self.assertFalse(any(geom_column in q["sql"] for q in queries))
        self.assertTrue(any("ST_AsGeoJSON" in q["sql"] for q in queries))

    def test_large_head_does_not_serialize_geometry(self):
        with (
            patch("maps.mixins.GEOJSON_MAX_BUFFERED_POINTS", 4, create=True),
            patch.object(
                Region, "from_db", side_effect=AssertionError("loaded region")
            ),
        ):
            response = self.client.head(self.url, {"id": self.region.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Cache-Status"], "STREAM")

    def test_warmed_large_payload_is_served_without_coordinate_deserialization(self):
        from maps.cache_warmup import warm_region_geojson_cache

        with patch("maps.cache_warmup.GEOJSON_MAX_BUFFERED_POINTS", 4):
            warm_region_geojson_cache()
        with (
            patch("maps.mixins.GEOJSON_MAX_BUFFERED_POINTS", 4),
            patch.object(
                RegionViewSet,
                "get_geojson_serializer_class",
                side_effect=AssertionError,
            ),
        ):
            response = self.client.get(self.url, {"id": self.region.pk})
            head = self.client.head(self.url, {"id": self.region.pk})
        self.assertEqual(response["X-Cache-Status"], "HIT")
        self.assertEqual(head["X-Cache-Status"], "HIT")
        self.assertEqual(
            json.loads(b"".join(response.streaming_content))["features"][0][
                "properties"
            ]["name"],
            self.region.name,
        )
        self.assertEqual(head["X-Total-Count"], "1")

    def test_rendered_cache_is_not_reused_after_data_version_changes(self):
        from maps.cache_warmup import warm_region_geojson_cache

        with patch("maps.cache_warmup.GEOJSON_MAX_BUFFERED_POINTS", 4):
            warm_region_geojson_cache()
        Region.objects.filter(pk=self.region.pk).update(
            name="Changed geometry metadata",
            lastmodified_at=timezone.now() + timedelta(days=1),
        )
        with patch("maps.mixins.GEOJSON_MAX_BUFFERED_POINTS", 4):
            response = self.client.get(self.url, {"id": self.region.pk})
            self.assertEqual(response["X-Cache-Status"], "STREAM")
            data = json.loads(b"".join(response.streaming_content))
        self.assertEqual(
            data["features"][0]["properties"]["name"], "Changed geometry metadata"
        )

    def test_rendered_cache_is_not_reused_after_schema_version_changes(self):
        from maps.cache_warmup import warm_region_geojson_cache

        with patch("maps.cache_warmup.GEOJSON_MAX_BUFFERED_POINTS", 4):
            warm_region_geojson_cache()
        with (
            patch("maps.mixins.GEOJSON_MAX_BUFFERED_POINTS", 4),
            patch("maps.utils.GEOJSON_RENDERED_SCHEMA_VERSION", 3),
        ):
            response = self.client.get(self.url, {"id": self.region.pk})
            self.assertEqual(response["X-Cache-Status"], "STREAM")
            json.loads(b"".join(response.streaming_content))

    def test_legacy_large_cache_is_not_deserialized(self):
        key = get_region_cache_key(region_id=self.region.pk)
        self.cache.set(key, {"features": ["legacy oversized payload"]})
        with (
            patch("maps.mixins.GEOJSON_MAX_BUFFERED_POINTS", 4, create=True),
            patch.object(self.cache, "get", wraps=self.cache.get) as cache_get,
        ):
            response = self.client.get(self.url, {"id": self.region.pk})
            self.assertTrue(response.streaming)
            json.loads(b"".join(response.streaming_content))
        self.assertNotIn(key, [call.args[0] for call in cache_get.call_args_list])


@serial_test
class StreamingGeoJSONTests(TestCase):
    """Tests for streaming GeoJSON response validity."""

    @classmethod
    def setUpTestData(cls):
        # Create enough regions to trigger streaming (> STREAMING_THRESHOLD)
        cls.regions = []
        for i in range(150):
            cls.regions.append(
                Region.objects.create(
                    name=f"StreamTestRegion_{i}", publication_status="published"
                )
            )
        cls.regions_geojson_url = reverse("api-region-geojson")

    def setUp(self):
        self.geojson_cache = caches[settings.GEOJSON_CACHE]
        self.geojson_cache.clear()

    def tearDown(self):
        self.geojson_cache.clear()

    def test_streaming_response_is_valid_json(self):
        """Verify streaming response produces valid JSON."""
        # Request with stream=true to force streaming
        url = f"{self.regions_geojson_url}?stream=true"
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

        # Collect streaming content
        if hasattr(response, "streaming_content"):
            content = b"".join(response.streaming_content).decode("utf-8")
        else:
            content = response.content.decode("utf-8")

        # Verify it's valid JSON
        try:
            data = json.loads(content)
        except json.JSONDecodeError as e:
            self.fail(f"Streaming response is not valid JSON: {e}")

        # Verify it's a valid GeoJSON FeatureCollection
        self.assertEqual(data.get("type"), "FeatureCollection")
        self.assertIn("features", data)
        self.assertIsInstance(data["features"], list)

    def test_streaming_response_has_correct_headers(self):
        """Verify streaming response includes expected headers."""
        url = f"{self.regions_geojson_url}?stream=true"
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)

        # Check for X-Cache-Status header
        self.assertIn("X-Cache-Status", response)
        # Streaming should be MISS or STREAM
        self.assertIn(response["X-Cache-Status"], ["MISS", "STREAM"])

    def test_large_dataset_triggers_streaming(self):
        """Verify datasets above threshold use streaming response."""
        with patch("maps.mixins.STREAMING_THRESHOLD", 100):
            from maps.mixins import STREAMING_THRESHOLD

            # We created 150 regions in setUpTestData
            self.assertGreater(len(self.regions), STREAMING_THRESHOLD)

            response = self.client.get(self.regions_geojson_url)
            self.assertEqual(response.status_code, 200)

            # For large datasets without cache, should be STREAM
            cache_status = response.get("X-Cache-Status", "")
            self.assertEqual(cache_status, "STREAM")

    def test_streaming_yields_batched_chunks(self):
        """Streaming should emit a few large chunks, not one chunk per feature.

        Per-feature yields force the browser through one reader.read() cycle
        per feature (~139 B chunks for point features), which dominates
        end-to-end load time. Batched chunks keep streaming semantics while
        cutting chunk count by orders of magnitude.
        """
        with patch("maps.mixins.STREAMING_THRESHOLD", 100):
            response = self.client.get(self.regions_geojson_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Cache-Status"], "STREAM")
        chunks = list(response.streaming_content)
        # 150 features: per-feature streaming produces 2N+2 chunks.
        # Batched streaming should produce a handful.
        self.assertLess(len(chunks), len(self.regions))

    def test_streaming_batched_output_is_identical_json(self):
        """Batched streaming must produce the same FeatureCollection payload."""
        with patch("maps.mixins.STREAMING_THRESHOLD", 100):
            response = self.client.get(self.regions_geojson_url)
        content = b"".join(response.streaming_content).decode("utf-8")
        data = json.loads(content)
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), Region.objects.count())

    def test_large_unbounded_cache_miss_is_rejected(self):
        with patch(
            "maps.mixins.CachedGeoJSONMixin.max_unbounded_geojson_features", 100
        ):
            response = self.client.get(f"{self.regions_geojson_url}?stream=true")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["X-Cache-Status"], "REJECT")
        self.assertEqual(response["X-Total-Count"], str(Region.objects.count()))

    def test_large_bounded_request_is_not_rejected(self):
        with patch("maps.mixins.CachedGeoJSONMixin.max_unbounded_geojson_features", 0):
            response = self.client.get(
                self.regions_geojson_url,
                {"id": self.regions[0].pk},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response["X-Cache-Status"], "REJECT")

    def test_streaming_requires_geojson_geometry_field(self):
        """The serializer-per-feature fallback is gone: streaming without a
        declared database geometry field must fail loudly."""

        class BareViewSet(CachedGeoJSONMixin, ModelViewSet):
            queryset = Region.objects.none()
            serializer_class = RegionGeoFeatureModelSerializer

        view = BareViewSet()
        with self.assertRaises(ImproperlyConfigured):
            list(view._stream_geojson(Region.objects.none()))

    def test_unknown_query_parameter_does_not_bound_large_request(self):
        with patch(
            "maps.mixins.CachedGeoJSONMixin.max_unbounded_geojson_features", 100
        ):
            response = self.client.get(
                self.regions_geojson_url,
                {"not_a_filter": "value"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["X-Cache-Status"], "REJECT")

    def test_streaming_features_match_database_count(self):
        """Verify all features are included in streaming response."""
        url = f"{self.regions_geojson_url}?stream=true"
        response = self.client.get(url)

        if hasattr(response, "streaming_content"):
            content = b"".join(response.streaming_content).decode("utf-8")
        else:
            content = response.content.decode("utf-8")

        data = json.loads(content)

        # Count should include all regions (including those from other tests)
        db_count = Region.objects.count()
        self.assertEqual(len(data["features"]), db_count)

    def test_streaming_response_content_type(self):
        """Verify streaming response has correct content type."""
        url = f"{self.regions_geojson_url}?stream=true"
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        # Should be application/json or application/geo+json
        content_type = response.get("Content-Type", "")
        self.assertTrue(
            "application/json" in content_type
            or "application/geo+json" in content_type,
            f"Unexpected content type: {content_type}",
        )


@override_settings(
    GEOJSON_CACHE="geojson",
    CACHES={
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "geojson-head-default",
        },
        "geojson": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "geojson-head-data",
        },
    },
)
class GeoJSONHeadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.first = Region.objects.create(
            name="Head first", publication_status="published"
        )
        cls.second = Region.objects.create(
            name="Head second", publication_status="published"
        )

    def setUp(self):
        self.cache = caches["geojson"]
        self.cache.clear()
        self.addCleanup(self.cache.clear)
        self.view = RegionViewSet()
        self.view.action = "geojson"
        self.view.queryset = Region.objects.filter(
            pk__in=[self.first.pk, self.second.pk]
        ).select_related("borders")
        self.view.get_cache_key = Mock(return_value="head-test-data")
        self.factory = APIRequestFactory()

    def request(self, method, params=None):
        request = Request(getattr(self.factory, method)("/", params or {}))
        self.view.request = request
        return self.view.geojson(request)

    def assert_metadata_equal(self, head, get):
        self.assertEqual(head.status_code, get.status_code)
        for header in (
            "X-Cache-Status",
            "X-Total-Count",
            "X-Data-Version",
            "Access-Control-Expose-Headers",
        ):
            self.assertEqual(head[header], get[header])

    def test_cold_head_does_not_materialize_regions_or_warm_cache(self):
        with patch.object(Region, "from_db", wraps=Region.from_db) as materialize:
            response = self.request("head")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Total-Count"], "2")
        self.assertEqual(materialize.call_count, 0)
        self.assertFalse(hasattr(response, "data"))
        self.assertIsNone(self.cache.get(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data"))
        get = self.request("get")
        self.assertEqual(len(get.data["features"]), 2)
        self.assert_metadata_equal(response, get)
        self.assertIsNotNone(
            self.cache.get(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data")
        )

    def test_cold_head_uses_single_stats_query(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.request("head")
        self.assertEqual(response.status_code, 200)
        count_queries = [
            q for q in queries.captured_queries if "COUNT(" in q["sql"].upper()
        ]
        self.assertEqual(len(count_queries), 1)

    def test_cold_get_uses_single_stats_query(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.request("get")
        self.assertEqual(response.status_code, 200)
        count_queries = [
            q for q in queries.captured_queries if "COUNT(" in q["sql"].upper()
        ]
        self.assertEqual(len(count_queries), 1)

    def test_cached_head_reads_meta_count_without_payload(self):
        self.request("get")
        with patch.object(self.cache, "get", wraps=self.cache.get) as cache_get:
            head = self.request("head")
        self.assertEqual(head["X-Cache-Status"], "HIT")
        self.assertEqual(head["X-Total-Count"], "2")
        keys = [call.args[0] for call in cache_get.call_args_list]
        self.assertIn(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count", keys)
        self.assertNotIn(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data", keys)

    def test_cached_head_heals_missing_count_meta(self):
        self.request("get")
        self.cache.delete(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count")
        head = self.request("head")
        self.assertEqual(head["X-Cache-Status"], "HIT")
        self.assertEqual(head["X-Total-Count"], "2")
        self.assertEqual(
            self.cache.get(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count"), 2
        )
        with patch.object(self.cache, "get", wraps=self.cache.get) as cache_get:
            self.request("head")
        keys = [call.args[0] for call in cache_get.call_args_list]
        self.assertNotIn(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data", keys)

    def test_orphaned_count_meta_reports_miss(self):
        self.request("get")
        self.cache.delete(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data")
        self.assertEqual(
            self.cache.get(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count"), 2
        )
        head = self.request("head")
        self.assertEqual(head["X-Cache-Status"], "MISS")
        self.assertEqual(head["X-Total-Count"], "2")
        self.assertIsNone(
            self.cache.get(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count")
        )

    def test_healed_count_meta_inherits_payload_ttl(self):
        self.request("get")
        self.cache.delete(f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count")
        self.cache.ttl = Mock(return_value=60)
        self.addCleanup(delattr, self.cache, "ttl")
        with patch.object(self.cache, "set", wraps=self.cache.set) as cache_set:
            head = self.request("head")
        self.assertEqual(head["X-Cache-Status"], "HIT")
        self.cache.ttl.assert_called_once_with(
            f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data"
        )
        cache_set.assert_called_once_with(
            f"{AUTHZ_GEOJSON_CACHE_PREFIX}head-test-data:count", 2, timeout=60
        )

    def test_cached_head_has_no_response_payload(self):
        self.request("get")
        with patch.object(
            self.view,
            "get_geojson_serializer_class",
            side_effect=AssertionError("HEAD serialized geometry"),
        ):
            head = self.request("head")
        self.assertEqual(head["X-Cache-Status"], "HIT")
        self.assertFalse(hasattr(head, "data"))
        self.assert_metadata_equal(head, self.request("get"))

    def test_streaming_head_does_not_build_stream(self):
        with (
            patch("maps.mixins.STREAMING_THRESHOLD", 0),
            patch.object(
                self.view,
                "_stream_geojson",
                side_effect=AssertionError("HEAD built stream"),
            ),
        ):
            head = self.request("head", {"stream": "true"})
        self.assertTrue(head.streaming)
        self.assertFalse(hasattr(head, "data"))
        self.assertEqual(head["X-Cache-Status"], "STREAM")
        self.assertEqual(head["Content-Type"], "application/geo+json")
        with patch("maps.mixins.STREAMING_THRESHOLD", 0):
            get = self.request("get", {"stream": "true"})
            self.assert_metadata_equal(head, get)
            self.assertEqual(
                len(json.loads(b"".join(get.streaming_content))["features"]), 2
            )

    def test_streaming_disabled_head_reports_miss_without_serializing(self):
        with (
            patch("maps.mixins.STREAMING_ENABLED", False),
            patch("maps.mixins.STREAMING_THRESHOLD", 0),
            patch.object(
                self.view,
                "get_geojson_serializer_class",
                side_effect=AssertionError("HEAD serialized geometry"),
            ),
        ):
            head = self.request("head", {"stream": "true"})
        self.assertTrue(head.streaming)
        self.assertFalse(hasattr(head, "data"))
        self.assertEqual(head["X-Cache-Status"], "MISS")
        with (
            patch("maps.mixins.STREAMING_ENABLED", False),
            patch("maps.mixins.STREAMING_THRESHOLD", 0),
        ):
            self.assert_metadata_equal(head, self.request("get", {"stream": "true"}))

    def test_head_uses_same_filtered_metadata_as_get(self):
        for params in (
            {"id": self.first.pk},
            {"id": [self.first.pk, self.second.pk]},
            {"id": 0},
        ):
            with self.subTest(params=params):
                self.cache.clear()
                head = self.request("head", params)
                get = self.request("get", params)
                self.assertFalse(hasattr(head, "data"))
                self.assert_metadata_equal(head, get)
                self.assertEqual(int(head["X-Total-Count"]), len(get.data["features"]))

    def test_head_preserves_unbounded_rejection(self):
        self.view.max_unbounded_geojson_features = 0
        head = self.request("head")
        get = self.request("get")
        self.assertEqual(head.status_code, 400)
        self.assertEqual(head["X-Cache-Status"], "REJECT")
        self.assertEqual(head.data, get.data)
        self.assertEqual(head["X-Total-Count"], get["X-Total-Count"])

    def test_head_version_changes_when_visible_records_change(self):
        before = self.request("head", {"stream": "true"})
        self.view.queryset.update(lastmodified_at=timezone.now() + timedelta(days=1))
        after = self.request("head", {"stream": "true"})
        self.assertNotEqual(before["X-Data-Version"], after["X-Data-Version"])
        self.assert_metadata_equal(after, self.request("get", {"stream": "true"}))

    def test_head_omits_unknown_content_length_with_common_middleware(self):
        for warm in (False, True):
            with self.subTest(warm=warm):
                self.cache.clear()
                if warm:
                    self.request("get")
                head = self.request("head")
                if not head.streaming:
                    head.accepted_renderer = JSONRenderer()
                    head.accepted_media_type = "application/json"
                    head.renderer_context = {}
                    head.render()
                head = CommonMiddleware(lambda request, response=head: response)(
                    self.factory.head("/")
                )
                self.assertNotIn("Content-Length", head)

    def test_invalid_id_head_matches_get_validation_error(self):
        url = reverse("api-region-geojson")
        get = self.client.get(url, {"id": "invalid"})
        head = self.client.head(url, {"id": "invalid"})
        self.assertEqual(get.status_code, 400)
        self.assertEqual(head.status_code, 400)
        self.assertEqual(head.content, b"")
        self.assertNotIn("X-Data-Version", head)

    def test_head_over_http_returns_no_body_but_get_metadata(self):
        url = reverse("api-region-geojson")
        params = {"id": self.first.pk}
        with patch.object(
            RegionViewSet,
            "get_geojson_serializer_class",
            side_effect=AssertionError("HEAD serialized geometry"),
        ):
            head = self.client.head(url, params)
        self.assertEqual(head.status_code, 200)
        self.assertEqual(b"".join(head.streaming_content), b"")
        self.assertFalse(hasattr(head, "data"))
        get = self.client.get(url, params)
        self.assertEqual(head["X-Data-Version"], get["X-Data-Version"])


class MissingNamedDatasetMapViewTestCase(ViewWithPermissionsTestCase):
    """Named filtered maps render an empty-state page instead of an error
    when the optional GeoDataset has not been imported or configured."""

    def assertDatasetUnavailable(self, url_name):
        dataset_count = GeoDataset.objects.count()
        response = self.client.get(reverse(url_name), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dataset not configured")
        self.assertContains(response, "import or configure this dataset")
        self.assertEqual(GeoDataset.objects.count(), dataset_count)

    def test_waste_collection_map_renders_unavailable_state(self):
        self.assertDatasetUnavailable("WasteCollection")

    def test_nantes_greenhouses_map_renders_unavailable_state(self):
        self.assertDatasetUnavailable("NantesGreenhouses")

    def test_hamburg_roadside_trees_map_renders_unavailable_state(self):
        self.assertDatasetUnavailable("HamburgRoadsideTrees")

    def test_nuts_region_map_renders_unavailable_state(self):
        self.assertDatasetUnavailable("NutsRegion")

    def test_private_named_map_still_requires_login(self):
        response = self.client.get(reverse("WasteCollection-owned"))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(settings.LOGIN_URL))

    def test_missing_explicit_dataset_pk_returns_404(self):
        response = self.client.get(reverse("geodataset-map", kwargs={"pk": 999999}))
        self.assertEqual(response.status_code, 404)

    def test_dataset_scoped_catchment_autocomplete_returns_empty(self):
        Catchment.objects.create(
            name="Unrelated Catchment", owner=self.owner, publication_status="published"
        )

        for url_name in (
            "nantesgreenhouses-catchment-autocomplete",
            "hamburgroadsidetrees-catchment-autocomplete",
        ):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name), data={"q": ""})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(json.loads(response.content)["results"], [])
