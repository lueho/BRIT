import re
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.geos import MultiPolygon, Polygon
from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils.html import escapejs

from layer_manager.models import Layer
from maps.models import (
    Catchment,
    GeoDataset,
    GeoDatasetColumnPolicy,
    GeoDatasetRuntimeConfiguration,
    Region,
)
from materials.models import Material, SampleSeries
from utils.object_management.models import User
from utils.object_management.views import (
    UserCreatedObjectAutocompleteView,
    get_tomselect_filter_pairs,
    get_tomselect_filter_value,
)
from utils.tests.testcases import AbstractTestCases

from ..models import (
    FactorLookupTable,
    InventoryAlgorithm,
    InventoryAlgorithmParameter,
    InventoryAlgorithmParameterValue,
    InventoryStream,
    RunningTask,
    Scenario,
    ScenarioInventoryConfiguration,
    ScenarioStatus,
    StreamFactor,
)
from ..views import (
    InventoryAlgorithmAutocompleteView,
    ScenarioGeoDataSetAutocompleteView,
    ScenarioInventoryAlgorithmAutocompleteView,
)

# ----------- Scenario CRUD --------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class ScenarioCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    explorer_view = False

    model = Scenario

    view_create_name = "scenario-create"
    view_published_list_name = "scenario-list"
    view_private_list_name = "scenario-list-owned"
    view_detail_name = "scenario-detail"
    view_update_name = "scenario-update"
    view_delete_name = "scenario-delete-modal"

    add_scope_query_param_to_list_urls = True
    allow_create_for_any_authenticated_user = True

    create_object_data = {"name": "Test Scenario"}
    update_object_data = {"name": "Updated Test Scenario"}

    @classmethod
    def create_related_objects(cls):
        region = Region.objects.create(
            name="Test Region", publication_status="published"
        )
        return {
            "region": region,
            "catchment": Catchment.objects.create(
                name="Test Catchment",
                region=region,
                parent_region=region,
                publication_status="published",
            ),
        }

    @patch("inventories.models.AsyncResult")
    def test_update_view_post_allows_edit_after_failed_inventory_run(
        self, mock_async_result
    ):
        self.client.force_login(self.owner_user)
        scenario = self.unpublished_object
        scenario.set_status(ScenarioStatus.Status.RUNNING)
        RunningTask.objects.create(scenario=scenario, uuid=uuid4())
        mock_async_result.return_value.state = "FAILURE"

        data = self.update_object_data.copy()
        data.update(self.related_objects_post_data())
        response = self.client.post(self.get_update_url(scenario.pk), data)

        scenario.refresh_from_db()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(scenario.name, self.update_object_data["name"])
        self.assertEqual(scenario.status, ScenarioStatus.Status.CHANGED)
        self.assertFalse(RunningTask.objects.filter(scenario=scenario).exists())

    def test_detail_view_offers_retry_after_failed_evaluation(self):
        self.client.force_login(self.owner_user)
        scenario = self.unpublished_object
        scenario.set_status(ScenarioStatus.Status.FAILED)

        response = self.client.get(self.get_detail_url(scenario.pk))

        self.assertContains(response, "The evaluation failed.")
        self.assertContains(response, "Retry evaluation")

    def test_result_view_shows_failed_evaluation(self):
        self.client.force_login(self.owner_user)
        scenario = self.unpublished_object
        scenario.set_status(ScenarioStatus.Status.FAILED)

        response = self.client.get(reverse("scenario-result", args=[scenario.pk]))

        self.assertContains(response, "The evaluation failed.")
        self.assertContains(response, "Return to scenario")


class InventoryAutocompleteInheritanceRegressionTests(SimpleTestCase):
    """Regression tests for tomselect subclass attribute inheritance."""

    def test_scenario_inventory_algorithm_view_inherits_search_and_value_fields(self):
        """Subclass keeps inherited search/value fields after class initialization."""
        self.assertEqual(
            ScenarioInventoryAlgorithmAutocompleteView.search_lookups,
            InventoryAlgorithmAutocompleteView.search_lookups,
        )
        self.assertEqual(
            ScenarioInventoryAlgorithmAutocompleteView.value_fields,
            InventoryAlgorithmAutocompleteView.value_fields,
        )
        self.assertEqual(
            ScenarioInventoryAlgorithmAutocompleteView.search_lookups,
            ["name__icontains"],
        )
        self.assertEqual(
            ScenarioInventoryAlgorithmAutocompleteView.value_fields,
            ["name"],
        )


class TomSelectFilterHelpersTests(SimpleTestCase):
    """Ensure helper parsing supports legacy and list-based TomSelect params."""

    def test_get_tomselect_filter_pairs_supports_single_filter_by(self):
        view = SimpleNamespace(filter_by="scope__name='published'", filters_by=[])

        self.assertEqual(
            get_tomselect_filter_pairs(view),
            [("scope__name", "published")],
        )
        self.assertEqual(get_tomselect_filter_value(view), "published")

    def test_get_tomselect_filter_pairs_supports_list_based_filters(self):
        view = SimpleNamespace(
            filter_by=None,
            filters_by=["scope__name='private'", "owner_id='12'"],
        )

        self.assertEqual(
            get_tomselect_filter_pairs(view),
            [("scope__name", "private"), ("owner_id", "12")],
        )
        self.assertEqual(get_tomselect_filter_value(view, lookup="owner_id"), "12")


class UserCreatedObjectAutocompleteViewFilterTests(SimpleTestCase):
    def setUp(self):
        self.view = UserCreatedObjectAutocompleteView()
        self.view.request = SimpleNamespace(user=AnonymousUser())
        self.view.filter_lookups = ("owner_id", "parent__invalid")

    def test_invalid_language_code_filter_fails_closed(self):
        queryset = Mock()
        empty_queryset = Mock()
        queryset.none.return_value = empty_queryset

        with patch(
            "utils.object_management.views.get_tomselect_filter_pairs",
            return_value=[("owner_id", "en-us")],
        ):
            result = self.view.apply_filters(queryset)

        self.assertIs(result, empty_queryset)

    def test_filter_exception_fails_closed(self):
        queryset = Mock()
        empty_queryset = Mock()
        queryset.none.return_value = empty_queryset
        queryset.filter.side_effect = Exception("bad lookup")

        with patch(
            "utils.object_management.views.get_tomselect_filter_pairs",
            return_value=[("parent__invalid", "123")],
        ):
            result = self.view.apply_filters(queryset)

        self.assertIs(result, empty_queryset)

    @patch("utils.object_management.views.apply_scope_filter")
    def test_scope_filter_defaults_to_published_only_for_scope_lookup(
        self, mock_apply_scope_filter
    ):
        queryset = Mock()
        scoped_queryset = Mock()
        mock_apply_scope_filter.return_value = scoped_queryset

        with patch(
            "utils.object_management.views.get_tomselect_filter_pairs",
            return_value=[("scope__name", "")],
        ):
            result = self.view.apply_filters(queryset)

        self.assertIs(result, scoped_queryset)
        mock_apply_scope_filter.assert_called_once_with(
            queryset,
            "published",
            user=self.view.request.user,
        )


class ScenarioGeoDataSetAutocompleteFilterTestCase(TestCase):
    """apply_filters resolves the feedstock id as a Material id."""

    @classmethod
    def setUpTestData(cls):
        cls.target_material = Material.objects.create(name="Autocomplete Target")
        cls.region = Region.objects.create(name="AC Region")
        cls.scenario = Scenario.objects.create(name="AC Scenario", region=cls.region)
        cls.geodataset = GeoDataset.objects.create(
            name="AC Dataset", region=cls.region, publication_status="published"
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="AC Algorithm", geodataset=cls.geodataset
        )
        cls.algorithm.feedstocks.add(cls.target_material)

    def test_apply_filters_uses_material_id(self):
        view = ScenarioGeoDataSetAutocompleteView()
        view.filter_by = f"feedstock_id='{self.target_material.id}'"
        view.filters_by = []
        view.exclude_by = f"scenario_id='{self.scenario.id}'"
        view.excludes_by = []

        result_qs = view.apply_filters(GeoDataset.objects.all())
        self.assertIn(self.geodataset, result_qs)

    def test_widget_wire_format_returns_geodataset(self):
        """The widget sends '<source>__<lookup>=<value>' params; the lookup name
        must be extracted so the geodataset dropdown is not always empty."""
        response = self.client.get(
            reverse("scenario-geodataset-autocomplete"),
            {
                "f": f"'feedstock__feedstock_id={self.target_material.id}'",
                "e": f"'scenario__scenario_id={self.scenario.id}'",
            },
        )

        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.geodataset.id, ids)

    def test_dataset_with_a_registered_inventory_stays_selectable(self):
        """Several inventories of one material can be built on one dataset."""
        ScenarioInventoryConfiguration.objects.create(
            scenario=self.scenario,
            feedstock=self.target_material,
            geodataset=self.geodataset,
            inventory_algorithm=self.algorithm,
        )
        response = self.client.get(
            reverse("scenario-geodataset-autocomplete"),
            {
                "f": f"'feedstock__feedstock_id={self.target_material.id}'",
                "e": f"'scenario__scenario_id={self.scenario.id}'",
            },
        )

        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.geodataset.id, ids)

    def test_widget_wire_format_returns_inventory_algorithm(self):
        """Same wire format applies to the algorithm dropdown
        (geodataset via filter_by, feedstock via exclude_by)."""
        response = self.client.get(
            reverse("scenario-inventoryalgorithm-autocomplete"),
            {
                "f": f"'geodataset__geodataset_id={self.geodataset.id}'",
                "e": f"'feedstock__feedstock_id={self.target_material.id}'",
            },
        )

        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.algorithm.id, ids)


class ScenarioResultCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    explorer_view = False
    create_view = False
    public_list_view = False
    private_list_view = False
    delete_view = False

    update_view = False

    model = Scenario
    view_detail_name = "scenario-result"

    create_object_data = {"name": "Test Scenario"}

    @classmethod
    def create_related_objects(cls):
        region = Region.objects.create(
            name="Test Region", publication_status="published"
        )
        return {
            "region": region,
            "catchment": Catchment.objects.create(
                name="Test Catchment",
                region=region,
                parent_region=region,
                publication_status="published",
            ),
        }


# ----------- Issue #204: Unauthenticated endpoint tests --------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class GeoDatasetFunctionsAPITestCase(TestCase):
    """The functions API tells the add-inventory form which generic
    algorithms apply to the selected dataset's geometry."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="fn-user",
        )
        cls.region = Region.objects.create(
            name="FN Region", publication_status="published"
        )
        cls.point_dataset = GeoDataset.objects.create(
            name="Points",
            region=cls.region,
            model_name="NantesGreenhouses",
            publication_status="published",
        )
        cls.polygon_dataset = GeoDataset.objects.create(
            name="Parcels",
            region=cls.region,
            model_name="NutsRegion",
            publication_status="published",
        )

    def _get(self, dataset):
        self.client.force_login(self.user)
        return self.client.get(
            reverse("api-geodataset-functions", kwargs={"geodataset_pk": dataset.pk})
        )

    def test_point_dataset_offers_feature_count(self):
        response = self._get(self.point_dataset)
        self.assertEqual(response.status_code, 200)
        kinds = [f["base_kind"] for f in response.json()["functions"]]
        self.assertIn("feature_count", kinds)
        self.assertNotIn("area", kinds)

    def test_polygon_dataset_offers_area(self):
        response = self._get(self.polygon_dataset)
        self.assertEqual(response.status_code, 200)
        kinds = [f["base_kind"] for f in response.json()["functions"]]
        self.assertIn("area", kinds)
        self.assertNotIn("feature_count", kinds)

    def test_dataset_without_resolvable_source_offers_no_base_quantity(self):
        """Its features cannot be read, so no base quantity could be evaluated."""
        dataset = GeoDataset.objects.create(
            name="Unresolvable",
            region=self.region,
            model_name="HamburgGreenAreas",
            publication_status="published",
        )
        response = self._get(dataset)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["functions"], [])

    def test_registered_algorithm_in_use_is_not_offered_again(self):
        material = Material.objects.create(name="FN Material")
        scenario = Scenario.objects.create(
            name="FN Scenario", region=self.region, owner=self.user
        )
        used = InventoryAlgorithm.objects.create(
            name="FN used", geodataset=self.point_dataset
        )
        unused = InventoryAlgorithm.objects.create(
            name="FN unused", geodataset=self.point_dataset
        )
        for algorithm in (used, unused):
            algorithm.feedstocks.add(material)
        ScenarioInventoryConfiguration.objects.create(
            scenario=scenario,
            feedstock=material,
            geodataset=self.point_dataset,
            inventory_algorithm=used,
        )
        self.client.force_login(self.user)
        response = self.client.get(
            reverse(
                "api-geodataset-functions",
                kwargs={"geodataset_pk": self.point_dataset.pk},
            ),
            {"scenario": scenario.pk, "feedstock": material.pk},
        )
        names = [algorithm["name"] for algorithm in response.json()["algorithms"]]
        self.assertEqual(names, [str(unused)])

    def test_response_includes_labels(self):
        response = self._get(self.point_dataset)
        functions = response.json()["functions"]
        self.assertEqual(functions[0]["name"], "Number of features")

    def test_anonymous_is_denied(self):
        response = self.client.get(
            reverse(
                "api-geodataset-functions",
                kwargs={"geodataset_pk": self.point_dataset.pk},
            )
        )
        self.assertNotEqual(response.status_code, 200)

    def test_unknown_dataset_returns_404(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("api-geodataset-functions", kwargs={"geodataset_pk": 999999})
        )
        self.assertEqual(response.status_code, 404)


class ScenarioGeodatasetAutocompleteRegionScopeTestCase(TestCase):
    """In the generic flow the geodataset dropdown is driven by the
    scenario's region — a feedstock filter may optionally narrow it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="ac-user",
        )
        cls.region = Region.objects.create(
            name="Scope Region", publication_status="published"
        )
        cls.other_region = Region.objects.create(
            name="Other Region", publication_status="published"
        )
        cls.scenario = Scenario.objects.create(name="Scope Scenario", region=cls.region)
        cls.dataset_in_region = GeoDataset.objects.create(
            name="In-region dataset",
            region=cls.region,
            publication_status="published",
        )
        cls.dataset_other_region = GeoDataset.objects.create(
            name="Other-region dataset",
            region=cls.other_region,
            publication_status="published",
        )

    def test_region_scoped_listing_without_feedstock(self):
        """With only the scenario filter the dropdown lists all datasets in
        the scenario's region, regardless of pre-registered algorithms."""
        self.client.force_login(self.user)
        response = self.client.get(
            reverse("scenario-geodataset-autocomplete"),
            {"f": f"'scenario__scenario_id={self.scenario.id}'"},
        )
        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.dataset_in_region.id, ids)
        self.assertNotIn(self.dataset_other_region.id, ids)


class GenericAlgorithmAddViewTestCase(TestCase):
    """POSTing a generic_function + kwarg rows materializes the algorithm
    record, its parameters and the configuration entries."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="gen-owner",
        )
        change_perm = Permission.objects.get(codename="change_scenario")
        cls.owner.user_permissions.add(change_perm)
        cls.region = Region.objects.create(
            name="Gen Region", publication_status="published"
        )
        catchment = Catchment.objects.create(
            name="Gen Catchment",
            region=cls.region,
            parent_region=cls.region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="Gen Scenario",
            owner=cls.owner,
            region=cls.region,
            catchment=catchment,
        )
        cls.material = Material.objects.create(
            name="Gen Material", publication_status="published"
        )
        cls.feedstock = cls.material
        cls.point_dataset = GeoDataset.objects.create(
            name="Gen Points",
            region=cls.region,
            model_name="NantesGreenhouses",
            publication_status="published",
        )
        cls.other_region_dataset = GeoDataset.objects.create(
            name="Foreign dataset",
            region=Region.objects.create(
                name="Foreign region", publication_status="published"
            ),
            model_name="NantesGreenhouses",
            publication_status="published",
        )

    def _url(self):
        return reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk})

    def _post(self, **overrides):
        data = {
            "feedstock": self.feedstock.pk,
            "geodataset": self.point_dataset.pk,
            "generic_function": "count_based_production",
        }
        if "kwarg_name" not in overrides:
            # A chain has to give a mass per year.
            data.update(
                kwarg_name=["unit_yield"], kwarg_value=["1"], kwarg_unit=["Mg / year"]
            )
        data.update(overrides)
        self.client.force_login(self.owner)
        return self.client.post(self._url(), data)

    def _stream(self):
        return InventoryStream.objects.get(scenario=self.scenario)

    def test_creates_stream_with_named_factors(self):
        response = self._post(
            kwarg_name=["point_yield", "availability"],
            kwarg_value=["12.5", "0.8"],
            kwarg_standard_deviation=["1.5", ""],
            kwarg_unit=["kg / year", ""],
        )
        self.assertEqual(response.status_code, 302)

        stream = self._stream()
        self.assertEqual(stream.base_kind, "feature_count")
        self.assertEqual(stream.geodataset, self.point_dataset)
        self.assertEqual(stream.material, self.material)
        self.assertEqual(
            list(
                stream.factors.values_list(
                    "symbol", "value", "standard_deviation", "unit"
                )
            ),
            [("point_yield", 12.5, 1.5, "kg / year"), ("availability", 0.8, None, "")],
        )
        # Generic inventories are stored as data, not as algorithm records.
        self.assertFalse(InventoryAlgorithm.objects.exists())
        self.assertFalse(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=self.scenario
            ).exists()
        )
        self.assertEqual(self.scenario.stream_execution_plan(), [stream])

    def test_second_post_adds_a_second_stream(self):
        self._post(kwarg_name=["f1"], kwarg_value=["1.0"], kwarg_unit=["Mg / year"])
        response = self._post(
            kwarg_name=["f1"], kwarg_value=["2.0"], kwarg_unit=["kg / year"]
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            sorted(
                StreamFactor.objects.filter(stream__scenario=self.scenario).values_list(
                    "value", "unit"
                )
            ),
            [(1.0, "Mg / year"), (2.0, "kg / year")],
        )

    def test_no_factors_return_400(self):
        response = self._post(kwarg_name=[])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_base_kind_choice_creates_stream(self):
        response = self._post(generic_function="", algorithm_choice="stream:area")
        self.assertEqual(response.status_code, 400)
        response = self._post(
            generic_function="", algorithm_choice="stream:feature_count"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._stream().base_kind, "feature_count")

    def test_column_sum_stream_requires_a_numeric_column(self):
        response = self._post(generic_function="", algorithm_choice="stream:column_sum")
        self.assertEqual(response.status_code, 400)
        response = self._post(
            generic_function="",
            algorithm_choice="stream:column_sum",
            base_column="culture_1",
        )
        self.assertEqual(response.status_code, 400)
        response = self._post(
            generic_function="",
            algorithm_choice="stream:column_sum",
            base_column="surface_ha",
            base_unit="hectare",
            kwarg_name=["area_yield"],
            kwarg_value=["2"],
            kwarg_unit=["Mg / hectare / year"],
        )
        self.assertEqual(response.status_code, 302)
        stream = self._stream()
        self.assertEqual(stream.base_kind, "column_sum")
        self.assertEqual(stream.base_column, "surface_ha")
        self.assertEqual(stream.base_unit, "hectare")

    def test_geometry_mismatch_returns_400(self):
        response = self._post(generic_function="area_based_production")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_dataset_outside_region_returns_400(self):
        response = self._post(geodataset=self.other_region_dataset.pk)
        self.assertIn(response.status_code, [400, 404])
        self.assertFalse(InventoryStream.objects.exists())

    def test_invalid_kwarg_name_returns_400(self):
        response = self._post(
            kwarg_name=["not a valid name!"],
            kwarg_value=["1.0"],
            kwarg_unit=[""],
        )
        self.assertEqual(response.status_code, 400)

    def test_duplicate_factor_name_returns_400(self):
        response = self._post(kwarg_name=["share", "share"], kwarg_value=["1.0", "0.5"])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_factors_that_yield_no_amount_of_material_return_400(self):
        response = self._post(
            kwarg_name=["length"], kwarg_value=["1"], kwarg_unit=["meter"]
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("mass per year", response.content.decode())
        self.assertFalse(InventoryStream.objects.exists())

    def test_factors_without_any_unit_return_400(self):
        response = self._post(kwarg_name=["point_yield"], kwarg_value=["2"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("without a unit", response.content.decode())
        self.assertFalse(InventoryStream.objects.exists())

    def test_factors_that_yield_a_mass_without_time_return_400(self):
        response = self._post(
            kwarg_name=["point_yield"], kwarg_value=["2"], kwarg_unit=["kg"]
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("mass per year", response.content.decode())
        self.assertFalse(InventoryStream.objects.exists())

    def test_add_form_has_a_place_for_the_reason_of_a_rejection(self):
        """A rejected inventory is reported in the form, not on a bare page."""
        self.client.force_login(self.owner)
        response = self.client.get(self._url())
        self.assertContains(response, 'id="inventoryFormError"')
        self.assertContains(response, 'form.addEventListener("submit"')

    def test_datasets_are_offered_before_a_feedstock_is_chosen(self):
        """The dataset select must not wait for the feedstock field."""
        self.client.force_login(self.owner)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        widget = response.context["form"].fields["geodataset"].widget
        self.assertFalse(widget.filter_by)
        self.assertEqual(tuple(widget.exclude_by), ("scenario", "scenario_id"))

    def test_non_numeric_kwarg_value_returns_400(self):
        response = self._post(
            kwarg_name=["yield"],
            kwarg_value=["banana"],
            kwarg_unit=["kg"],
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_unknown_function_returns_400(self):
        response = self._post(generic_function="definitely_not_a_function")
        self.assertEqual(response.status_code, 400)

    def test_feature_filter_creates_stream_filter(self):
        response = self._post(
            filter_column="culture_1",
            filter_value="Tomato",
            kwarg_name=["yield"],
            kwarg_value=["10"],
            kwarg_unit=["kg / year"],
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            list(self._stream().filters.values_list("column", "operator", "value")),
            [("culture_1", "eq", "Tomato")],
        )

    def test_feature_filter_accepts_an_operator(self):
        response = self._post(
            filter_column="culture_1",
            filter_operator="in",
            filter_value="Tomato, Cucumber",
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self._stream().filters.get().operator, "in")

    def test_feature_filter_rejects_unknown_operator(self):
        response = self._post(
            filter_column="culture_1", filter_operator="like", filter_value="Tom"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_feature_filter_rejects_unknown_column(self):
        response = self._post(
            filter_column="not_a_column",
            filter_value="x",
        )
        self.assertEqual(response.status_code, 400)

    def test_functions_api_lists_filter_columns(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse(
                "api-geodataset-functions",
                kwargs={"geodataset_pk": self.point_dataset.pk},
            )
        )
        self.assertEqual(response.status_code, 200)
        columns = {c["name"]: c["values"] for c in response.json()["columns"]}
        self.assertIn("culture_1", columns)
        self.assertNotIn("geom", columns)

    def _functions(self, scenario=None):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse(
                "api-geodataset-functions",
                kwargs={"geodataset_pk": self.point_dataset.pk},
            )
            + f"?scenario={(scenario or self.scenario).pk}"
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_functions_api_offers_base_quantities(self):
        data = self._functions()
        self.assertEqual(
            [f["base_kind"] for f in data["functions"]],
            ["feature_count", "column_sum"],
        )
        self.assertIn("surface_ha", data["numeric_columns"])
        self.assertNotIn("culture_1", data["numeric_columns"])

    def test_functions_api_includes_factor_presets(self):
        """Factors already used for this dataset in the scenario are offered
        as presets for the next stream."""
        self._post(
            kwarg_name=["yield"],
            kwarg_value=["10"],
            kwarg_unit=["kg / year"],
        )
        function = self._functions()["functions"][0]
        presets = {p["short_name"]: p for p in function["parameters"]}
        self.assertIn("yield", presets)
        self.assertEqual(presets["yield"]["unit"], "kg / year")
        self.assertEqual(presets["yield"]["values"][0]["value"], 10.0)

    def test_functions_api_presets_stay_within_the_scenario(self):
        self._post(kwarg_name=["yield"], kwarg_value=["10"], kwarg_unit=["kg / year"])
        other = Scenario.objects.create(
            name="Other Gen Scenario",
            owner=self.owner,
            region=self.region,
            catchment=self.scenario.catchment,
        )
        function = self._functions(other)["functions"][0]
        self.assertEqual(function["parameters"], [])

    def test_functions_api_hides_legacy_generic_algorithm_records(self):
        InventoryAlgorithm.objects.create(
            name="Count-based production",
            source_module="inventories.algorithms",
            function_name="count_based_production",
            geodataset=self.point_dataset,
        )
        self.assertEqual(self._functions()["algorithms"], [])

    def test_remove_stream(self):
        self._post()
        stream = self._stream()
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse(
                "scenario-remove-stream",
                kwargs={"scenario_pk": self.scenario.pk, "stream_pk": stream.pk},
            )
        )
        self.assertRedirects(
            response, reverse("scenario-detail", kwargs={"pk": self.scenario.pk})
        )
        self.assertFalse(InventoryStream.objects.exists())

    def test_adding_and_removing_a_stream_bump_the_scenario_revision(self):
        revision = Scenario.objects.get(pk=self.scenario.pk).content_revision
        self._post(
            kwarg_name=["point_yield"], kwarg_value=["12.5"], kwarg_unit=["kg / year"]
        )
        added = Scenario.objects.get(pk=self.scenario.pk).content_revision
        self.assertGreater(added, revision)

        self.client.force_login(self.owner)
        self.client.post(
            reverse(
                "scenario-remove-stream",
                kwargs={
                    "scenario_pk": self.scenario.pk,
                    "stream_pk": self._stream().pk,
                },
            )
        )
        removed = Scenario.objects.get(pk=self.scenario.pk).content_revision
        self.assertGreater(removed, added)

    def test_remove_stream_requires_edit_permission(self):
        self._post()
        stream = self._stream()
        self.client.force_login(User.objects.create_user(username="gen-outsider"))
        response = self.client.post(
            reverse(
                "scenario-remove-stream",
                kwargs={"scenario_pk": self.scenario.pk, "stream_pk": stream.pk},
            )
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(InventoryStream.objects.exists())

    def test_remove_stream_of_another_scenario_is_not_found(self):
        self._post()
        stream = self._stream()
        other = Scenario.objects.create(
            name="Other Gen Scenario",
            owner=self.owner,
            region=self.region,
            catchment=self.scenario.catchment,
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse(
                "scenario-remove-stream",
                kwargs={"scenario_pk": other.pk, "stream_pk": stream.pk},
            )
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(InventoryStream.objects.exists())

    def test_detail_page_lists_the_stream(self):
        self._post(
            filter_column="culture_1",
            filter_value="Tomato",
            kwarg_name=["point_yield"],
            kwarg_value=["12.5"],
            kwarg_unit=["kg / year"],
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("scenario-detail", kwargs={"pk": self.scenario.pk})
        )
        self.assertContains(response, "Number of features")
        self.assertContains(response, "point_yield")
        self.assertContains(response, "culture_1")
        self.assertContains(
            response,
            reverse(
                "scenario-remove-stream",
                kwargs={
                    "scenario_pk": self.scenario.pk,
                    "stream_pk": self._stream().pk,
                },
            ),
        )

    def test_feedstock_without_registered_algorithm_is_selectable(self):
        """The add form must offer materials that no algorithm references
        yet — the generic flow is how they get their first algorithm."""
        new_material = Material.objects.create(
            name="Brand New Material", owner=self.owner
        )
        self.client.force_login(self.owner)
        response = self.client.get(self._url())
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            new_material, response.context["form"].fields["feedstock"].queryset
        )

    def test_private_geodataset_rejected_on_generic_post(self):
        """A private dataset of another user must not be configurable —
        generic execution would read and republish its features."""
        stranger = User.objects.create_user(
            username="stranger",
        )
        private_dataset = GeoDataset.objects.create(
            name="Private dataset",
            owner=stranger,
            region=self.region,
            model_name="NantesGreenhouses",
            publication_status="private",
        )
        response = self._post(
            geodataset=private_dataset.pk,
            kwarg_name=["yield"],
            kwarg_value=["10"],
            kwarg_unit=["kg"],
        )
        self.assertIn(response.status_code, [400, 404])
        self.assertFalse(InventoryStream.objects.exists())

    def test_posted_lookup_does_not_fall_back_on_empty_queryset(self):
        """An empty visibility queryset must stay empty — falling back to
        the unfiltered manager would re-open private-object access."""
        from django.http import Http404

        from ..views import _get_posted_object_or_404

        stranger = User.objects.create_user(
            username="stranger",
        )
        private_dataset = GeoDataset.objects.create(
            name="Private dataset",
            owner=stranger,
            region=self.region,
            model_name="NantesGreenhouses",
            publication_status="private",
        )
        with self.assertRaises(Http404):
            _get_posted_object_or_404(
                GeoDataset,
                private_dataset.pk,
                queryset=GeoDataset.objects.none(),
            )

    def test_functions_api_hides_private_dataset(self):
        """The functions API must not leak sampled values of private
        datasets to unrelated users."""
        stranger = User.objects.create_user(
            username="stranger",
        )
        private_dataset = GeoDataset.objects.create(
            name="Private dataset",
            owner=stranger,
            region=self.region,
            model_name="NantesGreenhouses",
            publication_status="private",
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse(
                "api-geodataset-functions",
                kwargs={"geodataset_pk": private_dataset.pk},
            )
        )
        self.assertEqual(response.status_code, 404)


class HiddenDatasetColumnPolicyTestCase(TestCase):
    """Columns the dataset owner hid through the column policy are neither
    listed by the functions API nor accepted when a stream is posted."""

    relation_name = "inv_hidden_column_policy_points"

    @classmethod
    def setUpTestData(cls):
        cls.dataset_owner = User.objects.create_user(username="hidden-col-owner")
        cls.user = User.objects.create_user(username="hidden-col-user")
        cls.user.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        cls.region = Region.objects.create(
            name="Hidden Col Region", publication_status="published"
        )
        catchment = Catchment.objects.create(
            name="Hidden Col Catchment",
            region=cls.region,
            parent_region=cls.region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="Hidden Col Scenario",
            owner=cls.user,
            region=cls.region,
            catchment=catchment,
        )
        cls.material = Material.objects.create(
            name="Hidden Col Material", publication_status="published"
        )
        cls.dataset = GeoDataset.objects.create(
            name="Hidden Col Points",
            owner=cls.dataset_owner,
            region=cls.region,
            publication_status="published",
        )
        GeoDatasetRuntimeConfiguration.objects.create(
            dataset=cls.dataset,
            backend_type="local_relation",
            schema_name="public",
            relation_name=cls.relation_name,
            geometry_column="geom",
            primary_key_column="feature_id",
        )
        for column, visible, filterable in (
            ("crop", True, True),
            ("area_ha", True, False),
            ("secret_note", False, False),
            ("secret_mass", False, False),
            ("hidden_filterable", False, True),
        ):
            GeoDatasetColumnPolicy.objects.create(
                dataset=cls.dataset,
                column_name=column,
                is_visible=visible,
                is_filterable=filterable,
            )

    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS public.{self.relation_name}")
            cursor.execute(
                f"""
                CREATE TABLE public.{self.relation_name} (
                    feature_id integer PRIMARY KEY,
                    crop varchar(40),
                    area_ha double precision,
                    secret_note varchar(40),
                    secret_mass double precision,
                    hidden_filterable varchar(40),
                    unpoliced integer,
                    geom geometry(Point, 4326)
                )
                """
            )
            cursor.execute(
                f"""
                INSERT INTO public.{self.relation_name} VALUES
                (1, 'Wheat', 2.0, 'confidential', 7.0, 'x', 3,
                 ST_GeomFromText('POINT(0.5 0.5)', 4326))
                """
            )

    def tearDown(self):
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS public.{self.relation_name}")

    def _functions(self):
        self.client.force_login(self.user)
        response = self.client.get(
            reverse(
                "api-geodataset-functions", kwargs={"geodataset_pk": self.dataset.pk}
            )
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _post(self, **overrides):
        data = {
            "feedstock": self.material.pk,
            "geodataset": self.dataset.pk,
            "generic_function": "count_based_production",
            "kwarg_name": ["unit_yield"],
            "kwarg_value": ["1"],
            "kwarg_unit": ["Mg / year"],
        }
        data.update(overrides)
        self.client.force_login(self.user)
        return self.client.post(
            reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk}),
            data,
        )

    def test_functions_api_lists_only_visible_filterable_columns(self):
        columns = {c["name"]: c["values"] for c in self._functions()["columns"]}
        self.assertEqual(columns, {"crop": ["Wheat"]})

    def test_functions_api_lists_only_visible_numeric_columns(self):
        self.assertEqual(self._functions()["numeric_columns"], ["area_ha"])

    def test_stream_filter_on_visible_filterable_column_is_accepted(self):
        response = self._post(filter_column="crop", filter_value="Wheat")
        self.assertEqual(response.status_code, 302)

    def test_stream_filter_on_hidden_column_returns_400(self):
        for column in ("secret_note", "hidden_filterable", "unpoliced", "area_ha"):
            with self.subTest(column=column):
                response = self._post(filter_column=column, filter_value="x")
                self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_stream_base_on_visible_numeric_column_is_accepted(self):
        response = self._post(
            generic_function="",
            algorithm_choice="stream:column_sum",
            base_column="area_ha",
        )
        self.assertEqual(response.status_code, 302)

    def test_stream_base_on_hidden_column_returns_400(self):
        for column in ("secret_mass", "unpoliced"):
            with self.subTest(column=column):
                response = self._post(
                    generic_function="",
                    algorithm_choice="stream:column_sum",
                    base_column=column,
                )
                self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_feature_column_factor_on_hidden_column_returns_400(self):
        response = self._post(
            kwarg_name=["unit_yield", "mass"],
            kwarg_origin=["manual", "feature_column"],
            kwarg_value=["1", ""],
            kwarg_unit=["Mg / year", ""],
            kwarg_feature_column=["", "secret_mass"],
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_feature_column_factor_rejected_when_no_numeric_column_is_visible(self):
        GeoDatasetColumnPolicy.objects.filter(
            dataset=self.dataset, column_name="area_ha"
        ).update(is_visible=False)
        response = self._post(
            kwarg_name=["unit_yield", "mass"],
            kwarg_origin=["manual", "feature_column"],
            kwarg_value=["1", ""],
            kwarg_unit=["Mg / year", ""],
            kwarg_feature_column=["", "secret_mass"],
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())

    def test_functions_api_omits_lookup_tables_keyed_on_hidden_columns(self):
        usable = FactorLookupTable.objects.create(
            owner=self.user, name="By crop", key_columns=["crop"], unit=""
        )
        FactorLookupTable.objects.create(
            owner=self.user, name="By secret", key_columns=["secret_note"], unit=""
        )
        tables = self._functions()["lookup_tables"]
        self.assertEqual([t["id"] for t in tables], [usable.pk])

    def test_lookup_table_keyed_on_hidden_column_returns_400(self):
        table = FactorLookupTable.objects.create(
            owner=self.user,
            name="By secret note",
            key_columns=["secret_note"],
            unit="",
        )
        response = self._post(
            kwarg_name=["unit_yield", "factor"],
            kwarg_origin=["manual", "lookup_table"],
            kwarg_value=["1", ""],
            kwarg_unit=["Mg / year", ""],
            kwarg_lookup_table=["", str(table.pk)],
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InventoryStream.objects.exists())


class ScenarioDownloadSummaryAuthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.other_user = User.objects.create_user(
            username="other",
        )
        region = Region.objects.create(name="R", publication_status="published")
        catchment = Catchment.objects.create(
            name="C",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="S", owner=cls.owner, region=region, catchment=catchment
        )
        cls.review_scenario = Scenario.objects.create(
            name="S in review",
            owner=cls.owner,
            region=region,
            catchment=catchment,
            publication_status=Scenario.STATUS_REVIEW,
        )

    @staticmethod
    def _moderator():
        moderator = User.objects.create_user(username="mod")
        # get_for_model() is fed from a process-global cache that parallel test
        # workers inherit from their parent — query the row directly so the
        # permission is attached to the correct content type.
        ct = ContentType.objects.get(app_label="inventories", model="scenario")
        perm, _ = Permission.objects.get_or_create(
            codename="can_moderate_scenario",
            content_type=ct,
            defaults={"name": "Can moderate scenario"},
        )
        moderator.user_permissions.add(perm)
        return moderator

    def test_anonymous_is_denied(self):
        url = reverse(
            "scenario-download-summary", kwargs={"scenario_pk": self.scenario.pk}
        )
        response = self.client.get(url)
        self.assertNotEqual(response.status_code, 200)

    def test_non_owner_non_staff_is_denied(self):
        self.client.force_login(self.other_user)
        url = reverse(
            "scenario-download-summary", kwargs={"scenario_pk": self.scenario.pk}
        )
        response = self.client.get(url)
        self.assertIn(response.status_code, [403, 404])

    def test_owner_can_download(self):
        self.client.force_login(self.owner)
        url = reverse(
            "scenario-download-summary", kwargs={"scenario_pk": self.scenario.pk}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_editor_with_grant_can_download(self):
        self.scenario.add_editor(self.other_user, granted_by=self.owner)
        self.client.force_login(self.other_user)
        url = reverse(
            "scenario-download-summary", kwargs={"scenario_pk": self.scenario.pk}
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_staff_only_is_denied_on_private_scenario(self):
        """A bare is_staff flag never widens export access."""
        staff = User.objects.create_user(username="staff", is_staff=True)
        self.client.force_login(staff)
        url = reverse(
            "scenario-download-summary", kwargs={"scenario_pk": self.scenario.pk}
        )
        response = self.client.get(url)
        self.assertIn(response.status_code, [403, 404])

    def test_moderator_can_download_review_scenario(self):
        moderator = self._moderator()
        self.client.force_login(moderator)
        url = reverse(
            "scenario-download-summary",
            kwargs={"scenario_pk": self.review_scenario.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_moderator_is_denied_on_private_scenario(self):
        """Moderation rights apply to moderated states, not private rows."""
        moderator = self._moderator()
        self.client.force_login(moderator)
        url = reverse(
            "scenario-download-summary", kwargs={"scenario_pk": self.scenario.pk}
        )
        response = self.client.get(url)
        self.assertIn(response.status_code, [403, 404])


class ScenarioDownloadResultSummaryAuthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.other_user = User.objects.create_user(
            username="other",
        )
        region = Region.objects.create(name="R", publication_status="published")
        catchment = Catchment.objects.create(
            name="C",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="S", owner=cls.owner, region=region, catchment=catchment
        )
        cls.review_scenario = Scenario.objects.create(
            name="S in review",
            owner=cls.owner,
            region=region,
            catchment=catchment,
            publication_status=Scenario.STATUS_REVIEW,
        )

    @staticmethod
    def _moderator():
        moderator = User.objects.create_user(username="mod")
        # get_for_model() is fed from a process-global cache that parallel test
        # workers inherit from their parent — query the row directly so the
        # permission is attached to the correct content type.
        ct = ContentType.objects.get(app_label="inventories", model="scenario")
        perm, _ = Permission.objects.get_or_create(
            codename="can_moderate_scenario",
            content_type=ct,
            defaults={"name": "Can moderate scenario"},
        )
        moderator.user_permissions.add(perm)
        return moderator

    def test_anonymous_is_denied(self):
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.scenario.pk},
        )
        response = self.client.get(url)
        self.assertNotEqual(response.status_code, 200)

    def test_non_owner_non_staff_is_denied(self):
        self.client.force_login(self.other_user)
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.scenario.pk},
        )
        response = self.client.get(url)
        self.assertIn(response.status_code, [403, 404])

    def test_owner_can_download(self):
        self.client.force_login(self.owner)
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.scenario.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_editor_with_grant_can_download(self):
        self.scenario.add_editor(self.other_user, granted_by=self.owner)
        self.client.force_login(self.other_user)
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.scenario.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_staff_only_is_denied_on_private_scenario(self):
        """A bare is_staff flag never widens export access."""
        staff = User.objects.create_user(username="staff", is_staff=True)
        self.client.force_login(staff)
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.scenario.pk},
        )
        response = self.client.get(url)
        self.assertIn(response.status_code, [403, 404])

    def test_moderator_can_download_review_scenario(self):
        moderator = self._moderator()
        self.client.force_login(moderator)
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.review_scenario.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    def test_moderator_is_denied_on_private_scenario(self):
        """Moderation rights apply to moderated states, not private rows."""
        moderator = self._moderator()
        self.client.force_login(moderator)
        url = reverse(
            "scenario-download-result-summary",
            kwargs={"scenario_pk": self.scenario.pk},
        )
        response = self.client.get(url)
        self.assertIn(response.status_code, [403, 404])


class EvaluationStatusAuthTests(TestCase):
    @patch("inventories.views.AsyncResult")
    def test_anonymous_is_denied(self, mock_async):
        mock_async.return_value.status = "PENDING"
        mock_async.return_value.result = None
        mock_async.return_value.info = None
        url = reverse("scenario-evaluation-status", kwargs={"task_id": "fake-task-id"})
        response = self.client.get(url)
        self.assertNotEqual(response.status_code, 200)

    @patch("inventories.views.AsyncResult")
    def test_authenticated_can_access(self, mock_async):
        mock_async.return_value.status = "PENDING"
        mock_async.return_value.result = None
        mock_async.return_value.info = None
        user = User.objects.create_user(
            username="u",
        )
        self.client.force_login(user)
        session = self.client.session
        session["evaluation_task_ids"] = ["fake-task-id"]
        session.save()
        url = reverse("scenario-evaluation-status", kwargs={"task_id": "fake-task-id"})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

    @patch("inventories.views.AsyncResult")
    def test_other_users_session_cannot_access_task_id(self, mock_async):
        mock_async.return_value.status = "PENDING"
        mock_async.return_value.result = None
        mock_async.return_value.info = None
        owner_client = Client()
        owner_client.force_login(User.objects.create_user(username="task-owner"))
        session = owner_client.session
        session["evaluation_task_ids"] = ["owned-task-id"]
        session.save()

        other_client = Client()
        other_client.force_login(User.objects.create_user(username="task-outsider"))
        url = reverse("scenario-evaluation-status", kwargs={"task_id": "owned-task-id"})
        response = other_client.get(url)

        self.assertEqual(response.status_code, 404)
        mock_async.assert_not_called()

    @patch("inventories.views.AsyncResult")
    def test_unknown_task_id_returns_404(self, mock_async):
        mock_async.return_value.status = "PENDING"
        mock_async.return_value.result = None
        mock_async.return_value.info = None
        self.client.force_login(User.objects.create_user(username="task-user"))
        session = self.client.session
        session["evaluation_task_ids"] = ["another-task-id"]
        session.save()

        url = reverse(
            "scenario-evaluation-status", kwargs={"task_id": "unknown-task-id"}
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 404)
        mock_async.assert_not_called()


# ----------- Issue #205: Authorization bypass test --------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class ScenarioAddAlgorithmAuthBypassTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.models import Permission

        cls.owner_a = User.objects.create_user(
            username="owner_a",
        )
        cls.owner_b = User.objects.create_user(
            username="owner_b",
        )
        # Grant change permission so the owner passes UserPassesTestMixin for
        # editing their own private scenario (mirrors the standard test setup).
        change_perm = Permission.objects.get(codename="change_scenario")
        cls.owner_a.user_permissions.add(change_perm)
        region = Region.objects.create(name="R", publication_status="published")
        catchment = Catchment.objects.create(
            name="C",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.scenario_a = Scenario.objects.create(
            name="A", owner=cls.owner_a, region=region, catchment=catchment
        )
        cls.scenario_b = Scenario.objects.create(
            name="B", owner=cls.owner_b, region=region, catchment=catchment
        )
        # Minimal valid fixtures so post() can complete without raising.
        cls.feedstock = Material.objects.create(name="M", owner=cls.owner_a)
        geodataset = GeoDataset.objects.create(
            name="G", owner=cls.owner_a, region=region
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="A", geodataset=geodataset
        )

    def test_post_uses_url_pk_not_body_scenario(self):
        """post() must use the URL pk, ignoring any 'scenario' field in POST body."""
        from unittest.mock import patch

        self.client.force_login(self.owner_a)
        url = reverse(
            "scenario-add-configuration",
            kwargs={"pk": self.scenario_a.pk},
        )
        # Patch add_inventory_algorithm so no real side effects occur.
        with patch.object(Scenario, "add_inventory_algorithm") as mock_add:
            mock_add.return_value = None
            # Supply scenario_b in POST body; the view must use scenario_a
            # from the URL pk. Provide valid feedstock/algorithm so post()
            # completes and redirects rather than raising.
            response = self.client.post(
                url,
                {
                    "scenario": self.scenario_b.pk,
                    "feedstock": self.feedstock.pk,
                    "inventory_algorithm": self.algorithm.pk,
                },
            )
        # post() completed and redirected to scenario_a's detail page,
        # proving the URL pk (scenario_a) was used, not the body value.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("scenario-detail", kwargs={"pk": self.scenario_a.pk}),
        )
        mock_add.assert_called_once()


# ----------- Custom parameter values (user assumptions) --------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class ScenarioCustomParameterValueTests(TestCase):
    """Users pick a preset parameter value or provide their own assumption."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        change_perm = Permission.objects.get(codename="change_scenario")
        cls.owner.user_permissions.add(change_perm)

        region = Region.objects.create(name="R", publication_status="published")
        catchment = Catchment.objects.create(
            name="C",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="S", owner=cls.owner, region=region, catchment=catchment
        )
        cls.other_scenario = Scenario.objects.create(
            name="S2", owner=cls.owner, region=region, catchment=catchment
        )
        material = Material.objects.create(name="M", owner=cls.owner)
        cls.feedstock = material
        cls.geodataset = GeoDataset.objects.create(
            name="G", owner=cls.owner, region=region
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="A", geodataset=cls.geodataset
        )
        cls.algorithm.feedstocks.add(material)

        cls.parameter = InventoryAlgorithmParameter.objects.create(
            descriptive_name="Yield", short_name="yield", is_required=True
        )
        cls.parameter.inventory_algorithm.add(cls.algorithm)
        cls.preset = InventoryAlgorithmParameterValue.objects.create(
            name="Preset",
            parameter=cls.parameter,
            value=1.0,
            source="Literature",
            default=True,
        )

    def _post_data(self, **overrides):
        data = {
            "scenario": self.scenario.pk,
            "feedstock": self.feedstock.pk,
            "inventory_algorithm": self.algorithm.pk,
            f"parameter_{self.parameter.pk}": str(self.preset.pk),
        }
        data.update(overrides)
        return data

    def _add_url(self, scenario=None):
        return reverse(
            "scenario-add-configuration",
            kwargs={"pk": (scenario or self.scenario).pk},
        )

    def test_post_preset_value_uses_existing_value(self):
        self.client.force_login(self.owner)
        response = self.client.post(self._add_url(), self._post_data())
        self.assertEqual(response.status_code, 302)
        config = ScenarioInventoryConfiguration.objects.get(scenario=self.scenario)
        self.assertEqual(config.inventory_value, self.preset)

    def test_post_custom_value_creates_assumption_value(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            self._add_url(),
            self._post_data(
                **{
                    f"parameter_{self.parameter.pk}": "custom",
                    f"parameter_{self.parameter.pk}_custom_value": "3.5",
                    f"parameter_{self.parameter.pk}_custom_standard_deviation": "0.2",
                    f"parameter_{self.parameter.pk}_custom_source": "My estimate",
                }
            ),
        )
        self.assertEqual(response.status_code, 302)
        value = InventoryAlgorithmParameterValue.objects.get(
            parameter=self.parameter, is_custom=True
        )
        self.assertEqual(value.value, 3.5)
        self.assertEqual(value.standard_deviation, 0.2)
        self.assertEqual(value.source, "My estimate")
        self.assertFalse(value.default)
        config = ScenarioInventoryConfiguration.objects.get(scenario=self.scenario)
        self.assertEqual(config.inventory_value, value)

    def test_post_custom_value_defaults_source(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            self._add_url(),
            self._post_data(
                **{
                    f"parameter_{self.parameter.pk}": "custom",
                    f"parameter_{self.parameter.pk}_custom_value": "7.0",
                }
            ),
        )
        self.assertEqual(response.status_code, 302)
        value = InventoryAlgorithmParameterValue.objects.get(
            parameter=self.parameter, is_custom=True
        )
        self.assertEqual(value.source, "User assumption")
        self.assertIsNone(value.standard_deviation)

    def test_post_custom_value_invalid_returns_400(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            self._add_url(),
            self._post_data(
                **{
                    f"parameter_{self.parameter.pk}": "custom",
                    f"parameter_{self.parameter.pk}_custom_value": "not-a-number",
                }
            ),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=self.scenario
            ).exists()
        )
        self.assertFalse(
            InventoryAlgorithmParameterValue.objects.filter(is_custom=True).exists()
        )

    def test_post_custom_value_rejected_for_selection_parameter(self):
        selection_parameter = InventoryAlgorithmParameter.objects.create(
            descriptive_name="Method", short_name="method"
        )
        selection_parameter.inventory_algorithm.add(self.algorithm)
        InventoryAlgorithmParameterValue.objects.create(
            name="Option A",
            parameter=selection_parameter,
            value=1.0,
            type=InventoryAlgorithmParameterValue.ValueType.SELECTION,
            default=True,
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            self._add_url(),
            self._post_data(
                **{
                    f"parameter_{selection_parameter.pk}": "custom",
                    f"parameter_{selection_parameter.pk}_custom_value": "5.0",
                }
            ),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            InventoryAlgorithmParameterValue.objects.filter(
                parameter=selection_parameter, is_custom=True
            ).exists()
        )

    def test_update_view_accepts_custom_value(self):
        self.scenario.add_inventory_algorithm(
            self.feedstock, self.algorithm, {self.parameter: [self.preset]}
        )
        self.client.force_login(self.owner)
        url = reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )
        response = self.client.post(
            url,
            self._post_data(
                **{
                    f"parameter_{self.parameter.pk}": "custom",
                    f"parameter_{self.parameter.pk}_custom_value": "8.25",
                    f"parameter_{self.parameter.pk}_custom_source": "Site visit",
                }
            ),
        )
        self.assertEqual(response.status_code, 302)
        config = ScenarioInventoryConfiguration.objects.get(scenario=self.scenario)
        self.assertEqual(config.inventory_value.value, 8.25)
        self.assertTrue(config.inventory_value.is_custom)
        self.assertEqual(config.inventory_value.source, "Site visit")

    def test_custom_values_do_not_become_algorithm_defaults(self):
        custom = InventoryAlgorithmParameterValue.objects.create(
            name="",
            parameter=self.parameter,
            value=9.9,
            is_custom=True,
            default=False,
        )
        defaults = self.algorithm.default_values()[self.parameter]
        self.assertNotIn(custom, defaults)
        self.assertIn(self.preset, defaults)

    def test_parameters_api_returns_source_and_hides_custom_values(self):
        custom = InventoryAlgorithmParameterValue.objects.create(
            name="",
            parameter=self.parameter,
            value=9.9,
            is_custom=True,
            default=False,
        )
        self.client.force_login(self.owner)
        url = reverse(
            "api-inventoryalgorithm-parameters",
            kwargs={"algorithm_pk": self.algorithm.pk},
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        target = next(p for p in response.json() if p["id"] == self.parameter.pk)
        value_ids = [v["id"] for v in target["values"]]
        self.assertIn(self.preset.id, value_ids)
        self.assertNotIn(custom.id, value_ids)
        preset_payload = next(v for v in target["values"] if v["id"] == self.preset.id)
        self.assertEqual(preset_payload["source"], "Literature")
        self.assertIn("type", preset_payload)
        self.assertIn("is_custom", preset_payload)

    def test_parameters_api_includes_custom_values_configured_in_scenario(self):
        custom = InventoryAlgorithmParameterValue.objects.create(
            name="",
            parameter=self.parameter,
            value=9.9,
            is_custom=True,
            default=False,
        )
        ScenarioInventoryConfiguration.objects.create(
            scenario=self.scenario,
            feedstock=self.feedstock,
            geodataset=self.geodataset,
            inventory_algorithm=self.algorithm,
            inventory_parameter=self.parameter,
            inventory_value=custom,
        )
        self.client.force_login(self.owner)
        url = reverse(
            "api-inventoryalgorithm-parameters",
            kwargs={"algorithm_pk": self.algorithm.pk},
        )

        response = self.client.get(url, {"scenario": self.scenario.pk})
        target = next(p for p in response.json() if p["id"] == self.parameter.pk)
        value_ids = [v["id"] for v in target["values"]]
        self.assertIn(custom.id, value_ids)

        response = self.client.get(url, {"scenario": self.other_scenario.pk})
        target = next(p for p in response.json() if p["id"] == self.parameter.pk)
        value_ids = [v["id"] for v in target["values"]]
        self.assertNotIn(custom.id, value_ids)

    def _update_url(self):
        return reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )

    def test_update_view_heading_describes_update(self):
        self.scenario.add_inventory_algorithm(
            self.feedstock, self.algorithm, {self.parameter: [self.preset]}
        )
        self.client.force_login(self.owner)
        response = self.client.get(self._update_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Add an algorithm")
        self.assertContains(response, "Change the algorithm configuration")

    def test_update_view_renders_form_media_and_selected_options(self):
        self.scenario.add_inventory_algorithm(
            self.feedstock, self.algorithm, {self.parameter: [self.preset]}
        )
        self.client.force_login(self.owner)
        response = self.client.get(self._update_url())
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        for script in response.context["form"].media.render_js():
            self.assertIn(script, content)
        for element_id in re.findall(r'getElementById\("([^"]+)"\)', content):
            self.assertIn(f'id="{element_id}"', content)
        for obj in (self.feedstock, self.geodataset, self.algorithm):
            self.assertRegex(
                content,
                rf"allOptions\['{obj.pk}'\] = \{{\s*'id': '{obj.pk}',\s*"
                rf"'name': '{re.escape(escapejs(obj.name))}'",
            )

    def _other_users_custom_value(self):
        stranger = User.objects.create_user(
            username="stranger",
        )
        foreign_scenario = Scenario.objects.create(
            name="Foreign",
            owner=stranger,
            region=self.scenario.region,
            catchment=self.scenario.catchment,
        )
        custom = InventoryAlgorithmParameterValue.objects.create(
            name="",
            parameter=self.parameter,
            value=42.0,
            source="Private note",
            is_custom=True,
        )
        ScenarioInventoryConfiguration.objects.create(
            scenario=foreign_scenario,
            feedstock=self.feedstock,
            geodataset=self.geodataset,
            inventory_algorithm=self.algorithm,
            inventory_parameter=self.parameter,
            inventory_value=custom,
        )
        return foreign_scenario, custom

    def test_update_view_invalid_custom_value_keeps_existing_configuration(self):
        self.scenario.add_inventory_algorithm(
            self.feedstock, self.algorithm, {self.parameter: [self.preset]}
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            self._update_url(),
            self._post_data(
                **{
                    f"parameter_{self.parameter.pk}": "custom",
                    f"parameter_{self.parameter.pk}_custom_value": "not-a-number",
                }
            ),
        )
        self.assertEqual(response.status_code, 400)
        config = ScenarioInventoryConfiguration.objects.get(scenario=self.scenario)
        self.assertEqual(config.inventory_value, self.preset)
        self.assertFalse(
            InventoryAlgorithmParameterValue.objects.filter(is_custom=True).exists()
        )

    def test_update_view_keeps_previously_configured_custom_value(self):
        custom = InventoryAlgorithmParameterValue.objects.create(
            name="", parameter=self.parameter, value=9.9, is_custom=True
        )
        self.scenario.add_inventory_algorithm(
            self.feedstock, self.algorithm, {self.parameter: [custom]}
        )
        self.client.force_login(self.owner)
        response = self.client.post(
            self._update_url(),
            self._post_data(**{f"parameter_{self.parameter.pk}": str(custom.pk)}),
        )
        self.assertEqual(response.status_code, 302)
        config = ScenarioInventoryConfiguration.objects.get(scenario=self.scenario)
        self.assertEqual(config.inventory_value, custom)

    def test_add_view_parameter_script_targets_rendered_elements(self):
        self.client.force_login(self.owner)
        response = self.client.get(self._add_url())
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        for element_id in re.findall(r'getElementById\("([^"]+)"\)', content):
            self.assertIn(f'id="{element_id}"', content)

    def test_post_rejects_custom_value_of_other_scenario(self):
        _, foreign_custom = self._other_users_custom_value()
        self.client.force_login(self.owner)
        response = self.client.post(
            self._add_url(),
            self._post_data(
                **{f"parameter_{self.parameter.pk}": str(foreign_custom.pk)}
            ),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=self.scenario
            ).exists()
        )

    def test_parameters_api_hides_custom_values_of_inaccessible_scenario(self):
        foreign_scenario, foreign_custom = self._other_users_custom_value()
        url = reverse(
            "api-inventoryalgorithm-parameters",
            kwargs={"algorithm_pk": self.algorithm.pk},
        )
        self.client.force_login(self.owner)
        response = self.client.get(url, {"scenario": foreign_scenario.pk})
        self.assertEqual(response.status_code, 200)
        target = next(p for p in response.json() if p["id"] == self.parameter.pk)
        self.assertNotIn(foreign_custom.id, [v["id"] for v in target["values"]])

    def test_parameters_api_ignores_malformed_scenario_parameter(self):
        url = reverse(
            "api-inventoryalgorithm-parameters",
            kwargs={"algorithm_pk": self.algorithm.pk},
        )
        self.client.force_login(self.owner)
        for malformed in ("not-a-pk", "\u00b2", "\u0663"):
            response = self.client.get(url, {"scenario": malformed})
            self.assertEqual(response.status_code, 200, malformed)

    def test_custom_value_is_never_default(self):
        custom = InventoryAlgorithmParameterValue.objects.create(
            name="", parameter=self.parameter, value=3.5, is_custom=True, default=True
        )
        custom.refresh_from_db()
        self.preset.refresh_from_db()
        self.assertFalse(custom.default)
        self.assertTrue(self.preset.default)
        self.assertIn(self.preset, self.algorithm.default_values()[self.parameter])


class ScenarioDetailViewRunTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create(username="scenario-run-owner")
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        cls.scenario = Scenario.objects.create(
            name="Run Scenario",
            owner=cls.owner,
            region=Region.objects.create(name="Run Region"),
        )

    def setUp(self):
        self.client.force_login(self.owner)

    @patch("inventories.views.start_inventory_run")
    def test_post_starts_run_through_serialized_entry_point(self, start_run):
        task_id = uuid4()
        start_run.return_value = True
        with patch("inventories.views.uuid4", return_value=task_id):
            response = self.client.post(
                reverse("scenario-detail", kwargs={"pk": self.scenario.pk})
            )

        self.assertRedirects(
            response,
            reverse("scenario-result", args=[self.scenario.pk]),
            fetch_redirect_response=False,
        )
        start_run.assert_called_once_with(self.scenario.pk, task_id=str(task_id))
        self.assertEqual(self.client.session["evaluation_task_ids"], [str(task_id)])

    @patch("inventories.tasks.run_inventory")
    def test_post_does_not_enqueue_second_run_while_running(self, run_inventory_task):
        self.scenario.set_status(ScenarioStatus.Status.RUNNING)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("scenario-detail", kwargs={"pk": self.scenario.pk})
            )

        run_inventory_task.delay.assert_not_called()

    def test_progress_page_lists_only_algorithm_tasks(self):
        algorithm = InventoryAlgorithm.objects.create(
            name="Progress Algorithm",
            geodataset=GeoDataset.objects.create(
                name="Progress Dataset", region=self.scenario.region
            ),
        )
        self.scenario.set_status(ScenarioStatus.Status.RUNNING)
        RunningTask.objects.create(
            scenario=self.scenario, algorithm=algorithm, uuid=uuid4()
        )
        RunningTask.objects.create(scenario=self.scenario, uuid=uuid4())

        response = self.client.get(reverse("scenario-result", args=[self.scenario.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [task["algorithm_name"] for task in response.context["task_list"]["tasks"]],
            ["Progress Algorithm"],
        )


class ScenarioDetailRunAuthorizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        cls.other_user = User.objects.create_user(
            username="other",
        )
        region = Region.objects.create(name="R", publication_status="published")
        catchment = Catchment.objects.create(
            name="C",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.private_scenario = Scenario.objects.create(
            name="Private", owner=cls.owner, region=region, catchment=catchment
        )
        cls.published_scenario = Scenario.objects.create(
            name="Published",
            owner=cls.owner,
            region=region,
            catchment=catchment,
            publication_status="published",
        )

    def detail_url(self, scenario):
        return reverse("scenario-detail", kwargs={"pk": scenario.pk})

    @patch("inventories.views.start_inventory_run")
    def test_anonymous_cannot_run_published_scenario(self, mock_run):
        response = self.client.post(self.detail_url(self.published_scenario))

        self.assertEqual(response.status_code, 403)
        mock_run.assert_not_called()
        self.published_scenario.scenariostatus.refresh_from_db()
        self.assertEqual(
            self.published_scenario.scenariostatus.status,
            ScenarioStatus.Status.CHANGED,
        )

    @patch("inventories.views.start_inventory_run")
    def test_non_owner_cannot_run_published_scenario(self, mock_run):
        self.client.force_login(self.other_user)

        response = self.client.post(self.detail_url(self.published_scenario))

        self.assertEqual(response.status_code, 403)
        mock_run.assert_not_called()

    @patch("inventories.views.start_inventory_run")
    def test_owner_can_run_private_scenario(self, mock_run):
        self.client.force_login(self.owner)

        response = self.client.post(self.detail_url(self.private_scenario))

        self.assertRedirects(
            response,
            reverse("scenario-result", kwargs={"pk": self.private_scenario.pk}),
            fetch_redirect_response=False,
        )
        mock_run.assert_called_once()
        self.assertEqual(mock_run.call_args.args, (self.private_scenario.pk,))
        self.assertIn("task_id", mock_run.call_args.kwargs)

    def test_anonymous_can_view_published_scenario_without_run_form(self):
        response = self.client.get(self.detail_url(self.published_scenario))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="run"')

    def test_owner_sees_run_form_on_private_scenario(self):
        self.client.force_login(self.owner)

        response = self.client.get(self.detail_url(self.private_scenario))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="run"')


class ScenarioInventoryEditLinkTests(TestCase):
    """The per-inventory "Edit" link follows policy.can_edit: staff see it
    even on published scenarios, owners only on unpublished ones."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        cls.staff = User.objects.create_user(username="staff", is_staff=True)
        region = Region.objects.create(name="R", publication_status="published")
        catchment = Catchment.objects.create(
            name="C",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.published_scenario = Scenario.objects.create(
            name="Published",
            owner=cls.owner,
            region=region,
            catchment=catchment,
            publication_status="published",
        )
        cls.private_scenario = Scenario.objects.create(
            name="Private", owner=cls.owner, region=region, catchment=catchment
        )
        feedstock = Material.objects.create(name="M", owner=cls.owner)
        geodataset = GeoDataset.objects.create(name="G", owner=cls.owner, region=region)
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="A", geodataset=geodataset
        )
        cls.algorithm.feedstocks.add(feedstock)
        cls.feedstock = feedstock
        for scenario in (cls.published_scenario, cls.private_scenario):
            ScenarioInventoryConfiguration.objects.create(
                scenario=scenario,
                feedstock=feedstock,
                geodataset=geodataset,
                inventory_algorithm=cls.algorithm,
            )

    def edit_url(self, scenario):
        return reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )

    def detail(self, scenario):
        return self.client.get(reverse("scenario-detail", kwargs={"pk": scenario.pk}))

    def test_staff_does_not_see_edit_link_on_published_scenario(self):
        # Published scenarios are frozen: not even administrators may edit
        # them, so the affordance stays hidden.
        self.client.force_login(self.staff)

        response = self.detail(self.published_scenario)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.edit_url(self.published_scenario))

    def test_owner_does_not_see_edit_link_on_published_scenario(self):
        self.client.force_login(self.owner)

        response = self.detail(self.published_scenario)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.edit_url(self.published_scenario))

    def test_owner_sees_edit_link_on_private_scenario(self):
        self.client.force_login(self.owner)

        response = self.detail(self.private_scenario)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.edit_url(self.private_scenario))


# ----------- Missing-object lookups must return 404, not 500 ----------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class ScenarioConfigurationObjectLookupTests(TestCase):
    """User-controlled ids in the scenario configuration and result-map views
    must produce 404 instead of an unhandled DoesNotExist/ValueError (500)."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        change_perm = Permission.objects.get(codename="change_scenario")
        cls.owner.user_permissions.add(change_perm)
        cls.region = Region.objects.create(name="R", publication_status="published")
        cls.catchment = Catchment.objects.create(
            name="C",
            region=cls.region,
            parent_region=cls.region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="S", owner=cls.owner, region=cls.region, catchment=cls.catchment
        )
        cls.material = Material.objects.create(name="M", owner=cls.owner)
        cls.feedstock = cls.material
        cls.geodataset = GeoDataset.objects.create(
            name="G", owner=cls.owner, region=cls.region
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="A", geodataset=cls.geodataset
        )
        cls.algorithm.feedstocks.add(cls.material)
        cls.parameter = InventoryAlgorithmParameter.objects.create(
            descriptive_name="P", short_name="p"
        )
        cls.parameter.inventory_algorithm.add(cls.algorithm)
        cls.value = InventoryAlgorithmParameterValue.objects.create(
            name="V", parameter=cls.parameter, value=1.0
        )

    def setUp(self):
        self.client.force_login(self.owner)

    def add_url(self):
        return reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk})

    def update_url(self):
        return reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )

    def remove_url(self):
        return reverse(
            "scenario-remove-algorithm",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )

    def result_map_url(self, scenario_pk=None, algorithm_pk=None, feedstock_pk=None):
        return reverse(
            "scenario-result-map",
            kwargs={
                "pk": scenario_pk or self.scenario.pk,
                "algorithm_pk": algorithm_pk or self.algorithm.pk,
                "feedstock_pk": feedstock_pk or self.feedstock.pk,
            },
        )

    # --- ScenarioAddInventoryAlgorithmView ---

    def test_add_view_missing_scenario_returns_404(self):
        url = reverse("scenario-add-configuration", kwargs={"pk": 999999})
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {}).status_code, 404)

    def test_add_view_post_unknown_feedstock_returns_404(self):
        response = self.client.post(
            self.add_url(),
            {"feedstock": 999999, "inventory_algorithm": self.algorithm.pk},
        )
        self.assertEqual(response.status_code, 404)

    def test_add_view_post_unknown_algorithm_returns_404(self):
        response = self.client.post(
            self.add_url(),
            {"feedstock": self.feedstock.pk, "inventory_algorithm": 999999},
        )
        self.assertEqual(response.status_code, 404)

    def test_add_view_post_malformed_feedstock_returns_404(self):
        response = self.client.post(
            self.add_url(),
            {"feedstock": "not-a-number", "inventory_algorithm": self.algorithm.pk},
        )
        self.assertEqual(response.status_code, 404)

    def test_add_view_post_unknown_parameter_value_returns_404(self):
        response = self.client.post(
            self.add_url(),
            {
                "feedstock": self.feedstock.pk,
                "inventory_algorithm": self.algorithm.pk,
                f"parameter_{self.parameter.pk}": 999999,
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_add_view_post_unavailable_feedstock_returns_404(self):
        unavailable_feedstock = Material.objects.create(
            name="Unusable", owner=self.owner
        )
        response = self.client.post(
            self.add_url(),
            {
                "feedstock": unavailable_feedstock.pk,
                "inventory_algorithm": self.algorithm.pk,
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=self.scenario
            ).exists()
        )

    # --- ScenarioAlgorithmConfigurationUpdateView ---

    def test_update_view_missing_scenario_returns_404(self):
        url = reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": 999999,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {}).status_code, 404)

    def test_update_view_get_unknown_algorithm_returns_404(self):
        url = reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": 999999,
            },
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)

    def test_update_view_post_unknown_feedstock_returns_404_without_mutation(self):
        ScenarioInventoryConfiguration.objects.create(
            scenario=self.scenario,
            feedstock=self.feedstock,
            geodataset=self.geodataset,
            inventory_algorithm=self.algorithm,
            inventory_parameter=self.parameter,
            inventory_value=self.value,
        )
        response = self.client.post(
            self.update_url(),
            {"feedstock": 999999, "inventory_algorithm": self.algorithm.pk},
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=self.scenario,
                feedstock=self.feedstock,
                inventory_algorithm=self.algorithm,
            ).exists(),
            "existing configuration must survive a failed update POST",
        )

    def test_update_view_post_unknown_parameter_value_returns_404(self):
        response = self.client.post(
            self.update_url(),
            {
                "feedstock": self.feedstock.pk,
                "inventory_algorithm": self.algorithm.pk,
                f"parameter_{self.parameter.pk}": 999999,
            },
        )
        self.assertEqual(response.status_code, 404)

    def test_update_view_failed_add_rolls_back_removed_configuration(self):
        """An existing but unavailable feedstock fails inside add_inventory_algorithm;
        the atomic block must roll back the removal of the old configuration."""
        config = ScenarioInventoryConfiguration.objects.create(
            scenario=self.scenario,
            feedstock=self.feedstock,
            geodataset=self.geodataset,
            inventory_algorithm=self.algorithm,
            inventory_parameter=self.parameter,
            inventory_value=self.value,
        )
        unavailable_feedstock = Material.objects.create(
            name="Unusable", owner=self.owner
        )
        response = self.client.post(
            self.update_url(),
            {
                "feedstock": unavailable_feedstock.pk,
                "inventory_algorithm": self.algorithm.pk,
            },
        )
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            ScenarioInventoryConfiguration.objects.filter(pk=config.pk).exists(),
            "failed update must roll back the removal of the old configuration",
        )

    # --- ScenarioRemoveInventoryAlgorithmView ---

    def test_remove_view_missing_scenario_returns_404(self):
        url = reverse(
            "scenario-remove-algorithm",
            kwargs={
                "scenario_pk": 999999,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )
        with self.assertLogs("django.request", "WARNING") as logs:
            response = self.client.post(url)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            any("Not Found" in line and url in line for line in logs.output),
            logs.output,
        )

    def test_remove_view_unknown_algorithm_returns_404(self):
        url = reverse(
            "scenario-remove-algorithm",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.feedstock.pk,
                "algorithm_pk": 999999,
            },
        )
        with self.assertLogs("django.request", "WARNING") as logs:
            response = self.client.post(url)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            any("Not Found" in line and url in line for line in logs.output),
            logs.output,
        )

    def test_remove_view_unknown_feedstock_returns_404(self):
        url = reverse(
            "scenario-remove-algorithm",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": 999999,
                "algorithm_pk": self.algorithm.pk,
            },
        )
        with self.assertLogs("django.request", "WARNING") as logs:
            response = self.client.post(url)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(
            any("Not Found" in line and url in line for line in logs.output),
            logs.output,
        )

    # --- ScenarioResultDetailMapView ---

    def test_result_map_unknown_scenario_returns_404(self):
        self.client.logout()
        response = self.client.get(self.result_map_url(scenario_pk=999999))
        self.assertEqual(response.status_code, 404)

    def test_result_map_unknown_algorithm_returns_404(self):
        self.client.logout()
        response = self.client.get(self.result_map_url(algorithm_pk=999999))
        self.assertEqual(response.status_code, 404)

    def test_result_map_missing_layer_returns_404(self):
        self.client.logout()
        response = self.client.get(self.result_map_url())
        self.assertEqual(response.status_code, 404)


class ScenarioResultMapTestCase(TestCase):
    """The result map and its GeoJSON endpoints show the stored result layer
    to everyone who may read the scenario, and to nobody else."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.other_user = User.objects.create_user(username="other")
        cls.region = Region.objects.create(
            name="Result Region", publication_status="published"
        )
        cls.catchment = Catchment.objects.create(
            name="Result Catchment",
            region=cls.region,
            parent_region=cls.region,
            publication_status="published",
        )
        cls.feedstock = Material.objects.create(
            name="Result Feedstock", publication_status="published"
        )
        geodataset = GeoDataset.objects.create(
            name="Result Dataset", region=cls.region, publication_status="published"
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="Result Algorithm", geodataset=geodataset
        )
        cls.published_scenario = Scenario.objects.create(
            name="Published Result Scenario",
            owner=cls.owner,
            region=cls.region,
            catchment=cls.catchment,
            publication_status="published",
        )
        cls.private_scenario = Scenario.objects.create(
            name="Private Result Scenario",
            owner=cls.owner,
            region=cls.region,
            catchment=cls.catchment,
        )

    def setUp(self):
        self.published_layer = self.create_layer(self.published_scenario)
        self.private_layer = self.create_layer(self.private_scenario)

    def create_layer(self, scenario, total=100.0, yields=(12.5,)):
        layer, _ = Layer.objects.create_or_replace(
            name="Result layer",
            scenario=scenario,
            feedstock=self.feedstock,
            algorithm=self.algorithm,
            results={
                "features": [
                    {
                        "geom": MultiPolygon(
                            Polygon(((i, 0), (i, 1), (i + 1, 1), (i, 0)))
                        ),
                        "yield": value,
                    }
                    for i, value in enumerate(yields)
                ],
                "aggregated_values": [
                    {"name": "Total production", "value": total, "unit": "Mg/a"}
                ],
            },
        )
        return layer

    def map_url(self, scenario):
        return reverse(
            "scenario-result-map",
            kwargs={
                "pk": scenario.pk,
                "algorithm_pk": self.algorithm.pk,
                "feedstock_pk": self.feedstock.pk,
            },
        )

    def geojson_url(self, layer):
        return reverse("data-result-layer", kwargs={"layer_name": layer.table_name})

    def version_url(self, layer):
        return reverse(
            "data-result-layer-version", kwargs={"layer_name": layer.table_name}
        )

    def test_result_map_of_private_scenario_is_hidden_from_other_users(self):
        response = self.client.get(self.map_url(self.private_scenario))
        self.assertEqual(response.status_code, 404)

        self.client.force_login(self.other_user)
        response = self.client.get(self.map_url(self.private_scenario))
        self.assertEqual(response.status_code, 404)

    def test_owner_sees_result_map_of_private_scenario(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.map_url(self.private_scenario))
        self.assertEqual(response.status_code, 200)

    def test_result_map_loads_result_layer_features(self):
        response = self.client.get(self.map_url(self.published_scenario))

        self.assertEqual(response.status_code, 200)
        map_config = response.context["map_config"]
        self.assertTrue(map_config["loadFeatures"])
        self.assertEqual(
            map_config["featuresLayerGeometriesUrl"],
            self.geojson_url(self.published_layer),
        )

    def test_result_map_sidebar_shows_result_cards_without_filter_tabs(self):
        response = self.client.get(self.map_url(self.published_scenario))

        self.assertNotContains(response, 'id="filters-tab"')
        self.assertContains(response, "Source information")
        self.assertContains(response, "Total production")

    def test_result_map_breadcrumbs_lead_back_to_scenario_results(self):
        response = self.client.get(self.map_url(self.published_scenario))

        self.assertEqual(response.context["breadcrumb_module_label"], "Inventories")
        self.assertEqual(response.context["breadcrumb_section_label"], "Scenarios")
        self.assertEqual(
            response.context["breadcrumb_object_label"], self.published_scenario.name
        )
        self.assertEqual(
            response.context["breadcrumb_object_url"],
            reverse("scenario-result", kwargs={"pk": self.published_scenario.pk}),
        )
        self.assertEqual(response.context["breadcrumb_action_label"], "Result map")

    def test_anonymous_user_gets_geojson_of_published_result_layer(self):
        response = self.client.get(self.geojson_url(self.published_layer))

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["type"], "FeatureCollection")
        self.assertEqual(len(data["features"]), 1)
        self.assertEqual(data["features"][0]["properties"]["yield"], 12.5)
        self.assertTrue(response.headers.get("X-Data-Version"))

    def test_geojson_of_private_result_layer_is_hidden_from_other_users(self):
        for url in (
            self.geojson_url(self.private_layer),
            self.version_url(self.private_layer),
        ):
            self.client.logout()
            self.assertEqual(self.client.get(url).status_code, 404)
            self.client.force_login(self.other_user)
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_owner_gets_geojson_of_private_result_layer(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.geojson_url(self.private_layer))
        self.assertEqual(response.status_code, 200)

    def test_unknown_result_layer_returns_404(self):
        response = self.client.get(
            reverse("data-result-layer", kwargs={"layer_name": "missing"})
        )
        self.assertEqual(response.status_code, 404)

    def test_version_changes_when_results_are_recomputed(self):
        geojson_response = self.client.get(self.geojson_url(self.published_layer))
        version = self.client.get(self.version_url(self.published_layer)).json()[
            "version"
        ]
        self.assertEqual(version, geojson_response.headers["X-Data-Version"])

        self.create_layer(self.published_scenario, total=200.0)

        new_version = self.client.get(self.version_url(self.published_layer)).json()[
            "version"
        ]
        self.assertNotEqual(new_version, version)

    def test_version_changes_when_feature_values_change_with_same_totals(self):
        self.create_layer(self.published_scenario, yields=(10.0, 12.0))
        version = self.client.get(self.version_url(self.published_layer)).json()[
            "version"
        ]

        self.create_layer(self.published_scenario, yields=(12.0, 10.0))

        new_version = self.client.get(self.version_url(self.published_layer)).json()[
            "version"
        ]
        self.assertNotEqual(new_version, version)

    def test_private_result_layer_responses_are_not_cacheable(self):
        self.client.force_login(self.owner)
        for url in (
            self.geojson_url(self.private_layer),
            self.version_url(self.private_layer),
        ):
            response = self.client.get(url)
            self.assertIn("no-store", response.headers.get("Cache-Control", ""))

    def test_published_result_layer_responses_are_cacheable(self):
        response = self.client.get(self.geojson_url(self.published_layer))
        self.assertNotIn("no-store", response.headers.get("Cache-Control", ""))

    def test_result_page_links_to_result_map(self):
        self.published_scenario.set_status(ScenarioStatus.Status.FINISHED)

        response = self.client.get(
            reverse("scenario-result", kwargs={"pk": self.published_scenario.pk})
        )

        self.assertContains(response, self.map_url(self.published_scenario))

    def test_result_page_omits_seasonal_chart_without_seasonal_data(self):
        self.published_scenario.set_status(ScenarioStatus.Status.FINISHED)

        response = self.client.get(
            reverse("scenario-result", kwargs={"pk": self.published_scenario.pk})
        )

        self.assertIn("productionPerFeedstockBarChart", response.context["charts"])
        self.assertNotIn("seasonalFeedstockBarChart", response.context["charts"])
        self.assertNotContains(response, "Seasonal distribution of feedstocks")


class ScenarioCatchmentSelectorTestCase(TestCase):
    """The scenario form's catchment selector offers the catchments of the
    region chosen in the region selector."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create(username="owner")
        cls.region = Region.objects.create(
            name="Selected Region", publication_status="published"
        )
        other_region = Region.objects.create(
            name="Other Region", publication_status="published"
        )
        cls.region_catchment = Catchment.objects.create(
            name="Region Catchment",
            region=cls.region,
            publication_status="published",
        )
        cls.drawn_catchment = Catchment.objects.create(
            name="Drawn Catchment",
            owner=cls.owner,
            region=Region.objects.create(name="Drawn Catchment"),
            parent_region=cls.region,
        )
        cls.unrelated_catchment = Catchment.objects.create(
            name="Unrelated Catchment",
            region=other_region,
            parent_region=other_region,
            publication_status="published",
        )

    def get_selector_options(self):
        from ..forms import ScenarioModelForm

        source, lookup = ScenarioModelForm.base_fields["catchment"].config.filter_by
        response = self.client.get(
            reverse("catchment-autocomplete"),
            {"f": f"'{source}__{lookup}={self.region.pk}'"},
        )
        self.assertEqual(response.status_code, 200)
        return {item["name"] for item in response.json()["results"]}

    def test_offers_catchment_of_selected_region(self):
        self.assertIn("Region Catchment", self.get_selector_options())

    def test_offers_own_catchment_drawn_inside_selected_region(self):
        self.client.force_login(self.owner)
        self.assertIn("Drawn Catchment", self.get_selector_options())

    def test_excludes_catchments_of_other_regions(self):
        self.client.force_login(self.owner)
        self.assertNotIn("Unrelated Catchment", self.get_selector_options())

    def test_direct_relational_filter_still_targets_related_field(self):
        response = self.client.get(
            reverse("catchment-autocomplete"),
            {"f": "'region__name=Selected Region'"},
        )
        self.assertEqual(response.status_code, 200)
        names = {item["name"] for item in response.json()["results"]}
        self.assertEqual(names, {"Region Catchment"})


class ScenarioPresentationTestCase(TestCase):
    """Scenario, progress and result pages present a scenario for a live demo."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="owner")
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        region = Region.objects.create(
            name="Demo Region", publication_status="published"
        )
        catchment = Catchment.objects.create(
            name="Demo Catchment",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.feedstock = Material.objects.create(
            name="Clover grass", publication_status="published"
        )
        geodataset = GeoDataset.objects.create(
            name="Grassland", region=region, publication_status="published"
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="Grassland protein", geodataset=geodataset
        )
        cls.algorithm.feedstocks.add(cls.feedstock)
        parameter = InventoryAlgorithmParameter.objects.create(
            descriptive_name="Protein recovery", short_name="recovery", unit="%"
        )
        parameter.inventory_algorithm.add(cls.algorithm)
        value = InventoryAlgorithmParameterValue.objects.create(
            name="Default recovery",
            parameter=parameter,
            value=12.0,
            source="Thomas 2025",
            default=True,
        )
        cls.scenario = Scenario.objects.create(
            name="Grass to protein",
            description="Turns **clover grass** into protein.",
            owner=cls.owner,
            region=region,
            catchment=catchment,
            publication_status="published",
        )
        ScenarioInventoryConfiguration.objects.create(
            scenario=cls.scenario,
            feedstock=cls.feedstock,
            geodataset=geodataset,
            inventory_algorithm=cls.algorithm,
            inventory_parameter=parameter,
            inventory_value=value,
        )

    def detail(self):
        return self.client.get(reverse("scenario-detail", args=[self.scenario.pk]))

    def test_detail_map_draws_the_published_region_and_catchment(self):
        response = self.detail()

        view = response.context["view"]
        self.assertEqual(view.get_region_feature_id(), self.scenario.region_id)
        self.assertEqual(view.get_catchment_feature_id(), self.scenario.catchment_id)

    def test_detail_map_skips_private_region_and_catchment_of_others(self):
        region = Region.objects.create(name="Private region", owner=self.owner)
        catchment = Catchment.objects.create(
            name="Private catchment",
            region=region,
            parent_region=region,
            owner=self.owner,
        )
        Scenario.objects.filter(pk=self.scenario.pk).update(
            region=region, catchment=catchment
        )

        response = self.detail()

        view = response.context["view"]
        self.assertIsNone(view.get_region_feature_id())
        self.assertIsNone(view.get_catchment_feature_id())

    def evaluation_status(self, scenario=None):
        scenario = scenario or self.scenario
        return self.client.get(
            reverse("scenario-evaluation-run-status", args=[scenario.pk])
        )

    @patch("inventories.views.AsyncResult")
    def test_evaluation_status_reports_algorithm_tasks_to_anonymous_readers(
        self, mock_async
    ):
        mock_async.return_value.status = "FAILURE"
        mock_async.return_value.result = ValueError("invalid input")
        self.scenario.set_status(ScenarioStatus.Status.RUNNING)
        task = RunningTask.objects.create(
            scenario=self.scenario, algorithm=self.algorithm, uuid=uuid4()
        )
        RunningTask.objects.create(scenario=self.scenario, uuid=uuid4())

        response = self.evaluation_status()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"running": True, "tasks": {str(task.uuid): "FAILURE"}}
        )
        self.assertIn("no-cache", response.headers["Cache-Control"])

    def test_evaluation_status_reports_when_the_scenario_has_stopped_running(self):
        self.scenario.set_status(ScenarioStatus.Status.FINISHED)

        response = self.evaluation_status()

        self.assertEqual(response.json(), {"running": False, "tasks": {}})

    def test_evaluation_status_of_private_scenario_is_hidden_from_others(self):
        private = Scenario.objects.create(name="Private run", owner=self.owner)

        response = self.evaluation_status(private)

        self.assertNotEqual(response.status_code, 200)

    def test_progress_page_polls_the_scenario_evaluation_status(self):
        self.scenario.set_status(ScenarioStatus.Status.RUNNING)

        response = self.result()

        self.assertContains(
            response,
            f'data-status-url="'
            f'{reverse("scenario-evaluation-run-status", args=[self.scenario.pk])}"',
        )

    def test_progress_url_opens_the_scenario_result_page(self):
        response = self.client.get(
            reverse("scenario-evaluation-progress", args=[self.scenario.pk])
        )

        self.assertRedirects(
            response,
            reverse("scenario-result", args=[self.scenario.pk]),
            fetch_redirect_response=False,
        )

    def result(self):
        return self.client.get(reverse("scenario-result", args=[self.scenario.pk]))

    def test_detail_renders_description_as_markdown(self):
        response = self.detail()

        self.assertContains(
            response, "Turns <strong>clover grass</strong> into protein."
        )

    def test_detail_lists_parameters_with_value_unit_and_source(self):
        response = self.detail()

        self.assertContains(
            response, '<th scope="row">Protein recovery</th>', html=True
        )
        self.assertContains(response, '<td class="sdv2-num">12</td>', html=True)
        self.assertContains(response, "<td>%</td>", html=True)
        self.assertContains(response, "<td>Thomas 2025</td>", html=True)

    def test_detail_offers_results_as_primary_action_once_evaluated(self):
        self.scenario.set_status(ScenarioStatus.Status.FINISHED)

        response = self.detail()

        self.assertContains(
            response,
            f'<a class="sdv2-btn sdv2-btn-primary" '
            f'href="{reverse("scenario-result", args=[self.scenario.pk])}">'
            '<i class="fas fa-chart-column" aria-hidden="true"></i> Show results</a>',
            html=True,
        )

    def test_result_page_shows_aggregated_values_as_tiles(self):
        Layer.objects.create_or_replace(
            name="Protein layer",
            scenario=self.scenario,
            feedstock=self.feedstock,
            algorithm=self.algorithm,
            results={
                "features": [
                    {
                        "geom": MultiPolygon(Polygon(((0, 0), (0, 1), (1, 1), (0, 0)))),
                        "yield": 9.0,
                    }
                ],
                "aggregated_values": [
                    {"name": "Total production", "value": 992.4, "unit": "Mg/a"},
                    {"name": "Recovered protein", "value": 23.8, "unit": "Mg/a"},
                ],
            },
        )
        self.scenario.set_status(ScenarioStatus.Status.FINISHED)

        response = self.result()

        self.assertContains(
            response,
            '<div class="sri-kpi"><dt>Recovered protein</dt><dd>'
            '<span class="sri-kpi-value">23.8</span>'
            '<span class="sri-kpi-unit">Mg/a</span></dd></div>',
            html=True,
        )
        self.assertContains(response, '<span class="sri-kpi-value">992.4</span>')

    def test_result_page_loads_chart_js_from_own_static_files(self):
        self.scenario.set_status(ScenarioStatus.Status.FINISHED)

        response = self.result()

        self.assertContains(response, "lib/chartjs/Chart.min.js")
        self.assertNotContains(response, "cdnjs.cloudflare.com/ajax/libs/Chart.js")

    def test_progress_page_shows_progress_bar_over_all_algorithm_tasks(self):
        self.scenario.set_status(ScenarioStatus.Status.RUNNING)
        RunningTask.objects.create(
            scenario=self.scenario, algorithm=self.algorithm, uuid=uuid4()
        )

        response = self.result()

        self.assertContains(response, 'role="progressbar"')
        self.assertContains(response, 'aria-valuemax="1"')
        self.assertContains(response, "js/evaluation_progress.min.js")
        self.assertContains(response, "Grassland protein")

    def test_failed_page_lets_editors_retry_and_explains_failure(self):
        private = Scenario.objects.create(
            name="Private run", owner=self.owner, region=self.scenario.region
        )
        private.set_status(ScenarioStatus.Status.FAILED)
        private.scenariostatus.failed_algorithm = self.algorithm
        private.scenariostatus.failure_message = "Division by zero"
        private.scenariostatus.save()
        self.client.force_login(self.owner)

        response = self.client.get(reverse("scenario-result", args=[private.pk]))

        self.assertContains(response, "The evaluation failed.")
        self.assertContains(response, "Grassland protein")
        self.assertContains(response, "Division by zero")
        self.assertContains(
            response,
            f'<form method="post" action="{reverse("scenario-detail", args=[private.pk])}">',
        )
        self.assertContains(response, "Retry evaluation")

    def test_failed_page_hides_retry_and_details_from_readers(self):
        self.scenario.set_status(ScenarioStatus.Status.FAILED)
        self.scenario.scenariostatus.failure_message = "Division by zero"
        self.scenario.scenariostatus.save()

        response = self.result()

        self.assertContains(response, "The evaluation failed.")
        self.assertNotContains(response, "Retry evaluation")
        self.assertNotContains(response, "Division by zero")


class ScenarioEnclosingRegionDatasetViewsTestCase(TestCase):
    """Datasets of a region enclosing the scenario region are offered by the
    geodataset dropdown and accepted by the generic add flow."""

    @classmethod
    def setUpTestData(cls):
        from maps.models import GeoPolygon

        def square(x0, y0, size):
            x1, y1 = x0 + size, y0 + size
            return MultiPolygon(
                Polygon(((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0))),
                srid=4326,
            )

        def region(name, geom):
            return Region.objects.create(
                name=name,
                borders=GeoPolygon.objects.create(geom=geom),
                publication_status="published",
            )

        cls.owner = User.objects.create_user(
            username="enc-owner",
        )
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        country = region("Enc Country", square(0, 0, 10))
        municipality = region("Enc Municipality", square(2, 2, 2))
        elsewhere = region("Enc Elsewhere", square(20, 20, 2))
        catchment = Catchment.objects.create(
            name="Enc Catchment",
            region=municipality,
            parent_region=municipality,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="Enc Scenario",
            owner=cls.owner,
            region=municipality,
            catchment=catchment,
        )
        cls.feedstock = Material.objects.create(
            name="Enc Material", publication_status="published"
        )
        cls.country_dataset = GeoDataset.objects.create(
            name="Enc Country Points",
            region=country,
            model_name="NantesGreenhouses",
            publication_status="published",
        )
        cls.elsewhere_dataset = GeoDataset.objects.create(
            name="Enc Elsewhere Points",
            region=elsewhere,
            model_name="NantesGreenhouses",
            publication_status="published",
        )

    def test_autocomplete_offers_dataset_of_enclosing_region(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("scenario-geodataset-autocomplete"),
            {"f": f"'scenario__scenario_id={self.scenario.id}'"},
        )
        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.country_dataset.id, ids)
        self.assertNotIn(self.elsewhere_dataset.id, ids)

    def _post_generic(self, geodataset):
        self.client.force_login(self.owner)
        return self.client.post(
            reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk}),
            {
                "feedstock": self.feedstock.pk,
                "geodataset": geodataset.pk,
                "generic_function": "count_based_production",
                "kwarg_name": ["unit_yield"],
                "kwarg_value": ["1"],
                "kwarg_unit": ["Mg / year"],
            },
        )

    def test_generic_add_accepts_dataset_of_enclosing_region(self):
        response = self._post_generic(self.country_dataset)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            InventoryStream.objects.filter(
                scenario=self.scenario, geodataset=self.country_dataset
            ).exists()
        )

    def test_generic_add_rejects_dataset_of_disjoint_region(self):
        response = self._post_generic(self.elsewhere_dataset)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(
            InventoryStream.objects.filter(scenario=self.scenario).exists()
        )


class ScenarioConfigurationPrivateFeedstockTests(TestCase):
    """Posted feedstock and sample series ids must be resolved through the
    requesting user's read visibility, so another user's private material
    yields 404 before any scenario or shared algorithm write."""

    @classmethod
    def setUpTestData(cls):
        cls.owner_a = User.objects.create_user(username="private-material-owner")
        cls.owner_b = User.objects.create_user(username="scenario-owner")
        cls.owner_b.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        region = Region.objects.create(name="PF Region", publication_status="published")
        catchment = Catchment.objects.create(
            name="PF Catchment",
            region=region,
            parent_region=region,
            publication_status="published",
        )
        cls.scenario = Scenario.objects.create(
            name="PF Scenario", owner=cls.owner_b, region=region, catchment=catchment
        )
        cls.private_material = Material.objects.create(
            name="Alice private draft", owner=cls.owner_a
        )
        cls.public_material = Material.objects.create(
            name="Published material",
            owner=cls.owner_a,
            publication_status="published",
        )
        cls.private_series = SampleSeries.objects.create(
            name="Alice private series",
            material=cls.public_material,
            owner=cls.owner_a,
        )
        cls.geodataset = GeoDataset.objects.create(
            name="PF Points",
            region=region,
            model_name="NantesGreenhouses",
            publication_status="published",
        )
        cls.algorithm = InventoryAlgorithm.objects.create(
            name="PF Algorithm", geodataset=cls.geodataset
        )
        # Even when the private material is already linked to the shared
        # algorithm, the scenario owner must not be able to reference it.
        cls.algorithm.feedstocks.add(cls.public_material, cls.private_material)
        cls.scenario.add_inventory_algorithm(cls.public_material, cls.algorithm)

    def add_url(self):
        return reverse("scenario-add-configuration", kwargs={"pk": self.scenario.pk})

    def update_url(self):
        return reverse(
            "scenario-update-config",
            kwargs={
                "scenario_pk": self.scenario.pk,
                "feedstock_pk": self.public_material.pk,
                "algorithm_pk": self.algorithm.pk,
            },
        )

    def generic_data(self, feedstock, **extra):
        return {
            "feedstock": feedstock.pk,
            "geodataset": self.geodataset.pk,
            "algorithm_choice": "generic:count_based_production",
            "kwarg_name": ["unit_yield"],
            "kwarg_value": ["1"],
            "kwarg_unit": ["Mg / year"],
            **extra,
        }

    def algorithm_data(self, feedstock, **extra):
        return {
            "feedstock": feedstock.pk,
            "algorithm_choice": f"algo:{self.algorithm.pk}",
            **extra,
        }

    def snapshot(self):
        return (
            set(
                ScenarioInventoryConfiguration.objects.filter(
                    scenario=self.scenario
                ).values_list("pk", "feedstock_id", "inventory_algorithm_id")
            ),
            set(InventoryStream.objects.filter(scenario=self.scenario)),
            set(self.algorithm.feedstocks.values_list("pk", flat=True)),
        )

    def assert_rejected(self, url, data, user=None):
        before = self.snapshot()
        if user is not None:
            self.client.force_login(user)
        response = self.client.post(url, data)
        self.assertEqual(self.snapshot(), before)
        return response

    def test_generic_add_with_foreign_private_material_returns_404(self):
        response = self.assert_rejected(
            self.add_url(), self.generic_data(self.private_material), self.owner_b
        )
        self.assertEqual(response.status_code, 404)

    def test_algorithm_add_with_foreign_private_material_returns_404(self):
        response = self.assert_rejected(
            self.add_url(), self.algorithm_data(self.private_material), self.owner_b
        )
        self.assertEqual(response.status_code, 404)

    def test_update_with_foreign_private_material_returns_404(self):
        response = self.assert_rejected(
            self.update_url(),
            {
                "feedstock": self.private_material.pk,
                "inventory_algorithm": self.algorithm.pk,
            },
            self.owner_b,
        )
        self.assertEqual(response.status_code, 404)

    def test_generic_add_with_foreign_private_sample_series_returns_404(self):
        response = self.assert_rejected(
            self.add_url(),
            self.generic_data(
                self.public_material, sample_series=self.private_series.pk
            ),
            self.owner_b,
        )
        self.assertEqual(response.status_code, 404)

    def test_algorithm_add_with_foreign_private_sample_series_returns_404(self):
        response = self.assert_rejected(
            self.add_url(),
            self.algorithm_data(
                self.public_material, sample_series=self.private_series.pk
            ),
            self.owner_b,
        )
        self.assertEqual(response.status_code, 404)

    def test_update_with_foreign_private_sample_series_returns_404(self):
        response = self.assert_rejected(
            self.update_url(),
            {
                "feedstock": self.public_material.pk,
                "inventory_algorithm": self.algorithm.pk,
                "sample_series": self.private_series.pk,
            },
            self.owner_b,
        )
        self.assertEqual(response.status_code, 404)

    def test_anonymous_posts_are_denied(self):
        cases = [
            (self.add_url(), self.generic_data(self.private_material)),
            (self.add_url(), self.algorithm_data(self.private_material)),
            (
                self.update_url(),
                {
                    "feedstock": self.private_material.pk,
                    "inventory_algorithm": self.algorithm.pk,
                },
            ),
        ]
        for url, data in cases:
            with self.subTest(url=url, choice=data.get("algorithm_choice")):
                response = self.assert_rejected(url, data)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/users/login/", response["Location"])

    def test_generic_add_with_published_material_succeeds(self):
        self.client.force_login(self.owner_b)
        response = self.client.post(
            self.add_url(), self.generic_data(self.public_material)
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            InventoryStream.objects.filter(
                scenario=self.scenario, material=self.public_material
            ).exists()
        )

    def test_update_with_published_material_succeeds(self):
        self.client.force_login(self.owner_b)
        response = self.client.post(
            self.update_url(),
            {
                "feedstock": self.public_material.pk,
                "inventory_algorithm": self.algorithm.pk,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=self.scenario,
                feedstock=self.public_material,
                inventory_algorithm=self.algorithm,
            ).exists()
        )

    def test_material_owner_can_use_own_private_material(self):
        own_scenario = Scenario.objects.create(
            name="Own Scenario",
            owner=self.owner_a,
            region=self.scenario.region,
            catchment=self.scenario.catchment,
        )
        self.owner_a.user_permissions.add(
            Permission.objects.get(codename="change_scenario")
        )
        self.client.force_login(self.owner_a)
        response = self.client.post(
            reverse("scenario-add-configuration", kwargs={"pk": own_scenario.pk}),
            self.algorithm_data(self.private_material),
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            ScenarioInventoryConfiguration.objects.filter(
                scenario=own_scenario, feedstock=self.private_material
            ).exists()
        )
