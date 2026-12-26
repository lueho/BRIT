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
        cls.published_unit = Unit.objects.create(
            owner=cls.owner, name="Published Unit", publication_status="published"
        )
        cls.private_unit = Unit.objects.create(
            owner=cls.owner, name="Private Unit", publication_status="private"
        )
        cls.not_allowed_unit = Unit.objects.create(
            owner=cls.owner, name="Not Allowed Unit", publication_status="published"
        )
        cls.prop = Property.objects.create(
            owner=cls.owner, name="Published Property", publication_status="published"
        )
        cls.prop.allowed_units.set([cls.published_unit, cls.private_unit])
        cls.private_prop = Property.objects.create(
            owner=cls.owner, name="Private Property", publication_status="private"
        )
        cls.private_prop.allowed_units.set([cls.published_unit, cls.private_unit])

    def get_options(self, prop):
        return self.client.get(reverse("property-unit-options", kwargs={"pk": prop.pk}))

    def test_get_http_200_ok_for_anonymous_on_published_property(self):
        self.assertEqual(self.get_options(self.prop).status_code, 200)

    def test_get_http_200_ok_for_outsiders_on_published_property(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.get_options(self.prop).status_code, 200)

    def test_get_http_404_for_anonymous_on_private_property(self):
        self.assertEqual(self.get_options(self.private_prop).status_code, 404)

    def test_get_http_404_for_outsiders_on_private_property(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.get_options(self.private_prop).status_code, 404)

    def test_get_http_200_ok_for_owner_on_private_property(self):
        self.client.force_login(self.owner)
        response = self.get_options(self.private_prop)
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f'<option value="{self.private_unit.id}"', response.json()["options"]
        )

    def test_get_http_404_for_nonexistent_property(self):
        response = self.client.get(
            reverse("property-unit-options", kwargs={"pk": 999999})
        )
        self.assertEqual(response.status_code, 404)

    def test_private_unit_omitted_for_anonymous(self):
        options = self.get_options(self.prop).json()["options"]
        self.assertIn(f'<option value="{self.published_unit.id}"', options)
        self.assertNotIn(f'<option value="{self.private_unit.id}"', options)

    def test_private_unit_omitted_for_outsiders(self):
        self.client.force_login(self.outsider)
        options = self.get_options(self.prop).json()["options"]
        self.assertIn(f'<option value="{self.published_unit.id}"', options)
        self.assertNotIn(f'<option value="{self.private_unit.id}"', options)

    def test_owner_sees_own_private_unit(self):
        self.client.force_login(self.owner)
        options = self.get_options(self.prop).json()["options"]
        self.assertIn(f'<option value="{self.published_unit.id}"', options)
        self.assertIn(f'<option value="{self.private_unit.id}"', options)

    def test_response_options_contains_only_allowed_options(self):
        self.client.force_login(self.owner)
        options = self.get_options(self.prop).json()["options"]
        self.assertNotIn(f'<option value="{self.not_allowed_unit.id}"', options)
