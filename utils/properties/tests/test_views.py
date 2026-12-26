from django.urls import reverse

from utils.tests.testcases import AbstractTestCases, ViewWithPermissionsTestCase

from ..models import Property, Unit

# ----------- Unit CRUD ------------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class UnitCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    model = Unit

    view_explorer_name = "properties-explorer"
    view_create_name = "unit-create"
    view_published_list_name = "unit-list"
    view_private_list_name = "unit-list-owned"
    view_detail_name = "unit-detail"
    view_update_name = "unit-update"
    view_delete_name = "unit-delete-modal"

    create_object_data = {"name": "Test Unit"}
    update_object_data = {"name": "Updated Test Unit"}

    @classmethod
    def create_published_object(cls):
        # Change the name of the published object to avoid unique constraint violation
        unit = super().create_published_object()
        unit.name = "Test Unit 2"
        unit.save()
        return unit


class UnitAutocompleteViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.matching_unit = Unit.objects.create(
            name="Kilogram",
            publication_status="published",
        )
        Unit.objects.create(
            name="Litre",
            publication_status="published",
        )

    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(reverse("unit-autocomplete"))
        self.assertEqual(response.status_code, 200)

    def test_get_returns_results_including_created_unit(self):
        response = self.client.get(reverse("unit-autocomplete"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.json())
        result_ids = {item["id"] for item in response.json()["results"]}
        self.assertIn(self.matching_unit.pk, result_ids)

    def test_search_by_name_returns_matching_unit(self):
        """A `q` query should filter results by unit name and exclude non-matches."""
        response = self.client.get(reverse("unit-autocomplete"), {"q": "Kilogram"})
        self.assertEqual(response.status_code, 200)
        result_ids = {item["id"] for item in response.json()["results"]}
        self.assertIn(self.matching_unit.pk, result_ids)
        # Non-matching units must be filtered out by the search query.
        litre = Unit.objects.get(name="Litre")
        self.assertNotIn(litre.pk, result_ids)

    def test_search_by_symbol_returns_matching_unit(self):
        """A `q` query should filter results by unit symbol."""
        unit_with_symbol = Unit.objects.create(
            name="Test Symbol Unit",
            symbol="tsu_sym",
            publication_status="published",
        )
        try:
            response = self.client.get(reverse("unit-autocomplete"), {"q": "tsu_sym"})
            self.assertEqual(response.status_code, 200)
            results = {item["id"]: item for item in response.json()["results"]}
            self.assertIn(unit_with_symbol.pk, results)
            self.assertEqual(results[unit_with_symbol.pk]["symbol"], "tsu_sym")
            # Non-matching units must be filtered out by the search query.
            self.assertNotIn(self.matching_unit.pk, results)
        finally:
            unit_with_symbol.delete()

    def test_search_returns_private_unit_for_owner(self):
        """An owner should find their private unit via autocomplete search."""
        private_unit = Unit.objects.create(
            name="Owner Private Unit",
            owner=self.owner,
            publication_status="private",
        )
        try:
            self.client.force_login(self.owner)
            response = self.client.get(
                reverse("unit-autocomplete"), {"q": "Owner Private"}
            )
            self.assertEqual(response.status_code, 200)
            result_ids = {item["id"] for item in response.json()["results"]}
            self.assertIn(private_unit.pk, result_ids)
            # Non-matching units must be filtered out by the search query.
            self.assertNotIn(self.matching_unit.pk, result_ids)
        finally:
            private_unit.delete()


# ----------- Property CRUD --------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class UnitAutocompleteParameterTestCase(ViewWithPermissionsTestCase):
    def get_units(self, parameter=None, **params):
        if parameter is not None:
            params["f"] = f"'parameter__operating_parameter={parameter}'"
        response = self.client.get(reverse("unit-autocomplete"), params)
        self.assertEqual(response.status_code, 200)
        return [result["id"] for result in response.json()["results"]]

    def test_known_parameters_prioritize_relevant_units_without_filtering(self):
        param_units = (
            ("temperature", {"name": "Celsius", "symbol": "degC"}),
            ("pressure", {"name": "Pressure unit", "symbol": "kPa"}),
            ("residence_time", {"name": "Hour", "symbol": "h"}),
            ("throughput", {"name": "Throughput unit", "symbol": "m³/h"}),
            ("energy_demand", {"name": "Energy unit", "symbol": "kWh/kg"}),
            ("yield", {"name": "Percent", "symbol": "%"}),
            ("ph", {"name": "Unitless", "dimensionless": True}),
        )
        units = [
            (
                parameter,
                Unit.objects.create(publication_status="published", **fields).pk,
            )
            for parameter, fields in param_units
        ]
        default_order = self.get_units()
        for parameter, unit_id in units:
            with self.subTest(parameter=parameter):
                self.assertIn(unit_id, default_order)
                self.assertEqual(
                    self.get_units(parameter),
                    [unit_id, *(pk for pk in default_order if pk != unit_id)],
                )

    def test_no_parameter_custom_and_unknown_keep_default_order(self):
        Unit.objects.create(name="Celsius", symbol="°C", publication_status="published")
        Unit.objects.create(name="Ampere", symbol="A", publication_status="published")
        default_order = self.get_units()
        for parameter in ("", "custom", "unknown", "en"):
            with self.subTest(parameter=parameter):
                self.assertEqual(self.get_units(parameter), default_order)

    def test_residence_time_does_not_promote_ampere(self):
        ampere = Unit.objects.create(
            name="Ampere", symbol="A", publication_status="published"
        )
        hour = Unit.objects.create(
            name="Hour", symbol="h", publication_status="published"
        )
        self.assertEqual(self.get_units("residence_time")[:2], [hour.pk, ampere.pk])

    def test_specific_energy_ranks_before_absolute_energy_and_other_units(self):
        ampere = Unit.objects.create(
            name="Ampere", symbol="A", publication_status="published"
        )
        absolute = Unit.objects.create(
            name="Gigajoule", symbol="GJ", publication_status="published"
        )
        specific = Unit.objects.create(
            name="Kilowatt-hour per kilogram",
            symbol="kWh/kg",
            publication_status="published",
        )
        self.assertEqual(
            self.get_units("energy_demand")[:3], [specific.pk, absolute.pk, ampere.pk]
        )

    def test_yield_promotes_weight_percent_by_symbol(self):
        ampere = Unit.objects.create(
            name="Ampere", symbol="A", publication_status="published"
        )
        weight_percent = Unit.objects.create(
            name="wt%", symbol="percent", publication_status="published"
        )
        self.assertEqual(self.get_units("yield")[:2], [weight_percent.pk, ampere.pk])

    def test_search_narrows_results_and_keeps_parameter_priority(self):
        other = Unit.objects.create(
            name="A test unit", symbol="kg", publication_status="published"
        )
        preferred = Unit.objects.create(
            name="B test unit", symbol="degC", publication_status="published"
        )
        preferred_by_name = Unit.objects.create(
            name="°C", symbol="test unit", publication_status="published"
        )
        private = Unit.objects.create(
            name="Private test unit", symbol="K", publication_status="private"
        )
        Unit.objects.create(name="Kelvin", symbol="K", publication_status="published")
        results = self.get_units("temperature", q="test unit")
        self.assertEqual(results, [preferred.pk, preferred_by_name.pk, other.pk])
        self.assertNotIn(private.pk, results)


class UnitAutocompletePropertyFilterTestCase(ViewWithPermissionsTestCase):
    def test_filter_by_property_returns_only_allowed_units(self):
        allowed = Unit.objects.create(
            name="Allowed unit", publication_status="published"
        )
        other = Unit.objects.create(name="Other unit", publication_status="published")
        prop = Property.objects.create(
            name="Filtered property", publication_status="published"
        )
        prop.allowed_units.add(allowed)

        response = self.client.get(
            reverse("unit-autocomplete"), {"f": f"'property__id={prop.pk}'"}
        )

        self.assertEqual(response.status_code, 200)
        result_ids = {item["id"] for item in response.json()["results"]}
        self.assertIn(allowed.pk, result_ids)
        self.assertNotIn(other.pk, result_ids)


class PropertyAutocompleteViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.matching_property = Property.objects.create(
            name="Calorific value",
            publication_status="published",
        )
        Property.objects.create(
            name="Ash content",
            publication_status="published",
        )

    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(reverse("property-autocomplete"))
        self.assertEqual(response.status_code, 200)

    def test_search_by_name_returns_matching_property(self):
        response = self.client.get(reverse("property-autocomplete"), {"q": "Calorific"})
        self.assertEqual(response.status_code, 200)
        result_ids = {item["id"] for item in response.json()["results"]}
        self.assertIn(self.matching_property.pk, result_ids)
        ash = Property.objects.get(name="Ash content")
        self.assertNotIn(ash.pk, result_ids)

    def test_search_returns_private_property_for_owner(self):
        """An owner should find their private property via autocomplete search."""
        private_property = Property.objects.create(
            name="Owner Private Property",
            owner=self.owner,
            publication_status="private",
        )
        try:
            self.client.force_login(self.owner)
            response = self.client.get(
                reverse("property-autocomplete"), {"q": "Owner Private"}
            )
            self.assertEqual(response.status_code, 200)
            result_ids = {item["id"] for item in response.json()["results"]}
            self.assertIn(private_property.pk, result_ids)
        finally:
            private_property.delete()

    def test_search_excludes_private_property_for_outsider(self):
        """An unrelated user's private property must not leak via autocomplete."""
        private_property = Property.objects.create(
            name="Outsider Private Property",
            owner=self.owner,
            publication_status="private",
        )
        try:
            self.client.force_login(self.outsider)
            response = self.client.get(
                reverse("property-autocomplete"), {"q": "Outsider Private"}
            )
            self.assertEqual(response.status_code, 200)
            result_ids = {item["id"] for item in response.json()["results"]}
            self.assertNotIn(private_property.pk, result_ids)
        finally:
            private_property.delete()


class PropertyCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    model = Property

    view_explorer_name = "properties-explorer"
    view_create_name = "property-create"
    view_published_list_name = "property-list"
    view_private_list_name = "property-list-owned"
    view_detail_name = "property-detail"
    view_update_name = "property-update"
    view_delete_name = "property-delete-modal"

    create_object_data = {"name": "Test Property"}
    update_object_data = {"name": "Updated Test Property"}

    @classmethod
    def create_util_objects(cls):
        return {
            "allowed_unit": Unit.objects.create(
                name="Test Unit", publication_status="published"
            )
        }

    def related_objects_post_data(self):
        data = super().related_objects_post_data()
        data["allowed_units"] = [self.util_objects["allowed_unit"].pk]
        return data


# ----------- Property Utils -------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class PropertyUnitOptionsViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        allowed_unit_1 = Unit.objects.create(name="Allowed Unit 1")
        allowed_unit_2 = Unit.objects.create(name="Allowed Unit 2")
        Unit.objects.create(name="Not Allowed Unit")
        cls.prop = Property.objects.create(name="Test Property")
        cls.prop.allowed_units.set([allowed_unit_1, allowed_unit_2])

    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(
            reverse("property-unit-options", kwargs={"pk": self.prop.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_get_http_200_ok_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("property-unit-options", kwargs={"pk": self.prop.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_get_http_404_for_nonexistent_property(self):
        response = self.client.get(
            reverse("property-unit-options", kwargs={"pk": 999999})
        )
        self.assertEqual(response.status_code, 404)

    def test_response_options_contains_only_allowed_options(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("property-unit-options", kwargs={"pk": self.prop.pk})
        )
        self.assertEqual(response.status_code, 200)
        options = response.json()["options"]
        for unit in Unit.objects.all():
            option = f'<option value="{unit.id}"'
            if unit in self.prop.allowed_units.all():
                self.assertIn(option, options)
            else:
                self.assertNotIn(option, options)
