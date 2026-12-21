import json
from datetime import datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection
from django.db.models.signals import post_save, pre_save
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from factory.django import mute_signals

from bibliography.models import Author, Source
from distributions.models import TemporalDistribution, Timestep
from maps.models import Location, Region
from utils.object_management.models import (
    ObjectEditorGrant,
    ReviewAction,
    UserCreatedObject,
)
from utils.object_management.services import run_review_cascade
from utils.object_management.views import SubmitForReviewView
from utils.properties.models import Unit
from utils.tests.testcases import AbstractTestCases, ViewWithPermissionsTestCase

from ..composition_normalization import get_sample_normalized_compositions
from ..forms import AddCompositionModalForm
from ..models import (
    AnalyticalMethod,
    ComponentMeasurement,
    Composition,
    Material,
    MaterialCategory,
    MaterialComponent,
    MaterialComponentGroup,
    MaterialProperty,
    MaterialPropertyGroup,
    MaterialPropertyValue,
    MeasurementLimitType,
    MeasurementValueQualifier,
    Sample,
    SampleAuthor,
    SampleExternalRecord,
    SampleGroup,
    SampleSeries,
    get_sample_substrate_category_name,
)
from ..serializers import SampleAPISerializer, SampleModelSerializer
from ..views import (
    DETAIL_RELATED_LIMIT,
    AddCompositionView,
    SampleDetailView,
    SampleSubstrateMaterialQuickCreateView,
)

User = get_user_model()


class MaterialExplorerViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = "change_material"

    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(reverse("materials-explorer"))
        self.assertEqual(200, response.status_code)

    def test_get_http_200_ok_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(reverse("materials-explorer"))
        self.assertEqual(200, response.status_code)

    def test_get_http_200_ok_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(reverse("materials-explorer"))
        self.assertEqual(200, response.status_code)


class BaseMaterialProxyAutocompleteViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.material = Material.objects.create(
            name="Shared search material",
            publication_status="published",
        )
        cls.component = MaterialComponent.objects.create(
            name="Shared search component",
            publication_status="published",
        )

    def test_material_autocomplete_excludes_components(self):
        response = self.client.get(reverse("material-autocomplete"), {"q": "Shared"})

        self.assertEqual(response.status_code, 200)
        names = [item["name"] for item in response.json()["results"]]
        self.assertIn(self.material.name, names)
        self.assertNotIn(self.component.name, names)

    def test_component_autocomplete_excludes_materials(self):
        response = self.client.get(
            reverse("materialcomponent-autocomplete"),
            {"q": "Shared"},
        )

        self.assertEqual(response.status_code, 200)
        names = [item["name"] for item in response.json()["results"]]
        self.assertIn(self.component.name, names)
        self.assertNotIn(self.material.name, names)


class MaterialListNameWidgetSelectionTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.material = Material.objects.create(
            name="Grass from nature reserve",
            publication_status="published",
        )

    def test_selected_material_renders_when_list_search_does_not_match_it(self):
        response = self.client.get(
            reverse("material-list"),
            {"q": "grass clippings", "scope": "published", "name": self.material.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"allOptions['{self.material.pk}']")


class SampleSubstrateMaterialAutocompleteViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        substrate_category_name = get_sample_substrate_category_name()
        category, _ = MaterialCategory.objects.get_or_create(
            name=substrate_category_name
        )

        substrate = Material.objects.create(
            name="Food waste mix",
            publication_status="published",
        )
        substrate.categories.add(category)

        non_substrate = Material.objects.create(
            name="Amino Acids",
            publication_status="published",
        )
        Sample.objects.create(
            name="Amino Acids sample",
            material=non_substrate,
            publication_status="published",
        )

        component = MaterialComponent.objects.create(
            name="Carbon",
            publication_status="published",
        )
        component.categories.add(category)

        cls.substrate_name = substrate.name
        cls.non_substrate_name = non_substrate.name
        cls.component_name = component.name

    def test_autocomplete_returns_only_complex_substrate_materials(self):
        response = self.client.get(
            reverse("sample-substrate-material-autocomplete"),
            {"q": "a"},
        )

        self.assertEqual(response.status_code, 200)
        names = [item["name"] for item in response.json()["results"]]

        self.assertIn(self.substrate_name, names)
        self.assertNotIn(self.non_substrate_name, names)
        self.assertNotIn(self.component_name, names)

    def test_filter_autocomplete_returns_published_sampled_materials(self):
        response = self.client.get(
            reverse("sample-filter-substrate-material-autocomplete"),
            {"q": "a"},
        )

        self.assertEqual(response.status_code, 200)
        names = [item["name"] for item in response.json()["results"]]

        self.assertIn(self.substrate_name, names)
        self.assertIn(self.non_substrate_name, names)
        self.assertNotIn(self.component_name, names)


class SampleSubstrateMaterialQuickCreateViewTestCase(ViewWithPermissionsTestCase):
    # Reusing an existing material attaches the substrate category through
    # the governed edit boundary, so members hold the change capability too.
    member_permissions = ["add_material", "change_material"]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name(),
            defaults={"publication_status": "published"},
        )

    def test_post_redirects_anonymous_user_to_login(self):
        response = self.client.post(
            reverse("sample-substrate-material-quick-create"),
            data=json.dumps({"name": "Wood"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 302)

    def test_post_returns_403_without_add_material_permission(self):
        self.client.force_login(self.outsider)

        response = self.client.post(
            reverse("sample-substrate-material-quick-create"),
            data=json.dumps({"name": "Wood"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 403)

    def test_post_returns_400_when_name_is_blank(self):
        self.client.force_login(self.member)

        response = self.client.post(
            reverse("sample-substrate-material-quick-create"),
            data=json.dumps({"name": "   "}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)

    def test_post_creates_material_and_attaches_substrate_category(self):
        self.client.force_login(self.member)

        response = self.client.post(
            reverse("sample-substrate-material-quick-create"),
            data=json.dumps({"name": "Wood"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        material = Material.objects.get(pk=payload["id"])

        self.assertEqual(material.owner, self.member)
        self.assertEqual(material.name, "Wood")
        self.assertEqual(material.type, "material")
        self.assertIn(self.substrate_category, material.categories.all())

    def test_post_reuses_existing_owner_material_and_attaches_substrate_category(self):
        existing = Material.objects.create(owner=self.member, name="Wood")
        self.client.force_login(self.member)

        response = self.client.post(
            reverse("sample-substrate-material-quick-create"),
            data=json.dumps({"name": " wood  "}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        existing.refresh_from_db()
        self.assertIn(self.substrate_category, existing.categories.all())

    def test_post_reuses_material_created_by_concurrent_request(self):
        existing = Material.objects.create(owner=self.member, name="Wood")
        original_lookup = SampleSubstrateMaterialQuickCreateView.get_owner_material
        lookups = []

        def lookup_missing_concurrent_insert(view, name):
            lookups.append(name)
            if len(lookups) == 1:
                return None
            return original_lookup(view, name)

        self.client.force_login(self.member)

        with patch.object(
            SampleSubstrateMaterialQuickCreateView,
            "get_owner_material",
            lookup_missing_concurrent_insert,
        ):
            response = self.client.post(
                reverse("sample-substrate-material-quick-create"),
                data=json.dumps({"name": "Wood"}),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], existing.pk)
        self.assertEqual(
            Material.objects.filter(owner=self.member, name="Wood").count(), 1
        )
        existing.refresh_from_db()
        self.assertIn(self.substrate_category, existing.categories.all())

    def test_post_blocks_name_matching_published_material(self):
        Material.objects.create(name="Wood", publication_status="published")
        self.client.force_login(self.member)

        response = self.client.post(
            reverse("sample-substrate-material-quick-create"),
            data=json.dumps({"name": "wood"}),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("published material", response.json()["error"])


class AnalyticalMethodReviewCascadeTest(TestCase):
    """Ensure analytical method review actions cascade to linked sources."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="method_owner")
        cls.other_owner = User.objects.create_user(username="source_owner")
        cls.factory = RequestFactory()

        cls.analytical_method = AnalyticalMethod.objects.create(
            owner=cls.owner,
            name="Method A",
            publication_status="private",
        )
        cls.owner_source = Source.objects.create(
            owner=cls.owner,
            abbreviation="S-OWN",
            title="Owner Source",
            publication_status="private",
        )
        cls.owner_declined_source = Source.objects.create(
            owner=cls.owner,
            abbreviation="S-DECL",
            title="Declined Source",
            publication_status="declined",
        )
        cls.other_source = Source.objects.create(
            owner=cls.other_owner,
            abbreviation="S-OTHER",
            title="Other Source",
            publication_status="private",
        )
        cls.published_source = Source.objects.create(
            owner=cls.owner,
            abbreviation="S-PUB",
            title="Published Source",
            publication_status="published",
        )

        cls.analytical_method.sources.add(
            cls.owner_source,
            cls.owner_declined_source,
            cls.other_source,
            cls.published_source,
        )

    def _make_method(self, name, status="private"):
        return AnalyticalMethod.objects.create(
            owner=self.owner, name=name, publication_status=status
        )

    def _make_source(
        self, owner=None, status="private", abbreviation="S-X", title="Source"
    ):
        return Source.objects.create(
            owner=owner or self.owner,
            abbreviation=abbreviation,
            title=title,
            publication_status=status,
        )

    def _set_statuses(self, sources, status):
        Source.objects.filter(pk__in=[source.pk for source in sources]).update(
            publication_status=status
        )

    def _run_action(self, obj, action_attr_name, hook_status):
        """Run the model cascade the way the shared transition service does."""
        request = self.factory.post("/")
        request.user = self.owner
        view = SubmitForReviewView()
        view.request = request
        view.object = obj
        view.action_attr_name = action_attr_name
        run_review_cascade(
            view.object, view.action_attr_name, request.user, hook_status
        )

    def _assert_statuses(self, expected):
        """Refresh each source and assert its publication status."""
        for source, status in expected.items():
            source.refresh_from_db()
            self.assertEqual(
                source.publication_status,
                status,
                f"{source.abbreviation}: expected status '{status}'",
            )

    def test_submit_cascades_to_all_sources(self):
        """Submit for review cascades to all linked private/declined sources."""
        self._run_action(self.analytical_method, "submit_for_review", "private")

        self._assert_statuses(
            {
                self.owner_source: "review",
                self.owner_declined_source: "review",
                self.other_source: "review",
                self.published_source: "published",
            }
        )

    def test_withdraw_cascades_to_sources_in_review(self):
        """Withdraw cascades to all linked sources in review."""
        self._set_statuses(
            [self.owner_source, self.owner_declined_source, self.other_source],
            "review",
        )

        self._run_action(self.analytical_method, "withdraw_from_review", "review")

        self._assert_statuses(
            {
                self.owner_source: "private",
                self.owner_declined_source: "private",
                self.other_source: "private",
                self.published_source: "published",
            }
        )

    def test_approve_cascades_to_sources_in_review(self):
        """Approve cascades to all linked sources in review."""
        self._set_statuses(
            [self.owner_source, self.owner_declined_source, self.other_source],
            "review",
        )

        self._run_action(self.analytical_method, "approve", "review")

        self._assert_statuses(
            {
                self.owner_source: "published",
                self.owner_declined_source: "published",
                self.other_source: "published",
                self.published_source: "published",
            }
        )
        for source in (
            self.owner_source,
            self.owner_declined_source,
            self.other_source,
        ):
            self.assertEqual(source.approved_by, self.owner)

    def test_reject_cascades_to_sources_in_review(self):
        """Reject cascades to all linked sources in review."""
        self._set_statuses(
            [self.owner_source, self.owner_declined_source, self.other_source],
            "review",
        )

        self._run_action(self.analytical_method, "reject", "review")

        self._assert_statuses(
            {
                self.owner_source: "declined",
                self.owner_declined_source: "declined",
                self.other_source: "declined",
                self.published_source: "published",
            }
        )

    def test_submit_with_no_sources(self):
        """Submit cascade is a no-op when no sources are linked."""
        method = self._make_method("Method Empty")

        self._run_action(method, "submit_for_review", "private")

        self.assertEqual(method.sources.count(), 0)

    def test_submit_ignores_review_archived_and_unlinked_sources(self):
        """Submit cascade only affects linked private/declined sources."""
        method = self._make_method("Method Extra")
        linked = {
            "private": self._make_source(abbreviation="S-PRIV", title="Private Source"),
            "declined": self._make_source(
                status="declined", abbreviation="S-DEC2", title="Declined Source"
            ),
            "review": self._make_source(
                status="review", abbreviation="S-REV2", title="Review Source"
            ),
            "archived": self._make_source(
                status="archived", abbreviation="S-ARCH", title="Archived Source"
            ),
        }
        unlinked = self._make_source(abbreviation="S-UNLINK", title="Unlinked Source")
        method.sources.add(*linked.values())

        self._run_action(method, "submit_for_review", "private")

        self._assert_statuses(
            {
                linked["private"]: "review",
                linked["declined"]: "review",
                linked["review"]: "review",
                linked["archived"]: "archived",
                unlinked: "private",
            }
        )

    def _method_with_mixed_sources(self, name):
        """A method in review linked to sources in every publication status."""
        method = self._make_method(name, status="review")
        sources = {
            "review": self._make_source(
                status="review", abbreviation="S-REV", title="Review Source"
            ),
            "collaborator_review": self._make_source(
                owner=self.other_owner,
                status="review",
                abbreviation="S-REV-C",
                title="Collaborator Review",
            ),
            "private": self._make_source(
                abbreviation="S-PRIV2", title="Private Source"
            ),
            "declined": self._make_source(
                status="declined", abbreviation="S-DEC3", title="Declined Source"
            ),
            "published": self._make_source(
                status="published", abbreviation="S-PUB2", title="Published Source"
            ),
            "archived": self._make_source(
                status="archived", abbreviation="S-ARCH2", title="Archived Source"
            ),
        }
        method.sources.add(*sources.values())
        return method, sources

    def _assert_non_review_sources_unchanged(self, action, expected_review_status):
        """Run ``action`` and assert only sources in review change status."""
        method, sources = self._method_with_mixed_sources(f"Method {action}")

        self._run_action(method, action, "review")

        self._assert_statuses(
            {
                sources["review"]: expected_review_status,
                sources["collaborator_review"]: expected_review_status,
                sources["private"]: "private",
                sources["declined"]: "declined",
                sources["published"]: "published",
                sources["archived"]: "archived",
            }
        )
        return sources

    def test_withdraw_leaves_non_review_sources_unchanged(self):
        """Withdraw cascade only affects linked sources in review."""
        self._assert_non_review_sources_unchanged("withdraw_from_review", "private")

    def test_approve_leaves_non_review_sources_unchanged(self):
        """Approve cascade only affects linked sources in review."""
        sources = self._assert_non_review_sources_unchanged("approve", "published")
        self.assertEqual(sources["review"].approved_by, self.owner)
        self.assertEqual(sources["collaborator_review"].approved_by, self.owner)

    def test_reject_leaves_non_review_sources_unchanged(self):
        """Reject cascade only affects linked sources in review."""
        self._assert_non_review_sources_unchanged("reject", "declined")


# ----------- Material Category CRUD -----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialCategoryCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    modal_update_view = True
    modal_create_view = True
    add_scope_query_param_to_list_urls = True

    model = MaterialCategory

    view_explorer_name = "materials-explorer"
    view_create_name = "materialcategory-create"
    view_modal_create_name = "materialcategory-create-modal"
    view_published_list_name = "materialcategory-list"
    view_private_list_name = "materialcategory-list-owned"
    view_detail_name = "materialcategory-detail"
    view_modal_detail_name = "materialcategory-detail-modal"
    view_update_name = "materialcategory-update"
    view_modal_update_name = "materialcategory-update-modal"
    view_delete_name = "materialcategory-delete-modal"

    create_object_data = {"name": "Test Category"}
    update_object_data = {"name": "Updated Test Category"}


# ----------- Material CRUD --------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    modal_detail_view = True
    modal_update_view = True
    modal_create_view = True
    add_scope_query_param_to_list_urls = True

    model = Material

    view_explorer_name = "materials-explorer"
    view_create_name = "material-create"
    view_modal_create_name = "material-create-modal"
    view_published_list_name = "material-list"
    view_private_list_name = "material-list-owned"
    view_detail_name = "material-detail"
    view_modal_detail_name = "material-detail-modal"
    view_update_name = "material-update"
    view_modal_update_name = "material-update-modal"
    view_delete_name = "material-delete-modal"

    create_object_data = {"name": "Test Material"}
    update_object_data = {"name": "Updated Test Material"}

    @classmethod
    def create_published_object(cls):
        published_material = super().create_published_object()
        # Change the name in order to prevent unique key constraint violation
        published_material.name = "Published Test Material"
        published_material.save()
        return published_material


# ----------- Material Component CRUD ----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialComponentCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    modal_update_view = True
    modal_create_view = True
    add_scope_query_param_to_list_urls = True

    model = MaterialComponent

    view_explorer_name = "materials-explorer"
    view_create_name = "materialcomponent-create"
    view_modal_create_name = "materialcomponent-create-modal"
    view_published_list_name = "materialcomponent-list"
    view_private_list_name = "materialcomponent-list-owned"
    view_detail_name = "materialcomponent-detail"
    view_modal_detail_name = "materialcomponent-detail-modal"
    view_update_name = "materialcomponent-update"
    view_modal_update_name = "materialcomponent-update-modal"
    view_delete_name = "materialcomponent-delete-modal"

    create_object_data = {"name": "Test Component"}
    update_object_data = {"name": "Updated Test Component"}

    @classmethod
    def create_published_object(cls):
        published_component = super().create_published_object()
        # Change the name in order to prevent unique key constraint violation
        published_component.name = "Published Test Component"
        published_component.save()
        return published_component


# ----------- Material Component Group CRUD ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialComponentGroupCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    modal_update_view = True
    modal_create_view = True
    add_scope_query_param_to_list_urls = True

    model = MaterialComponentGroup

    view_explorer_name = "materials-explorer"
    view_create_name = "materialcomponentgroup-create"
    view_modal_create_name = "materialcomponentgroup-create-modal"
    view_published_list_name = "materialcomponentgroup-list"
    view_private_list_name = "materialcomponentgroup-list-owned"
    view_detail_name = "materialcomponentgroup-detail"
    view_modal_detail_name = "materialcomponentgroup-detail-modal"
    view_update_name = "materialcomponentgroup-update"
    view_modal_update_name = "materialcomponentgroup-update-modal"
    view_delete_name = "materialcomponentgroup-delete-modal"

    create_object_data = {"name": "Test Group"}
    update_object_data = {"name": "Updated Test Group"}

    @classmethod
    def create_published_object(cls):
        published_group = super().create_published_object()
        # Change the name in order to prevent unique key constraint violation
        published_group.name = "Published Test Group"
        published_group.save()
        return published_group


# ----------- Material Property CRUD ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialPropertyCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    modal_update_view = True
    modal_create_view = True
    add_scope_query_param_to_list_urls = True

    model = MaterialProperty

    view_explorer_name = "materials-explorer"
    view_create_name = "materialproperty-create"
    view_modal_create_name = "materialproperty-create-modal"
    view_published_list_name = "materialproperty-list"
    view_private_list_name = "materialproperty-list-owned"
    view_detail_name = "materialproperty-detail"
    view_modal_detail_name = "materialproperty-detail-modal"
    view_update_name = "materialproperty-update"
    view_modal_update_name = "materialproperty-update-modal"
    view_delete_name = "materialproperty-delete-modal"

    create_object_data = {"name": "Test Property"}
    update_object_data = {"name": "Updated Test Property"}


# ----------- Material Property Value CRUD -----------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialPropertyValueModalDeleteViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = "delete_materialpropertyvalue"
    url_name = "materialpropertyvalue-delete-modal"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        prop = MaterialProperty.objects.create(owner=cls.member, name="Test Property")
        material = Material.objects.create(
            name="Test Material",
        )
        sample = Sample.objects.create(
            owner=cls.member,
            name="Test Sample",
            material=material,
        )
        cls.value = MaterialPropertyValue.objects.create(
            owner=cls.member,
            sample=sample,
            property=prop,
            average=123.312,
            standard_deviation=0.1337,
        )
        # A clean, owner-owned parent for the add-property denial regression
        # below: the route needs parent edit (change_sample), which this
        # owner intentionally lacks.
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Owner Sample",
            material=material,
        )
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="add_materialpropertyvalue")
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse(self.url_name, kwargs={"pk": self.value.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_owner_without_change_sample_gets_403(self):
        """Ownership plus the child-add capability is not enough: the owner
        must retain change_sample for the add-property routes."""
        change_sample = Permission.objects.get(
            codename="change_sample",
            content_type__app_label="materials",
        )
        self.owner.groups.clear()
        owner = get_user_model().objects.get(pk=self.owner.pk)
        owner.user_permissions.remove(change_sample)
        owner = get_user_model().objects.get(pk=self.owner.pk)
        self.assertFalse(owner.has_perm("materials.change_sample"))
        self.assertTrue(owner.has_perm("materials.add_materialpropertyvalue"))
        url = reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        revision_before = self.sample.content_revision
        self.client.force_login(owner)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)
        response = self.client.post(url, data={})
        self.assertEqual(response.status_code, 403)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.content_revision, revision_before)
        self.assertFalse(
            MaterialPropertyValue.objects.filter(sample=self.sample).exists()
        )
        self.assertFalse(ReviewAction.objects.exists())

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(reverse(self.url_name, kwargs={"pk": self.value.pk}))
        self.assertEqual(response.status_code, 403)

    def test_get_http_200_ok_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(reverse(self.url_name, kwargs={"pk": self.value.pk}))
        self.assertEqual(response.status_code, 200)

    def test_form_contains_exactly_one_submit_button(self):
        self.client.force_login(self.member)
        response = self.client.get(reverse(self.url_name, kwargs={"pk": self.value.pk}))
        self.assertContains(response, 'type="submit"', count=1, status_code=200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse(self.url_name, kwargs={"pk": self.value.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            reverse(self.url_name, kwargs={"pk": self.value.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_post_success_and_http_302_redirect_for_members(self):
        self.client.force_login(self.member)
        sample = self.value.sample
        sample = Sample.objects.get(name="Test Sample")
        response = self.client.post(
            reverse(self.url_name, kwargs={"pk": self.value.pk})
        )
        sample = Sample.objects.get(name="Test Sample")
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": sample.pk})
        )
        with self.assertRaises(MaterialPropertyValue.DoesNotExist):
            MaterialPropertyValue.objects.get(pk=self.value.pk)

    def test_post_redirects_to_next_url(self):
        self.client.force_login(self.member)
        sample = self.value.sample
        next_url = f"{reverse('sample-detail', kwargs={'pk': sample.pk})}?mode=edit"
        value = MaterialPropertyValue.objects.create(
            owner=self.member,
            sample=sample,
            property=self.value.property,
            average=Decimal("42.0"),
            standard_deviation=Decimal("0.1"),
        )

        response = self.client.post(
            f"{reverse(self.url_name, kwargs={'pk': value.pk})}?next={next_url}"
        )

        self.assertRedirects(response, next_url)

    def test_post_ignores_external_next_url(self):
        self.client.force_login(self.member)
        sample = self.value.sample
        value = MaterialPropertyValue.objects.create(
            owner=self.member,
            sample=sample,
            property=self.value.property,
            average=Decimal("42.0"),
            standard_deviation=Decimal("0.1"),
        )

        response = self.client.post(
            f"{reverse(self.url_name, kwargs={'pk': value.pk})}?next=https://evil.example/"
        )

        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": sample.pk})
        )

    def test_post_success_and_http_302_redirect_for_fk_only_members(self):
        self.client.force_login(self.member)
        sample = Sample.objects.get(name="Test Sample")
        value = MaterialPropertyValue.objects.create(
            owner=self.member,
            sample=sample,
            property=self.value.property,
            average=Decimal("98.1"),
            standard_deviation=Decimal("0.2"),
        )

        response = self.client.post(reverse(self.url_name, kwargs={"pk": value.pk}))

        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": sample.pk})
        )
        with self.assertRaises(MaterialPropertyValue.DoesNotExist):
            MaterialPropertyValue.objects.get(pk=value.pk)


class MaterialPropertyValueUpdateViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_materialpropertyvalue"),
            Permission.objects.get(codename="change_sample"),
        )
        cls.unit = Unit.objects.create(name="mg/L", owner=cls.owner)
        cls.default_basis = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Dry Matter",
            publication_status="published",
        )
        cls.alt_basis = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Volatile Solids",
            publication_status="published",
        )
        cls.property = MaterialProperty.objects.create(
            owner=cls.owner,
            name="Dry Matter",
            default_basis_component=cls.default_basis,
            publication_status="published",
        )
        cls.property.allowed_units.add(cls.unit)
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Digestate",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Sample with properties",
            material=cls.material,
            publication_status="published",
        )
        cls.value = MaterialPropertyValue.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            property=cls.property,
            basis_component=cls.default_basis,
            unit=cls.unit,
            average=Decimal("12.5"),
            standard_deviation=Decimal("0.5"),
            publication_status="private",
        )

    def test_sample_detail_shows_property_edit_link_for_private_sample_owner(self):
        self.sample.publication_status = "private"
        self.sample.save(update_fields=["publication_status"])
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse("materialpropertyvalue-update", kwargs={"pk": self.value.pk}),
        )

    def test_sample_detail_property_edit_link_preserves_edit_mode(self):
        self.sample.publication_status = "private"
        self.sample.save(update_fields=["publication_status"])
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f"{reverse('materialpropertyvalue-update', kwargs={'pk': self.value.pk})}?next=",
        )

    def test_sample_detail_hides_property_edit_link_for_outsider(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response,
            reverse("materialpropertyvalue-update", kwargs={"pk": self.value.pk}),
        )

    def test_property_value_absolute_url_points_to_sample_detail(self):
        self.assertEqual(
            self.value.get_absolute_url(),
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )

    def test_sample_detail_shows_canonical_property_mapping_for_properties(self):
        canonical_property = MaterialProperty.objects.create(
            owner=self.owner,
            name="Organic matter",
            publication_status="published",
        )
        aliased_property = MaterialProperty.objects.create(
            owner=self.owner,
            name="Volatile solids",
            comparable_property=canonical_property,
            publication_status="published",
        )
        MaterialPropertyValue.objects.create(
            owner=self.owner,
            sample=self.sample,
            property=aliased_property,
            unit=self.unit,
            average=Decimal("61.0"),
            standard_deviation=Decimal("0.5"),
            publication_status="private",
        )

        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Volatile solids")
        self.assertContains(response, "Canonical: Organic matter")

    def test_sample_detail_shows_value_level_basis_for_properties(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.value.basis_component.name)

    def test_sample_detail_hides_missing_property_standard_deviation(self):
        value = MaterialPropertyValue.objects.create(
            owner=self.owner,
            sample=self.sample,
            property=self.property,
            basis_component=self.default_basis,
            unit=self.unit,
            average=Decimal("61.25"),
            standard_deviation=None,
            publication_status="private",
        )

        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "61.25")
        self.assertNotContains(response, "61.25 ±")
        self.assertEqual(value.standard_deviation, None)

    def test_update_view_redirects_back_to_sample_detail(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("materialpropertyvalue-update", kwargs={"pk": self.value.pk}),
            data={
                "property": self.property.pk,
                "basis_component": self.alt_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "14.25",
                "standard_deviation": "0.75",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        self.value.refresh_from_db()
        self.assertEqual(self.value.average, Decimal("14.25"))
        self.assertEqual(self.value.standard_deviation, Decimal("0.75"))
        self.assertEqual(self.value.basis_component, self.alt_basis)

    def test_update_view_redirects_to_next_url(self):
        self.client.force_login(self.owner)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.post(
            f"{reverse('materialpropertyvalue-update', kwargs={'pk': self.value.pk})}?next={next_url}",
            data={
                "property": self.property.pk,
                "basis_component": self.alt_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "14.25",
                "standard_deviation": "0.75",
            },
        )

        self.assertRedirects(response, next_url)

    def test_update_view_ignores_external_next_url(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            f"{reverse('materialpropertyvalue-update', kwargs={'pk': self.value.pk})}?next=https://evil.example/",
            data={
                "property": self.property.pk,
                "basis_component": self.alt_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "14.25",
                "standard_deviation": "0.75",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )


class MaterialPropertyValueCreateAndDetailViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("add_materialpropertyvalue", "change_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.unit = Unit.objects.create(name="g/L", owner=cls.member)
        cls.default_basis = MaterialComponent.objects.create(
            owner=cls.member,
            name="Dry Matter",
        )
        cls.property = MaterialProperty.objects.create(
            owner=cls.member,
            name="Dry Matter",
            default_basis_component=cls.default_basis,
            publication_status="published",
        )
        cls.property.allowed_units.add(cls.unit)
        cls.material = Material.objects.create(
            owner=cls.member,
            name="Digestate",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.member,
            name="Sample for property creation",
            material=cls.material,
            publication_status="private",
        )
        cls.value = MaterialPropertyValue.objects.create(
            owner=cls.member,
            sample=cls.sample,
            property=cls.property,
            basis_component=cls.default_basis,
            unit=cls.unit,
            average=Decimal("12.5"),
            standard_deviation=Decimal("0.5"),
            publication_status="private",
        )

    def test_create_view_creates_value_for_related_sample_and_redirects(self):
        self.client.force_login(self.member)

        response = self.client.post(
            f"{reverse('materialpropertyvalue-create')}?sample={self.sample.pk}",
            data={
                "property": self.property.pk,
                "basis_component": self.default_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "18.25",
                "standard_deviation": "0.75",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        value = MaterialPropertyValue.objects.get(average=Decimal("18.25"))
        self.assertEqual(value.owner, self.member)
        self.assertEqual(value.sample, self.sample)
        self.assertIn(value, self.sample.property_values.all())

    def test_create_view_denies_owner_without_change_sample(self):
        """Child-add capability and ownership alone are insufficient: the
        actor must still be able to edit the parent sample."""
        change_sample = Permission.objects.get(
            codename="change_sample",
            content_type__app_label="materials",
        )
        self.member.groups.clear()
        member = get_user_model().objects.get(pk=self.member.pk)
        self.assertTrue(member.has_perm("materials.add_materialpropertyvalue"))
        member.user_permissions.remove(change_sample)
        member = get_user_model().objects.get(pk=self.member.pk)
        self.assertFalse(member.has_perm("materials.change_sample"))
        self.assertTrue(member.has_perm("materials.add_materialpropertyvalue"))
        count_before = self.sample.property_values.count()
        self.client.force_login(member)
        response = self.client.post(
            f"{reverse('materialpropertyvalue-create')}?sample={self.sample.pk}",
            data={
                "property": self.property.pk,
                "basis_component": self.default_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "18.25",
                "standard_deviation": "0.75",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.sample.property_values.count(), count_before)
        self.assertFalse(ReviewAction.objects.exists())

    def test_create_view_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.post(
            f"{reverse('materialpropertyvalue-create')}?sample={self.sample.pk}&next={next_url}",
            data={
                "property": self.property.pk,
                "basis_component": self.default_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "18.25",
                "standard_deviation": "0.75",
            },
        )

        self.assertRedirects(response, next_url)

    def test_create_view_allows_missing_standard_deviation(self):
        self.client.force_login(self.member)

        response = self.client.post(
            f"{reverse('materialpropertyvalue-create')}?sample={self.sample.pk}",
            data={
                "property": self.property.pk,
                "basis_component": self.default_basis.pk,
                "unit": self.unit.pk,
                "analytical_method": "",
                "sources": [],
                "average": "19.5",
                "standard_deviation": "",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        value = MaterialPropertyValue.objects.get(average=Decimal("19.5"))
        self.assertIsNone(value.standard_deviation)

    def test_detail_view_redirects_to_related_sample_detail(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("materialpropertyvalue-detail", kwargs={"pk": self.value.pk})
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )


class ComponentMeasurementUpdateViewTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.owner.user_permissions.add(
            Permission.objects.get(codename="change_componentmeasurement"),
            Permission.objects.get(codename="change_sample"),
        )
        cls.unit = Unit.objects.filter(name="%").first()
        if cls.unit is None:
            cls.unit = Unit.objects.create(
                name="%",
                symbol="percent",
                owner=cls.owner,
                publication_status="published",
            )
        elif not cls.unit.symbol or cls.unit.publication_status != "published":
            cls.unit.symbol = "percent"
            cls.unit.publication_status = "published"
            cls.unit.save(update_fields=["symbol", "publication_status"])

        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Composition group",
            publication_status="published",
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Carbon",
            publication_status="published",
        )
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Digestate",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Sample with measurements",
            material=cls.material,
            publication_status="published",
        )
        cls.measurement = ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            group=cls.group,
            component=cls.component,
            unit=cls.unit,
            average=Decimal("12.5"),
            standard_deviation=Decimal("0.5"),
            publication_status="private",
        )

    def test_sample_detail_shows_measurement_edit_link_for_private_sample_owner(self):
        self.sample.publication_status = "private"
        self.sample.save(update_fields=["publication_status"])
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse(
                "componentmeasurement-update",
                kwargs={"pk": self.measurement.pk},
            ),
        )

    def test_sample_detail_measurement_edit_link_preserves_edit_mode(self):
        self.sample.publication_status = "private"
        self.sample.save(update_fields=["publication_status"])
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f"{reverse('componentmeasurement-update', kwargs={'pk': self.measurement.pk})}?next=",
        )

    def test_sample_detail_hides_measurement_edit_link_for_outsider(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response,
            reverse(
                "componentmeasurement-update",
                kwargs={"pk": self.measurement.pk},
            ),
        )

    def test_measurement_absolute_url_points_to_sample_detail(self):
        self.assertEqual(
            self.measurement.get_absolute_url(),
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )

    def test_sample_detail_hides_missing_measurement_standard_deviation(self):
        measurement = ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.sample,
            group=self.group,
            component=self.component,
            unit=self.unit,
            average=Decimal("7.25"),
            standard_deviation=None,
            publication_status="private",
        )

        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "7.25")
        self.assertNotContains(response, "7.25 ±")
        self.assertEqual(measurement.standard_deviation, None)

    def test_update_view_redirects_back_to_sample_detail(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("componentmeasurement-update", kwargs={"pk": self.measurement.pk}),
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "14.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "comment": "Updated from sample detail",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        self.measurement.refresh_from_db()
        self.assertEqual(self.measurement.average, Decimal("14.25"))
        self.assertEqual(self.measurement.sample_size, 3)
        self.assertEqual(self.measurement.comment, "Updated from sample detail")
        self.assertFalse(self.measurement.excluded_from_normalization)

    def test_update_view_saves_normalization_exclusion(self):
        self.client.force_login(self.owner)

        response = self.client.post(
            reverse("componentmeasurement-update", kwargs={"pk": self.measurement.pk}),
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "14.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "excluded_from_normalization": "on",
                "comment": "Updated from sample detail",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        self.measurement.refresh_from_db()
        self.assertTrue(self.measurement.excluded_from_normalization)

    def test_sample_detail_marks_measurement_excluded_from_normalization(self):
        self.measurement.excluded_from_normalization = True
        self.measurement.save(update_fields=["excluded_from_normalization"])
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Excluded from normalization")

    def test_update_view_redirects_to_next_url(self):
        self.client.force_login(self.owner)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.post(
            f"{reverse('componentmeasurement-update', kwargs={'pk': self.measurement.pk})}?next={next_url}",
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "14.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "comment": "Updated from sample detail",
            },
        )

        self.assertRedirects(response, next_url)


class ComponentMeasurementCreateAndDetailViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("add_componentmeasurement", "change_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.unit = Unit.objects.filter(name="%").first()
        if cls.unit is None:
            cls.unit = Unit.objects.create(
                name="%",
                symbol="percent",
                owner=cls.member,
                publication_status="published",
            )
        elif not cls.unit.symbol or cls.unit.publication_status != "published":
            cls.unit.symbol = "percent"
            cls.unit.publication_status = "published"
            cls.unit.save(update_fields=["symbol", "publication_status"])

        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.member,
            name="Composition group",
            publication_status="published",
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.member,
            name="Carbon",
            publication_status="published",
        )
        cls.material = Material.objects.create(
            owner=cls.member,
            name="Digestate",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.member,
            name="Sample for measurement creation",
            material=cls.material,
            publication_status="private",
        )
        cls.measurement = ComponentMeasurement.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.group,
            component=cls.component,
            unit=cls.unit,
            average=Decimal("12.5"),
            standard_deviation=Decimal("0.5"),
            publication_status="private",
        )

    def test_sample_detail_shows_measurement_create_link_for_sample_owner(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}",
        )

    def test_sample_detail_measurement_create_link_preserves_edit_mode(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}&amp;next=",
        )

    def test_create_view_denies_owner_without_change_sample(self):
        """Child-add capability and ownership alone are insufficient: the
        actor must still be able to edit the parent sample."""
        change_sample = Permission.objects.get(
            codename="change_sample",
            content_type__app_label="materials",
        )
        self.member.groups.clear()
        member = get_user_model().objects.get(pk=self.member.pk)
        member.user_permissions.remove(change_sample)
        member = get_user_model().objects.get(pk=self.member.pk)
        self.assertFalse(member.has_perm("materials.change_sample"))
        self.assertTrue(member.has_perm("materials.add_componentmeasurement"))
        count_before = self.sample.component_measurements.count()
        self.client.force_login(member)
        response = self.client.post(
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}",
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "18.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "comment": "Created from dedicated route",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.sample.component_measurements.count(), count_before)
        self.assertFalse(ReviewAction.objects.exists())

    def test_create_view_creates_measurement_for_related_sample_and_redirects(self):
        self.client.force_login(self.member)

        response = self.client.post(
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}",
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "18.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "comment": "Created from dedicated route",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        measurement = ComponentMeasurement.objects.get(
            average=Decimal("18.25"),
            comment="Created from dedicated route",
        )
        self.assertEqual(measurement.owner, self.member)
        self.assertEqual(measurement.sample, self.sample)

    def test_create_view_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.post(
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}&next={next_url}",
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "18.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "comment": "Created from dedicated route",
            },
        )

        self.assertRedirects(response, next_url)

    def test_create_view_ignores_external_next_url(self):
        self.client.force_login(self.member)

        response = self.client.post(
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}&next=https://evil.example/",
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "18.25",
                "standard_deviation": "0.75",
                "sample_size": "3",
                "comment": "Created from dedicated route",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )

    def test_create_view_allows_missing_standard_deviation(self):
        self.client.force_login(self.member)

        response = self.client.post(
            f"{reverse('componentmeasurement-create')}?sample={self.sample.pk}",
            data={
                "group": self.group.pk,
                "component": self.component.pk,
                "basis_component": "",
                "analytical_method": "",
                "sources": [],
                "unit": self.unit.pk,
                "average": "21.0",
                "standard_deviation": "",
                "sample_size": "",
                "comment": "Without spread",
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )
        measurement = ComponentMeasurement.objects.get(
            average=Decimal("21.0"),
            comment="Without spread",
        )
        self.assertIsNone(measurement.standard_deviation)

    def test_detail_view_redirects_to_related_sample_detail(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("componentmeasurement-detail", kwargs={"pk": self.measurement.pk})
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )


class ComponentMeasurementModalDeleteViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("delete_componentmeasurement", "change_sample")
    url_name = "componentmeasurement-delete-modal"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.unit = Unit.objects.filter(name="%").first()
        if cls.unit is None:
            cls.unit = Unit.objects.create(
                name="%",
                symbol="percent",
                owner=cls.member,
                publication_status="published",
            )
        elif not cls.unit.symbol or cls.unit.publication_status != "published":
            cls.unit.symbol = "percent"
            cls.unit.publication_status = "published"
            cls.unit.save(update_fields=["symbol", "publication_status"])

        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.member,
            name="Composition group",
            publication_status="published",
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.member,
            name="Carbon",
            publication_status="published",
        )
        cls.material = Material.objects.create(
            owner=cls.member,
            name="Digestate",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.member,
            name="Sample for measurement deletion",
            material=cls.material,
            publication_status="private",
        )
        cls.measurement = ComponentMeasurement.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.group,
            component=cls.component,
            unit=cls.unit,
            average=Decimal("12.5"),
            standard_deviation=Decimal("0.5"),
            publication_status="private",
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_http_200_ok_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_form_contains_exactly_one_submit_button(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        )
        self.assertContains(response, 'type="submit"', count=1, status_code=200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_post_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )
        measurement = ComponentMeasurement.objects.create(
            owner=self.member,
            sample=self.sample,
            group=self.group,
            component=self.component,
            unit=self.unit,
            average=Decimal("42.0"),
            standard_deviation=Decimal("0.1"),
        )

        response = self.client.post(
            f"{reverse(self.url_name, kwargs={'pk': measurement.pk})}?next={next_url}"
        )

        self.assertRedirects(response, next_url)

    def test_post_ignores_external_next_url(self):
        self.client.force_login(self.member)
        measurement = ComponentMeasurement.objects.create(
            owner=self.member,
            sample=self.sample,
            group=self.group,
            component=self.component,
            unit=self.unit,
            average=Decimal("42.0"),
            standard_deviation=Decimal("0.1"),
        )

        response = self.client.post(
            f"{reverse(self.url_name, kwargs={'pk': measurement.pk})}?next=https://evil.example/"
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
        )

    def test_post_success_and_http_302_redirect_for_members(self):
        self.client.force_login(self.member)
        response = self.client.post(
            reverse(self.url_name, kwargs={"pk": self.measurement.pk})
        )
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        with self.assertRaises(ComponentMeasurement.DoesNotExist):
            ComponentMeasurement.objects.get(pk=self.measurement.pk)

    def test_sample_detail_shows_measurement_delete_link_for_owner(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse(self.url_name, kwargs={"pk": self.measurement.pk}),
        )

    def test_sample_detail_hides_measurement_delete_link_for_outsider(self):
        self.sample.publication_status = "published"
        self.sample.save(update_fields=["publication_status"])
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response,
            reverse(self.url_name, kwargs={"pk": self.measurement.pk}),
        )


# ----------- Analytical Method CRUD -----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class AnalyticalMethodCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    add_scope_query_param_to_list_urls = True

    model = AnalyticalMethod

    view_explorer_name = "materials-explorer"
    view_create_name = "analyticalmethod-create"
    view_published_list_name = "analyticalmethod-list"
    view_private_list_name = "analyticalmethod-list-owned"
    view_detail_name = "analyticalmethod-detail"
    view_modal_detail_name = "analyticalmethod-detail-modal"
    view_update_name = "analyticalmethod-update"
    view_delete_name = "analyticalmethod-delete-modal"

    create_object_data = {"name": "Test Method"}
    update_object_data = {"name": "Updated Test Method"}


class AnalyticalMethodDetailViewSamplesTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.method = AnalyticalMethod.objects.create(
            owner=cls.owner,
            name="Combustion analysis",
            publication_status="published",
        )
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Digestate",
            publication_status="published",
        )
        cls.property = MaterialProperty.objects.create(
            owner=cls.owner,
            name="Dry matter",
            publication_status="published",
        )
        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Chemical elements",
            publication_status="published",
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Carbon",
            publication_status="published",
        )
        cls.unit = Unit.objects.filter(name="%").first()
        if cls.unit is None:
            cls.unit = Unit.objects.create(name="%", symbol="percent", owner=cls.owner)
        elif not cls.unit.symbol:
            cls.unit.symbol = "percent"
            cls.unit.save(update_fields=["symbol"])

        cls.visible_sample = Sample.objects.create(
            owner=cls.owner,
            name="Published linked sample",
            material=cls.material,
            publication_status="published",
        )
        MaterialPropertyValue.objects.create(
            owner=cls.owner,
            sample=cls.visible_sample,
            property=cls.property,
            unit=cls.unit,
            analytical_method=cls.method,
            average=Decimal("42.0"),
            standard_deviation=Decimal("0.0"),
        )
        ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.visible_sample,
            group=cls.group,
            component=cls.component,
            analytical_method=cls.method,
            unit=cls.unit,
            average=Decimal("1.0"),
        )

        cls.private_sample = Sample.objects.create(
            owner=cls.owner,
            name="Private linked sample",
            material=cls.material,
            publication_status="private",
        )
        ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.private_sample,
            group=cls.group,
            component=cls.component,
            analytical_method=cls.method,
            unit=cls.unit,
            average=Decimal("2.0"),
        )

    def test_detail_view_lists_visible_related_samples_once_for_non_owner(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("analyticalmethod-detail", kwargs={"pk": self.method.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Samples analysed with this method"')
        self.assertContains(response, "Published linked sample", count=1)
        self.assertContains(
            response,
            reverse("sample-detail", kwargs={"pk": self.visible_sample.pk}),
        )
        self.assertNotContains(response, "Private linked sample")

    def test_detail_view_includes_private_related_samples_for_owner(self):
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("analyticalmethod-detail", kwargs={"pk": self.method.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Published linked sample")
        self.assertContains(response, "Private linked sample")

    def test_detail_view_uses_exists_for_related_samples_and_counts(self):
        property_only = Sample.objects.create(
            owner=self.owner,
            name="Property only",
            material=self.material,
            publication_status="published",
        )
        Sample.objects.create(
            owner=self.owner,
            name="Unlinked sample",
            material=self.material,
            publication_status="published",
        )
        MaterialPropertyValue.objects.create(
            owner=self.owner,
            sample=property_only,
            property=self.property,
            unit=self.unit,
            analytical_method=self.method,
            average=Decimal("1"),
        )
        self.client.force_login(self.owner)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                reverse("analyticalmethod-detail", kwargs={"pk": self.method.pk})
            )
            related_samples = list(response.context["related_samples"])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            related_samples, [self.private_sample, property_only, self.visible_sample]
        )
        self.assertEqual(response.context["related_samples_total"], 3)
        self.assertEqual(response.context["related_samples_published_total"], 2)
        related_sql = [
            query["sql"]
            for query in queries
            if 'FROM "materials_sample"' in query["sql"]
            and '"analytical_method_id"' in query["sql"]
        ]
        self.assertTrue(any("COUNT(" in sql for sql in related_sql))
        self.assertTrue(any("LIMIT" in sql for sql in related_sql))
        for sql in related_sql:
            self.assertEqual(sql.count("EXISTS("), 2)
            self.assertNotIn("SELECT DISTINCT", sql)
            self.assertNotIn('LEFT OUTER JOIN "materials_materialpropertyvalue"', sql)
            self.assertNotIn('LEFT OUTER JOIN "materials_componentmeasurement"', sql)


# ----------- Sample Series CRUD ---------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleSeriesCRUDViewsTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    modal_detail_view = True
    modal_create_view = True
    add_scope_query_param_to_list_urls = True

    model = SampleSeries

    view_explorer_name = "materials-explorer"
    view_create_name = "sampleseries-create"
    view_modal_create_name = "sampleseries-create-modal"
    view_published_list_name = "sampleseries-list"
    view_private_list_name = "sampleseries-list-owned"
    view_detail_name = "sampleseries-detail"
    view_modal_detail_name = "sampleseries-detail-modal"
    view_update_name = "sampleseries-update"
    view_delete_name = "sampleseries-delete-modal"

    create_object_data = {"name": "Test Series"}
    update_object_data = {"name": "Updated Test Series"}

    @classmethod
    def create_related_objects(cls):
        material = Material.objects.create(
            name="Test Material", publication_status="published"
        )
        return {"material": material}

    # Deleting a series NULLs the series FK on its auto-created member
    # samples — a write on reviewable rows the delete boundary forbids.
    # The deletion tests therefore detach the members first.
    def _detach_series_samples(self):
        self.unpublished_object.samples.all().delete()

    def test_delete_view_post_unpublished_as_owner(self):
        self._detach_series_samples()
        super().test_delete_view_post_unpublished_as_owner()

    def test_delete_view_post_unpublished_as_staff_user(self):
        self._detach_series_samples()
        super().test_delete_view_post_unpublished_as_staff_user()

    def test_delete_view_post_ignores_next_url_of_deleted_object(self):
        self._detach_series_samples()
        super().test_delete_view_post_ignores_next_url_of_deleted_object()


# ----------- Sample Series Utilities ----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleSeriesCreateDuplicateViewTestCase(
    AbstractTestCases.UserCreatedObjectCRUDViewTestCase
):
    create_view = False
    public_list_view = False
    private_list_view = False
    detail_view = False
    delete_view = False

    model = SampleSeries

    view_detail_name = "sampleseries-detail"
    view_update_name = "sampleseries-duplicate"

    create_object_data = {"name": "Test Series"}
    update_object_data = {"name": "Updated Test Series", "description": "New Duplicate"}

    @classmethod
    def create_related_objects(cls):
        return {
            "material": Material.objects.create(
                name="Test Material", publication_status="published"
            )
        }

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Duplicating a series requires the model add capability.
        cls.owner_user.user_permissions.add(
            Permission.objects.get(codename="add_sampleseries")
        )

    def get_update_success_url(self, pk=None):
        duplicate = SampleSeries.objects.exclude(pk=pk).latest("pk")
        return duplicate.get_absolute_url()

    # The update endpoint of this class is the duplicate form: duplicating a
    # published series is a legitimate copy action (read + add capability),
    # not an edit of a frozen record, so the generic published-edit denials
    # do not apply here.
    def test_update_view_get_published_as_owner(self):
        self.client.force_login(self.owner_user)
        response = self.client.get(self.get_update_url(self.published_object.pk))
        self.assertEqual(response.status_code, 200)

    def test_update_view_post_published_as_owner(self):
        self.client.force_login(self.owner_user)
        response = self.client.post(
            self.get_update_url(self.published_object.pk),
            self.compile_update_post_data(),
        )
        self.assertRedirects(
            response, self.get_update_success_url(pk=self.published_object.pk)
        )

    def test_update_view_get_published_as_staff_user(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(self.get_update_url(self.published_object.pk))
        self.assertEqual(response.status_code, 200)

    def test_update_view_post_published_as_staff_user(self):
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.get_update_url(self.published_object.pk),
            self.compile_update_post_data(),
        )
        self.assertRedirects(
            response, self.get_update_success_url(pk=self.published_object.pk)
        )

    def test_post_leaves_original_untouched_and_redirects_to_duplicate(self):
        original = SampleSeries.objects.get(pk=self.unpublished_object.pk)
        original_name = original.name
        original_material = original.material
        new_material = Material.objects.create(
            name="Duplicate Material", publication_status="published"
        )
        self.client.force_login(self.owner_user)
        response = self.client.post(
            reverse(self.view_update_name, kwargs={"pk": original.pk}),
            {"name": "Duplicated Series", "material": new_material.pk},
        )
        duplicate = SampleSeries.objects.get(name="Duplicated Series")
        self.assertNotEqual(duplicate.pk, original.pk)
        self.assertEqual(duplicate.material, new_material)
        self.assertFalse(duplicate.samples.exclude(material=new_material).exists())
        self.assertRedirects(
            response, duplicate.get_absolute_url(), fetch_redirect_response=False
        )
        original.refresh_from_db()
        self.assertEqual(original.name, original_name)
        self.assertEqual(original.material, original_material)

    def test_user_with_add_permission_can_duplicate_published_series(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse(self.view_update_name, kwargs={"pk": self.published_object.pk})
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(
            url,
            {
                "name": "Own Version Of Series",
                "material": self.published_object.material.pk,
            },
        )
        duplicate = SampleSeries.objects.get(name="Own Version Of Series")
        self.assertEqual(duplicate.owner, self.user_with_add_perm)
        self.assertEqual(duplicate.publication_status, "private")
        self.assertRedirects(
            response, duplicate.get_absolute_url(), fetch_redirect_response=False
        )
        self.published_object.refresh_from_db()
        self.assertEqual(self.published_object.name, "Test Series")

    def test_duplicating_published_series_skips_samples_hidden_from_requester(self):
        series = self.published_object
        visible = Sample.objects.create(
            name="Visible Sample",
            material=series.material,
            series=series,
            owner=self.owner_user,
            publication_status="published",
        )
        Sample.objects.create(
            name="Hidden Sample",
            material=series.material,
            series=series,
            owner=self.owner_user,
            publication_status="private",
        )
        self.client.force_login(self.user_with_add_perm)
        self.client.post(
            reverse(self.view_update_name, kwargs={"pk": series.pk}),
            {"name": "Filtered Copy", "material": series.material.pk},
        )
        duplicate = SampleSeries.objects.get(name="Filtered Copy")
        copied_names = set(duplicate.samples.values_list("name", flat=True))
        self.assertIn(f"{visible.name} (copy)", copied_names)
        self.assertNotIn("Hidden Sample (copy)", copied_names)

    def test_duplicate_form_is_presented_as_a_new_private_copy(self):
        self.client.force_login(self.user_with_add_perm)
        response = self.client.get(
            reverse(self.view_update_name, kwargs={"pk": self.published_object.pk})
        )
        self.assertEqual(response.context["form_title"], "Duplicate sample series")
        self.assertEqual(response.context["breadcrumb_action_label"], "Duplicate")
        self.assertNotContains(response, "Update sample series")
        self.assertContains(response, 'value="Save private copy"')
        self.assertContains(response, "creates a new private copy")

    def test_user_with_add_permission_cannot_duplicate_archived_series(self):
        self.published_object.publication_status = "archived"
        self.published_object.save()
        self.client.force_login(self.user_with_add_perm)
        url = reverse(self.view_update_name, kwargs={"pk": self.published_object.pk})
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_user_with_add_permission_cannot_duplicate_foreign_private_series(self):
        self.client.force_login(self.user_with_add_perm)
        url = reverse(self.view_update_name, kwargs={"pk": self.unpublished_object.pk})
        self.assertEqual(self.client.get(url).status_code, 403)


# ----------- Back URL Navigation Tests ----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class BackURLNavigationTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    """Test that back URL parameter is properly passed from list/detail navigation.

    Uses the standard CRUD test infrastructure so that objects are created via the
    proper fixtures/helpers that satisfy signal requirements.
    """

    create_view = False
    public_list_view = False
    private_list_view = False
    update_view = False
    delete_view = False

    model = SampleSeries

    view_detail_name = "sampleseries-detail"
    view_published_list_name = "sampleseries-list"

    create_object_data = {"name": "Back Nav Test Series"}
    update_object_data = {"name": "Updated Back Nav Test Series"}

    @classmethod
    def create_related_objects(cls):
        return {
            "material": Material.objects.create(
                name="Back Nav Test Material", publication_status="published"
            )
        }

    def test_sampleseries_detail_shows_back_to_results_button(self):
        """Detail page shows 'Back to results' button when back parameter is present."""
        self.client.force_login(self.non_owner_user)
        list_url = f"{reverse('sampleseries-list')}?scope=published"
        detail_url = (
            f"{reverse('sampleseries-detail', kwargs={'pk': self.published_object.pk})}"
            f"?back={quote(list_url, safe='')}"
        )
        response = self.client.get(detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Back to results")
        self.assertContains(response, f'href="{list_url}"')

    def test_sampleseries_detail_ignores_external_back_url(self):
        self.client.force_login(self.non_owner_user)
        detail_url = (
            f"{reverse('sampleseries-detail', kwargs={'pk': self.published_object.pk})}"
            "?back=https://evil.example/x"
        )

        response = self.client.get(detail_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Back to results")
        self.assertNotContains(response, "evil.example")

    def test_sampleseries_list_back_param_present_in_detail_links(self):
        """Sample series list links contain ?back= pointing to the current list URL."""
        self.client.force_login(self.staff_user)
        list_url = f"{reverse('sampleseries-list')}?scope=published"
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "?back=")

    def test_sampleseries_list_with_filters_back_param_contains_filters(self):
        """The back param on detail links encodes active filter/sort state."""
        self.client.force_login(self.staff_user)
        list_url = f"{reverse('sampleseries-list')}?scope=published"
        response = self.client.get(list_url)
        self.assertEqual(response.status_code, 200)
        expected_back_fragment = quote(list_url, safe="")
        self.assertContains(response, f"back={expected_back_fragment}")

    def test_back_param_is_not_nested_in_detail_links(self):
        """A list page reached via ?back= must not nest that param in links."""
        self.client.force_login(self.staff_user)
        list_url = reverse("sampleseries-list")
        response = self.client.get(f"{list_url}?back=/somewhere/&scope=published")
        self.assertEqual(response.status_code, 200)
        expected_back_fragment = quote(f"{list_url}?scope=published", safe="")
        self.assertContains(response, f"back={expected_back_fragment}")
        # A nested back param would appear percent-encoded inside the value.
        self.assertNotContains(response, "back%3D")

    def test_review_objects_use_next_parameter_not_back(self):
        """Objects in review status use ?next= for review flow, not ?back=."""
        review_object = SampleSeries.objects.create(
            name="Back Nav Review Series",
            publication_status="review",
            owner=self.non_owner_user,
            **self.related_objects,
        )

        self.client.force_login(self.staff_user)
        list_url = reverse("sampleseries-list-review")
        response = self.client.get(list_url, follow=True)
        self.assertEqual(response.status_code, 200)

        review_url = reverse(
            "object_management:review_item_detail",
            kwargs={
                "content_type_id": ContentType.objects.get_for_model(SampleSeries).id,
                "object_id": review_object.pk,
            },
        )
        self.assertContains(response, f"{review_url}?next=")
        self.assertNotContains(response, f"{review_url}?back=")


# ----------- Sample CRUD ----------------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class FeaturedSampleListViewTestCase(ViewWithPermissionsTestCase):
    def test_get_http_200_ok_for_anonymous(self):
        response = self.client.get(reverse("sample-list-featured"))
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.url, reverse("sample-gallery"))

    def test_get_http_200_ok_for_logged_in_users(self):
        self.client.force_login(self.outsider)
        response = self.client.get(reverse("sample-list-featured"))
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.url, reverse("sample-gallery"))


class SampleRepresentationViewsTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Test Material",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Test Sample",
            publication_status="published",
            material=cls.material,
            standalone=True,
        )
        cls.percent, _ = Unit.objects.get_or_create(
            owner=cls.owner, name="%", defaults={"symbol": "%"}
        )

    def test_public_list_includes_gallery_switch(self):
        response = self.client.get(reverse("sample-list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("sample-gallery"))
        self.assertContains(response, self.sample.name)

    def test_list_and_gallery_omit_standalone_label(self):
        list_response = self.client.get(reverse("sample-list"), {"scope": "published"})
        gallery_response = self.client.get(
            reverse("sample-gallery"), {"scope": "published"}
        )

        self.assertNotContains(list_response, "Standalone")
        self.assertNotContains(gallery_response, "Standalone")

    def test_detail_shows_external_permalink_and_literature_title(self):
        source = Source.objects.create(
            owner=self.owner,
            title="Phyllis2 database",
            citation_key="Phyllis2",
        )
        SampleExternalRecord.objects.create(
            sample=self.sample,
            source=source,
            external_id="1",
            url="https://phyllis.nl/Biomass/View/1",
            payload={
                "literature": [
                    {
                        "title": "Reference title",
                        "reference": "Raw reference",
                        "url": "",
                    }
                ]
            },
        )

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        v2_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"experience": "v2"},
        )

        for detail_response in (response, v2_response):
            self.assertContains(detail_response, "https://phyllis.nl/Biomass/View/1")
            self.assertContains(detail_response, "Phyllis2 #1")
            self.assertContains(detail_response, "Reference title")

    def test_public_list_includes_export_button(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("sample-list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "export-modal-sample-list-export")
        self.assertContains(response, "Export data")

    def test_public_gallery_renders_and_links_back_to_list(self):
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("sample-list"))
        # The whole card links to the detail page; no redundant CTA button.
        self.assertNotContains(response, ">Open sample</a>")
        self.assertContains(response, self.material.name)

    def test_private_gallery_renders_for_owner(self):
        self.sample.publication_status = "private"
        self.sample.save(update_fields=["publication_status"])
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-gallery-owned"), {"scope": "private"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse("sample-list-owned"))
        self.assertContains(response, "Edit metadata")

    def test_public_gallery_uses_series_image_when_sample_image_missing(self):
        series = SampleSeries.objects.create(
            owner=self.owner,
            name="Series With Image",
            material=self.material,
            image="materials_sampleseries/series-image.jpg",
        )
        sample = Sample.objects.create(
            owner=self.owner,
            name="Series-backed Sample",
            publication_status="published",
            material=self.material,
            series=series,
        )
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "materials_sampleseries/series-image.jpg")
        self.assertContains(response, 'loading="lazy"')
        self.assertContains(response, 'decoding="async"')
        self.assertContains(response, 'width="800"')
        self.assertContains(response, 'height="450"')
        self.assertContains(response, sample.name)

    def _add_sample_data(self):
        """Attach two measurements in one group plus one property value."""
        group = MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Chemical elements",
            publication_status="published",
        )
        wood = MaterialComponent.objects.create(
            owner=self.owner,
            name="Wood",
            publication_status="published",
        )
        ash = MaterialComponent.objects.create(
            owner=self.owner,
            name="Ash",
            publication_status="published",
        )
        ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.sample,
            group=group,
            component=wood,
            unit=self.percent,
            average=Decimal("60.0"),
        )
        ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.sample,
            group=group,
            component=ash,
            unit=self.percent,
            average=Decimal("10.0"),
        )
        moisture = MaterialProperty.objects.create(
            owner=self.owner,
            name="Moisture",
            publication_status="published",
        )
        MaterialPropertyValue.objects.create(
            owner=self.owner,
            sample=self.sample,
            property=moisture,
            average=Decimal("5.0"),
            publication_status="published",
        )

    def _card_for(self, response):
        return response.context["sample_cards"][self.sample.pk]

    def test_public_list_provides_sample_card_data(self):
        self._add_sample_data()
        response = self.client.get(reverse("sample-list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        card = self._card_for(response)
        self.assertEqual(card["measurement_count"], 2)
        self.assertEqual(card["property_value_count"], 1)
        self.assertEqual(card["component_preview"], ["Wood", "Ash"])
        self.assertEqual(card["component_preview_overflow"], 0)

    def test_public_gallery_provides_sample_card_data(self):
        self._add_sample_data()
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        card = self._card_for(response)
        self.assertEqual(card["measurement_count"], 2)
        self.assertEqual(card["property_value_count"], 1)
        self.assertEqual(card["component_preview"], ["Wood", "Ash"])

    def test_sample_card_component_preview_limits_to_three_with_overflow(self):
        group = MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Chemical elements",
            publication_status="published",
        )
        names = ["Carbon", "Hydrogen", "Nitrogen", "Oxygen"]
        components = [
            MaterialComponent.objects.create(
                owner=self.owner, name=name, publication_status="published"
            )
            for name in names
        ]
        for index, component in enumerate(components):
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=self.sample,
                group=group,
                component=component,
                unit=self.percent,
                average=Decimal(index + 1),
            )
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        card = self._card_for(response)
        self.assertEqual(card["component_preview"], ["Oxygen", "Nitrogen", "Hydrogen"])
        self.assertEqual(card["component_preview_overflow"], 1)

    def test_sample_card_component_preview_survives_repeated_measurements(self):
        group = MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Chemical elements",
            publication_status="published",
        )
        carbon = MaterialComponent.objects.create(
            owner=self.owner, name="Carbon", publication_status="published"
        )
        for _ in range(15):
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=self.sample,
                group=group,
                component=carbon,
                unit=self.percent,
                average=Decimal("50.0"),
            )
        for name, average in (("Hydrogen", "6"), ("Oxygen", "40"), ("Ash", "4")):
            component = MaterialComponent.objects.create(
                owner=self.owner, name=name, publication_status="published"
            )
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=self.sample,
                group=group,
                component=component,
                unit=self.percent,
                average=Decimal(average),
            )
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        card = self._card_for(response)
        self.assertEqual(card["measurement_count"], 18)
        self.assertEqual(card["component_preview"], ["Carbon", "Oxygen", "Hydrogen"])
        self.assertEqual(card["component_preview_overflow"], 1)

    def test_sample_card_component_preview_ranks_by_converted_weight_share(self):
        group = MaterialComponentGroup.objects.create(
            owner=self.owner, name="Chemical elements", publication_status="published"
        )
        g_per_kg = Unit.objects.create(owner=self.owner, name="g/kg", symbol="g/kg")
        for name, average, unit in (
            ("Nitrogen", "40", self.percent),
            ("Carbon", "300", g_per_kg),
            ("Zinc", "50", g_per_kg),
        ):
            component = MaterialComponent.objects.create(
                owner=self.owner, name=name, publication_status="published"
            )
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=self.sample,
                group=group,
                component=component,
                average=Decimal(average),
                unit=unit,
            )
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        card = self._card_for(response)
        self.assertEqual(card["component_preview"], ["Nitrogen", "Carbon", "Zinc"])

    def test_sample_card_preview_does_not_leak_into_empty_samples(self):
        self._add_sample_data()
        empty = Sample.objects.create(
            owner=self.owner,
            name="Empty sample",
            material=self.sample.material,
            publication_status="published",
        )
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        cards = response.context["sample_cards"]
        self.assertEqual(cards[self.sample.pk]["component_preview"], ["Wood", "Ash"])
        self.assertEqual(cards[empty.pk]["component_preview"], [])
        self.assertEqual(cards[empty.pk]["measurement_count"], 0)

    def test_gallery_renders_card_data_signals(self):
        self._add_sample_data()
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertContains(response, "data-sample-card-signals")
        self.assertContains(response, "Wood")

    def test_empty_sample_card_has_zeroed_signals(self):
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        card = self._card_for(response)
        self.assertEqual(card["measurement_count"], 0)
        self.assertEqual(card["property_value_count"], 0)
        self.assertEqual(card["component_preview"], [])
        self.assertEqual(card["component_preview_overflow"], 0)

    def test_detail_view_uses_series_image_when_sample_image_missing(self):
        series = SampleSeries.objects.create(
            owner=self.owner,
            name="Series With Image",
            material=self.material,
            image="materials_sampleseries/series-image.jpg",
        )
        sample = Sample.objects.create(
            owner=self.owner,
            name="Series-backed Sample",
            publication_status="published",
            material=self.material,
            series=series,
        )
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "materials_sampleseries/series-image.jpg")
        self.assertContains(response, "Showing the image from the linked sample series")
        self.assertContains(response, sample.name)

    def test_list_marks_list_segment_active(self):
        response = self.client.get(reverse("sample-list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        # Representation switcher is present.
        self.assertContains(response, 'aria-label="View toggle"')
        # The list segment is the active/current one on the list page.
        self.assertContains(response, 'aria-current="page"')
        self.assertContains(response, 'title="View as list"')
        # The gallery view is reachable as a peer.
        self.assertContains(response, 'title="View as gallery"')
        self.assertContains(response, reverse("sample-gallery"))

    def test_gallery_marks_featured_segment_active(self):
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="View toggle"')
        # Active segment links to the current path (gallery), list is a peer link.
        self.assertContains(response, 'aria-current="page"')
        self.assertContains(response, reverse("sample-list"))

    def test_detail_exposes_switcher_with_no_active_segment(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)
        # The same peer-view switcher appears on the detail header.
        self.assertContains(response, 'aria-label="Sample navigation"')
        self.assertContains(response, reverse("sample-list"))
        self.assertContains(response, reverse("sample-gallery"))
        # Detail is not a list representation, so no segment is marked active.
        self.assertNotContains(response, 'aria-pressed="true"')

    def test_gallery_orders_samples_with_images_first(self):
        series = SampleSeries.objects.create(
            owner=self.owner,
            name="Series With Image",
            material=self.material,
            image="materials_sampleseries/series-image.jpg",
        )
        Sample.objects.create(
            owner=self.owner,
            name="Alpha No-Image Sample",
            publication_status="published",
            material=self.material,
            standalone=True,
        )
        Sample.objects.create(
            owner=self.owner,
            name="Zebra Own-Image Sample",
            publication_status="published",
            material=self.material,
            standalone=True,
            image="materials_sample/zebra.jpg",
        )
        Sample.objects.create(
            owner=self.owner,
            name="Beta Series-Image Sample",
            publication_status="published",
            material=self.material,
            series=series,
            standalone=True,
        )
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        # Alphabetically, "Alpha" would sort first; image-bearing samples (own
        # image or via the linked series) lead for visual appeal instead.
        ordered_names = [obj.name for obj in response.context["object_list"]]
        self.assertLess(
            ordered_names.index("Zebra Own-Image Sample"),
            ordered_names.index("Alpha No-Image Sample"),
        )
        self.assertLess(
            ordered_names.index("Beta Series-Image Sample"),
            ordered_names.index("Alpha No-Image Sample"),
        )

    def test_detail_nav_shows_switcher_and_explorer_link(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)
        # The detail header reuses the same peer-representation switcher as the
        # list and gallery pages; the module Explorer stays a separate link
        # because it leads to a broader scope, not another representation.
        nav = self._context_nav_html(response)
        self.assertIn('aria-label="View toggle"', nav)
        self.assertIn(reverse("sample-list"), nav)
        self.assertIn(reverse("sample-gallery"), nav)
        self.assertIn(reverse("materials-explorer"), nav)

    def test_detail_nav_links_carry_scope_only(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit", "back": "/somewhere/"},
        )
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        # Detail page query params (mode, back, ...) must not leak into the
        # peer-view links; they navigate fresh with only the scope.
        self.assertIn(f"{reverse('sample-list')}?scope=published", nav)
        self.assertIn(f"{reverse('sample-gallery')}?scope=published", nav)
        self.assertNotIn("mode=edit", nav)

    def test_list_header_shows_switcher_and_separate_explorer_link(self):
        response = self.client.get(reverse("sample-list"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        switcher = self._view_switcher_html(response)
        # List and gallery are peer representations inside one control; the
        # Explorer stays a separate affordance next to it.
        self.assertIn(reverse("sample-gallery"), switcher)
        self.assertIn(reverse("sample-list"), switcher)
        self.assertNotIn(reverse("materials-explorer"), switcher)
        self.assertContains(response, reverse("materials-explorer"))
        # The current (list) view is visibly active.
        self.assertIn('aria-current="page"', switcher)

    def test_gallery_header_shows_switcher_with_gallery_active(self):
        response = self.client.get(reverse("sample-gallery"), {"scope": "published"})
        self.assertEqual(response.status_code, 200)
        switcher = self._view_switcher_html(response)
        self.assertIn(reverse("sample-list"), switcher)
        self.assertNotIn(reverse("materials-explorer"), switcher)
        self.assertContains(response, reverse("materials-explorer"))
        self.assertIn('aria-current="page"', switcher)
        self.assertIn(f'href="{reverse("sample-gallery")}?scope=published"', switcher)

    def test_switcher_preserves_active_filters_but_not_on_explorer(self):
        response = self.client.get(
            reverse("sample-list"), {"scope": "published", "q": "Test"}
        )
        self.assertEqual(response.status_code, 200)
        switcher = self._view_switcher_html(response)
        # Peer representations keep the active filter context.
        self.assertIn("q=Test", switcher)
        # The Explorer is module-level and does not take sample filters.
        self.assertContains(response, f'href="{reverse("materials-explorer")}"')

    def test_switcher_links_present_for_anonymous_and_authenticated(self):
        for authenticated in (False, True):
            if authenticated:
                self.client.force_login(self.owner)
            for url_name in ("sample-list", "sample-gallery"):
                with self.subTest(authenticated=authenticated, url_name=url_name):
                    response = self.client.get(
                        reverse(url_name), {"scope": "published"}
                    )
                    self.assertEqual(response.status_code, 200)
                    switcher = self._view_switcher_html(response)
                    self.assertIn(reverse("sample-gallery"), switcher)
                    self.assertIn(reverse("sample-list"), switcher)
                    self.assertContains(response, reverse("materials-explorer"))

    @staticmethod
    def _view_switcher_html(response):
        """Return the rendered peer-representation switcher of a response."""
        body = response.content.decode()
        return body.split('aria-label="View toggle"', 1)[1].split("</div>", 1)[0]

    @staticmethod
    def _context_nav_html(response):
        """Return the rendered sample context-nav block of a detail response."""
        body = response.content.decode()
        return body.split('aria-label="Sample navigation"', 1)[1].split("</nav>", 1)[0]

    def test_list_links_to_explorer_exactly_once(self):
        # One affordance in the card header next to the view switcher plus the
        # breadcrumb module link — no duplicated button in the options pane.
        for url_name in ("sample-list", "sample-gallery"):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name), {"scope": "published"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.content.decode().count(reverse("materials-explorer")),
                    2,
                )

    def test_detail_nav_preserves_private_scope_from_back_url(self):
        self.client.force_login(self.owner)
        back_url = f"{reverse('sample-list-owned')}?scope=private"
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"back": back_url},
        )
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        self.assertIn(f"{reverse('sample-list-owned')}?scope=private", nav)
        self.assertIn(f"{reverse('sample-gallery-owned')}?scope=private", nav)

    def test_detail_nav_preserves_review_scope_from_back_url(self):
        self.client.force_login(self.staff)
        back_url = f"{reverse('sample-list-review')}?scope=review"
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"back": back_url},
        )
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        self.assertIn(f"{reverse('sample-list-review')}?scope=review", nav)
        self.assertIn(f"{reverse('sample-gallery-review')}?scope=review", nav)

    def test_review_detail_nav_preserves_review_scope_from_next_url(self):
        review_sample = Sample.objects.create(
            owner=self.owner,
            name="Review Sample",
            publication_status="review",
            material=self.material,
            standalone=True,
        )
        self.client.force_login(self.staff)
        list_response = self.client.get(
            reverse("sample-list-review"), {"scope": "review"}
        )
        self.assertEqual(list_response.status_code, 200)
        review_url = reverse(
            "object_management:review_item_detail",
            kwargs={
                "content_type_id": ContentType.objects.get_for_model(Sample).id,
                "object_id": review_sample.pk,
            },
        )
        next_url = f"{reverse('sample-list-review')}?scope=review"
        card_url = f"{review_url}?next={quote(next_url, safe='')}"
        self.assertContains(list_response, card_url)
        response = self.client.get(card_url)
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        self.assertIn(f"{reverse('sample-list-review')}?scope=review", nav)
        self.assertIn(f"{reverse('sample-gallery-review')}?scope=review", nav)

    def test_detail_nav_ignores_review_scope_for_non_moderator(self):
        self.client.force_login(self.owner)
        back_url = f"{reverse('sample-list-review')}?scope=review"
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"back": back_url},
        )
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        self.assertIn(f"{reverse('sample-list')}?scope=published", nav)
        self.assertIn(f"{reverse('sample-gallery')}?scope=published", nav)
        self.assertNotIn(reverse("sample-gallery-review"), nav)

    def test_detail_nav_ignores_scope_on_unrelated_return_path(self):
        self.client.force_login(self.staff)
        for back_url in (
            f"{reverse('material-list')}?scope=private",
            f"{reverse('sample-list')}?scope=review",
            f"{reverse('sample-list-owned')}?scope=review",
        ):
            with self.subTest(back_url=back_url):
                response = self.client.get(
                    reverse("sample-detail", kwargs={"pk": self.sample.pk}),
                    {"back": back_url},
                )
                self.assertEqual(response.status_code, 200)
                nav = self._context_nav_html(response)
                self.assertIn(f"{reverse('sample-list')}?scope=published", nav)
                self.assertIn(f"{reverse('sample-gallery')}?scope=published", nav)

    def test_detail_nav_defaults_to_published_scope(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        self.assertIn(f"{reverse('sample-list')}?scope=published", nav)
        self.assertIn(f"{reverse('sample-gallery')}?scope=published", nav)

    def test_detail_nav_ignores_private_scope_for_anonymous(self):
        back_url = f"{reverse('sample-list-owned')}?scope=private"
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"back": back_url},
        )
        self.assertEqual(response.status_code, 200)
        nav = self._context_nav_html(response)
        self.assertIn(f"{reverse('sample-list')}?scope=published", nav)
        self.assertIn(f"{reverse('sample-gallery')}?scope=published", nav)


class SampleCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    modal_create_view = True

    model = Sample

    view_explorer_name = "materials-explorer"
    view_create_name = "sample-create"
    view_modal_create_name = "sample-create-modal"
    view_published_list_name = "sample-list"
    view_private_list_name = "sample-list-owned"
    view_detail_name = "sample-detail"
    view_update_name = "sample-update"
    view_delete_name = "sample-delete-modal"

    allow_create_for_any_authenticated_user = True
    add_scope_query_param_to_list_urls = True

    create_object_data = {"name": "Test Sample", "standalone": True}
    update_object_data = {"name": "Updated Test Sample", "standalone": True}

    def get_update_success_url(self, pk):
        return f"{reverse(self.view_detail_name, kwargs={'pk': pk})}?mode=edit"

    def test_detail_view_unpublished_as_owner(self):
        self.client.force_login(self.owner_user)
        response = self.client.get(self.get_detail_url(self.unpublished_object.pk))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, self.get_update_success_url(self.unpublished_object.pk)
        )
        self.assertContains(response, self.get_delete_url(self.unpublished_object.pk))

    # Deleting a sample cascades to its independent-evidence rows
    # (property values, component measurements) — rows the delete boundary
    # refuses to remove implicitly. The deletion tests therefore clear them
    # first so the sample itself is a legal delete target.
    def _clear_sample_evidence(self):
        self.unpublished_object.property_values.all().delete()
        self.unpublished_object.component_measurements.all().delete()

    def test_delete_view_post_unpublished_as_owner(self):
        self._clear_sample_evidence()
        super().test_delete_view_post_unpublished_as_owner()

    def test_delete_view_post_unpublished_as_staff_user(self):
        self._clear_sample_evidence()
        super().test_delete_view_post_unpublished_as_staff_user()

    def test_delete_view_post_ignores_next_url_of_deleted_object(self):
        self._clear_sample_evidence()
        super().test_delete_view_post_ignores_next_url_of_deleted_object()

    @classmethod
    def create_related_objects(cls):
        substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name()
        )
        material = Material.objects.create(
            name="Test Material", publication_status="published"
        )
        material.categories.add(substrate_category)
        cls.property = MaterialProperty.objects.create(
            name="Test Property", publication_status="published"
        )
        return {"material": material}

    @classmethod
    def create_published_object(cls):
        published_sample = super().create_published_object()
        MaterialPropertyValue.objects.create(
            sample=published_sample,
            property=cls.property,
            average=123.3,
            standard_deviation=0.13,
            publication_status="published",
        )
        return published_sample

    @classmethod
    def create_unpublished_object(cls):
        unpublished_sample = super().create_unpublished_object()
        MaterialPropertyValue.objects.create(
            sample=unpublished_sample,
            property=cls.property,
            average=123.3,
            standard_deviation=0.13,
            publication_status=unpublished_sample.publication_status,
        )
        return unpublished_sample

    def test_review_detail_view_does_not_link_back_to_itself(self):
        """On the review page the rail must not offer a link back to itself."""
        declined_sample = self.model.objects.create(
            name="Declined test sample",
            owner=self.owner_user,
            publication_status="declined",
            **self.related_objects,
        )
        self.client.force_login(self.owner_user)
        review_url = reverse(
            "object_management:review_item_detail",
            kwargs={
                "content_type_id": ContentType.objects.get_for_model(self.model).id,
                "object_id": declined_sample.pk,
            },
        )

        response = self.client.get(review_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Review feedback")
        self.assertNotContains(response, f'href="{review_url}')

    def test_detail_view_renders_region_and_site_with_links(self):
        region = Region.objects.create(
            name="Brittany", country="FR", publication_status="published"
        )
        site = Location.objects.create(name="Viaverda", publication_status="published")
        sample = self.model.objects.create(
            name="Geo sample",
            owner=self.owner_user,
            publication_status="published",
            location="Somewhere in Brittany",
            region=region,
            site=site,
            **self.related_objects,
        )

        response = self.client.get(self.get_detail_url(sample.pk))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Somewhere in Brittany")
        self.assertContains(
            response, reverse("region-detail", kwargs={"pk": region.pk})
        )
        self.assertContains(
            response, reverse("location-detail", kwargs={"pk": site.pk})
        )

    def test_detail_view_hides_private_region_and_site_of_published_sample(self):
        geo_owner = get_user_model().objects.create(username="private_geo_owner")
        region = Region.objects.create(
            name="Hidden region", country="FR", owner=geo_owner
        )
        site = Location.objects.create(
            name="Hidden site", address="Secret street 1", owner=geo_owner
        )
        sample = self.model.objects.create(
            name="Published sample with private geo",
            owner=self.owner_user,
            publication_status="published",
            region=region,
            site=site,
            **self.related_objects,
        )

        response = self.client.get(self.get_detail_url(sample.pk))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Secret street 1")
        self.assertNotContains(response, "Hidden region")
        self.assertNotContains(
            response, reverse("location-detail", kwargs={"pk": site.pk})
        )
        self.assertNotContains(
            response, reverse("region-detail", kwargs={"pk": region.pk})
        )

    def test_export_view_passes_requesting_user_to_task(self):
        self.client.force_login(self.owner_user)
        with patch(
            "materials.tasks.export_sample_measurements_to_excel.delay"
        ) as delay:
            delay.return_value.task_id = "task-id"
            response = self.client.get(
                reverse("sample-export", kwargs={"pk": self.unpublished_object.pk})
            )
        self.assertEqual(response.status_code, 200)
        delay.assert_called_once_with(
            self.unpublished_object.pk, user_id=self.owner_user.pk
        )

    def test_detail_view_without_geo_references_omits_region_and_site(self):
        self.client.force_login(self.owner_user)
        response = self.client.get(self.get_detail_url(self.unpublished_object.pk))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'sdv2-meta-label">Region')

    def test_quick_create_form_excludes_region_and_site(self):
        """Quick-create is a minimal draft form; geo lives in the sampling section."""
        self.client.force_login(self.owner_user)
        response = self.client.get(reverse(self.view_create_name))
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertNotIn("region", form.fields)
        self.assertNotIn("site", form.fields)

    def test_sampling_section_form_exposes_region_and_site(self):
        self.client.force_login(self.owner_user)
        response = self.client.get(
            f"{self.get_update_url(self.unpublished_object.pk)}?section=sampling"
        )
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertIn("region", form.fields)
        self.assertIn("site", form.fields)
        self.assertIn("location", form.fields)

    def test_sampling_section_update_saves_region_and_site(self):
        region = Region.objects.create(
            name="Brittany", country="FR", publication_status="published"
        )
        site = Location.objects.create(name="Viaverda", publication_status="published")
        self.client.force_login(self.owner_user)
        response = self.client.post(
            f"{self.get_update_url(self.unpublished_object.pk)}?section=sampling",
            {
                "standalone": "on",
                "region": str(region.pk),
                "site": str(site.pk),
            },
        )
        self.assertIn(response.status_code, (200, 302))
        self.unpublished_object.refresh_from_db()
        self.assertEqual(self.unpublished_object.region_id, region.pk)
        self.assertEqual(self.unpublished_object.site_id, site.pk)

    def test_update_view_prefills_material_autocomplete_with_material_name(self):
        substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name()
        )
        material = Material.objects.create(
            owner=self.owner_user,
            name="Prefill Material Without Abbreviation",
            abbreviation="",
            publication_status="private",
        )
        material.categories.add(substrate_category)
        self.unpublished_object.material = material
        self.unpublished_object.save(update_fields=["material"])

        self.client.force_login(self.owner_user)
        response = self.client.get(self.get_update_url(self.unpublished_object.pk))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, material.name)

    def test_list_view_published_as_authenticated_owner(self):
        if not self.public_list_view:
            self.skipTest("List view is not enabled for this test case.")
        self.client.force_login(self.owner_user)
        response = self.client.get(
            self.get_list_url(publication_status="published"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        if self.explorer_view:
            self.assertContains(response, self.get_explorer_url())
        if self.create_view:
            self.assertContains(
                response, self.get_create_url()
            )  # This is the difference to the original test function
        if self.private_list_view:
            self.assertContains(
                response, self.get_list_url(publication_status="private")
            )

    def test_list_view_published_as_authenticated_non_owner(self):
        if not self.public_list_view:
            self.skipTest("List view is not enabled for this test case.")
        self.client.force_login(self.non_owner_user)
        response = self.client.get(
            self.get_list_url(publication_status="published"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        if self.explorer_view:
            self.assertContains(response, self.get_explorer_url())
        if self.create_view:
            self.assertContains(
                response, self.get_create_url()
            )  # This is the difference to the original test function
        if self.private_list_view:
            self.assertContains(
                response, self.get_list_url(publication_status="private")
            )

    def test_list_view_private_as_authenticated_owner(self):
        if not self.private_list_view:
            self.skipTest("List view is not enabled for this test case")
        self.client.force_login(self.owner_user)
        response = self.client.get(
            self.get_list_url(publication_status="private"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        if self.explorer_view:
            self.assertContains(response, self.get_explorer_url())
        if self.create_view:
            self.assertContains(
                response, self.get_create_url()
            )  # This is the difference to the original test function
        if self.public_list_view:
            self.assertContains(
                response, self.get_list_url(publication_status="published")
            )

    def test_list_view_private_as_authenticated_non_owner(self):
        if not self.private_list_view:
            self.skipTest("List view is not enabled for this test case")
        self.client.force_login(self.non_owner_user)
        response = self.client.get(
            self.get_list_url(publication_status="private"), follow=True
        )
        self.assertEqual(response.status_code, 200)
        if self.explorer_view:
            self.assertContains(response, self.get_explorer_url())
        if self.create_view:
            self.assertContains(
                response, self.get_create_url()
            )  # This is the difference to the original test function
        if self.public_list_view:
            self.assertContains(
                response, self.get_list_url(publication_status="published")
            )


class SampleMaintenanceViewsTestCase(TestCase):
    """Section-based maintenance workspace for Sample quick-create and editing."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="sample-maintainer")
        cls.other = User.objects.create_user(username="other-maintainer")
        permissions = Permission.objects.filter(
            content_type__app_label="materials",
            codename__in=["add_sample", "change_sample"],
        )
        cls.owner.user_permissions.add(*permissions)
        cls.other.user_permissions.add(*permissions)
        substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name()
        )
        cls.substrate = Material.objects.create(
            name="Workshop substrate",
            owner=cls.owner,
            publication_status="published",
        )
        cls.substrate.categories.add(substrate_category)
        cls.series = SampleSeries.objects.create(
            name="Field campaign", owner=cls.owner, material=cls.substrate
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Pilot sample",
            material=cls.substrate,
            series=cls.series,
            description="Keep this description",
            location="Lab bench",
        )
        cls.source = Source.objects.create(
            owner=cls.owner,
            abbreviation="S-1",
            title="Lab report 1",
            publication_status="private",
        )
        cls.sample.sources.add(cls.source)

    def setUp(self):
        self.client.force_login(self.owner)

    def section_url(self, section="overview", sample=None):
        return (
            f"{reverse('sample-update', kwargs={'pk': (sample or self.sample).pk})}"
            f"?section={section}"
        )

    def test_create_shows_only_essential_fields(self):
        response = self.client.get(reverse("sample-create"))
        self.assertEqual(
            set(response.context["form"].fields),
            {"name", "material", "datetime", "standalone", "series"},
        )
        self.assertContains(response, "Save private draft")

    def test_create_with_minimal_data_saves_private_owned_draft(self):
        response = self.client.post(
            reverse("sample-create"),
            {
                "name": "Workshop sample",
                "material": str(self.substrate.pk),
                "standalone": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        sample = Sample.objects.get(name="Workshop sample")
        self.assertEqual(sample.owner, self.owner)
        self.assertEqual(sample.publication_status, "private")
        self.assertRedirects(
            response,
            f"{sample.get_absolute_url()}?mode=edit",
            fetch_redirect_response=False,
        )

    def test_create_requires_series_or_standalone(self):
        response = self.client.post(
            reverse("sample-create"),
            {"name": "Series-less", "material": str(self.substrate.pk)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Sample.objects.filter(name="Series-less").exists())

    def test_edit_workspace_lists_sample_sections_without_loaded_forms(self):
        response = self.client.get(f"{self.sample.get_absolute_url()}?mode=edit")
        self.assertContains(response, "data-workspace")
        self.assertContains(response, 'data-workspace-section="overview"')
        self.assertContains(response, 'data-workspace-section="sampling"')
        self.assertContains(response, 'data-workspace-section="analysis"')
        self.assertContains(response, 'data-workspace-section="sources"')
        self.assertContains(response, 'data-workspace-section="contributors"')
        self.assertNotContains(response, "TOTAL_FORMS")

    def test_edit_workspace_not_offered_to_non_owner_of_private_sample(self):
        self.client.force_login(self.other)
        response = self.client.get(f"{self.sample.get_absolute_url()}?mode=edit")
        self.assertNotContains(response, "data-workspace", status_code=403)

    def test_section_get_returns_editor_fragment(self):
        response = self.client.get(
            self.section_url("sampling"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["section"], "sampling")
        self.assertFalse(data["saved"])
        self.assertIn('name="datetime"', data["html"])
        self.assertIn('name="series"', data["html"])

    def test_overview_save_updates_only_overview_fields(self):
        response = self.client.post(
            self.section_url("overview"),
            {
                "name": "Renamed sample",
                "material": str(self.substrate.pk),
                "description": "New description",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.name, "Renamed sample")
        self.assertEqual(self.sample.description, "New description")
        self.assertEqual(self.sample.series, self.series)
        self.assertEqual(self.sample.location, "Lab bench")

    def test_sampling_save_preserves_known_date_precision(self):
        response = self.client.post(
            self.section_url("sampling"),
            {
                "datetime": "2024-08-27",
                "location": "Plot 7",
                "standalone": "on",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.datetime_precision, "date")
        self.assertEqual(self.sample.sampling_date_display, "27 Aug 2024")
        self.assertEqual(self.sample.location, "Plot 7")

    def test_sources_save_replaces_only_sources(self):
        second = Source.objects.create(
            owner=self.owner,
            abbreviation="S-2",
            title="Lab report 2",
            publication_status="private",
        )
        response = self.client.post(
            self.section_url("sources"),
            {"sources": [str(second.pk)]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        self.assertEqual(list(self.sample.sources.all()), [second])
        self.assertEqual(self.sample.name, "Pilot sample")

    def test_sources_reject_inaccessible_source(self):
        locked = Source.objects.create(
            owner=self.other,
            abbreviation="S-LOCKED",
            title="Not yours",
            publication_status="private",
        )
        response = self.client.post(
            self.section_url("sources"),
            {"sources": [str(locked.pk)]},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()["saved"])
        self.assertEqual(list(self.sample.sources.all()), [self.source])

    def test_legacy_sample_without_series_or_standalone_saves_other_sections(self):
        legacy = Sample.objects.create(
            owner=self.owner,
            name="Legacy sample",
            material=self.substrate,
            series=None,
            standalone=False,
        )
        response = self.client.post(
            self.section_url("analysis", sample=legacy),
            {"analysis_laboratory": "Lab X"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        legacy.refresh_from_db()
        self.assertEqual(legacy.analysis_laboratory, "Lab X")
        self.assertIsNone(legacy.series)
        self.assertFalse(legacy.standalone)

    def test_legacy_sample_sampling_section_still_enforces_series_invariant(self):
        legacy = Sample.objects.create(
            owner=self.owner,
            name="Legacy sample",
            material=self.substrate,
            series=None,
            standalone=False,
        )
        response = self.client.post(
            self.section_url("sampling", sample=legacy),
            {"location": "Plot 1"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()["saved"])
        self.assertIn("series", response.json()["html"])

    def test_contributors_section_adds_ordered_authors(self):
        author = Author.objects.create(
            first_names="Ada",
            last_names="Example",
            owner=self.owner,
            publication_status="published",
        )
        response = self.client.post(
            self.section_url("contributors"),
            {
                "sample_authors-TOTAL_FORMS": "1",
                "sample_authors-INITIAL_FORMS": "0",
                "sample_authors-0-author": str(author.pk),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        link = self.sample.sample_authors.get()
        self.assertEqual(link.author, author)
        self.assertEqual(link.position, 1)

    def test_contributors_summary_hides_authors_not_visible_to_editor(self):
        secret = Author.objects.create(
            last_names="Secretauthor",
            contact_email="secret-summary-author@example.com",
            owner=self.other,
        )
        SampleAuthor.objects.create(sample=self.sample, author=secret, position=1)
        author = Author.objects.create(
            last_names="Visibleauthor", owner=self.owner, publication_status="published"
        )
        response = self.client.post(
            self.section_url("contributors"),
            {
                "sample_authors-TOTAL_FORMS": "1",
                "sample_authors-INITIAL_FORMS": "0",
                "sample_authors-0-author": str(author.pk),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        html = response.json()["html"]
        self.assertIn("Visibleauthor", html)
        self.assertNotIn("Secretauthor", html)
        self.assertNotIn("secret-summary-author@example.com", html)

        workspace = self.client.get(f"{self.sample.get_absolute_url()}?mode=edit")
        self.assertNotContains(workspace, "Secretauthor")
        self.assertNotContains(workspace, "secret-summary-author@example.com")
        page = workspace.content.decode()
        start = page.index('id="workspace-section-contributors"')
        summary = page[start : page.index('id="workspace-editor-contributors"', start)]
        self.assertIn("Visibleauthor", summary)
        self.assertNotIn("No corresponding authors added yet", summary)

    def test_contributors_reject_author_not_visible_to_editor(self):
        locked = Author.objects.create(last_names="Locked", owner=self.other)
        response = self.client.post(
            self.section_url("contributors"),
            {
                "sample_authors-TOTAL_FORMS": "1",
                "sample_authors-INITIAL_FORMS": "0",
                "sample_authors-0-author": str(locked.pk),
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()["saved"])
        self.assertFalse(self.sample.sample_authors.exists())

    def test_unknown_section_returns_404(self):
        response = self.client.get(self.section_url("bogus"))
        self.assertEqual(response.status_code, 404)

    def test_private_sample_section_denied_for_non_owner(self):
        self.client.force_login(self.other)
        response = self.client.get(self.section_url("overview"))
        self.assertIn(response.status_code, (403, 404))

    def test_validation_error_returns_422_and_keeps_form_bound(self):
        response = self.client.post(
            self.section_url("overview"),
            {"name": "", "material": str(self.substrate.pk)},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        data = response.json()
        self.assertFalse(data["saved"])
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.name, "Pilot sample")

    def test_section_save_bumps_content_revision_and_writes_audit_event(self):
        revision = self.sample.content_revision
        response = self.client.post(
            self.section_url("overview"),
            {
                "name": "Renamed sample",
                "material": str(self.substrate.pk),
                "description": "New description",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.content_revision, revision + 1)
        event = ReviewAction.objects.get(
            content_type=ContentType.objects.get_for_model(Sample),
            object_id=self.sample.pk,
            action=ReviewAction.ACTION_EDITED,
        )
        self.assertEqual(event.user, self.owner)
        self.assertEqual(event.content_revision, self.sample.content_revision)
        self.assertIn("name", event.changed_fields)

    def test_denied_post_lock_decision_rolls_back_section_save(self):
        from utils.object_management.policy import Decision

        revision = self.sample.content_revision
        with patch(
            "utils.object_management.services.decide",
            side_effect=lambda *args, **kwargs: Decision(False, "immutable_state"),
        ):
            response = self.client.post(
                self.section_url("overview"),
                {
                    "name": "Must not save",
                    "material": str(self.substrate.pk),
                    "description": "Must not save",
                },
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(response.status_code, 403)
        self.sample.refresh_from_db()
        self.assertEqual(self.sample.name, "Pilot sample")
        self.assertEqual(self.sample.content_revision, revision)
        self.assertFalse(
            ReviewAction.objects.filter(
                object_id=self.sample.pk, action=ReviewAction.ACTION_EDITED
            ).exists()
        )


class SampleDetailAttributionTestCase(ViewWithPermissionsTestCase):
    """Sample detail attribution: bibliography authors, not the owner."""

    member_permissions = ["add_sample", "change_sample"]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Attribution material",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Attributed sample",
            material=cls.material,
            standalone=True,
            publication_status="published",
        )
        cls.author = Author.objects.create(
            first_names="Saskia",
            last_names="Hertel",
            institution="HAW Hamburg",
            owner=cls.owner,
            publication_status="published",
        )
        SampleAuthor.objects.create(sample=cls.sample, author=cls.author)
        cls.url = reverse("sample-detail", kwargs={"pk": cls.sample.pk})

    def test_detail_labels_contributors_as_corresponding_authors(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Corresponding authors")
        self.assertContains(response, "Hertel, Saskia")
        self.assertContains(response, "HAW Hamburg")

    def test_detail_does_not_display_owner_prominently(self):
        response = self.client.get(self.url)
        self.assertNotContains(response, "Editor</span>")
        self.assertNotContains(response, "Contributed by")

    def test_anonymous_does_not_see_private_author(self):
        secret = Author.objects.create(
            last_names="Secretauthor",
            contact_email="secret-sample-author@example.com",
            owner=self.outsider,
        )
        SampleAuthor.objects.create(sample=self.sample, author=secret)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Secretauthor")
        self.assertNotContains(response, "secret-sample-author@example.com")


class SampleMeasurementWorkspaceTestCase(TestCase):
    """Table-style measurement and property entry in the Sample workspace."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="measurement-owner")
        cls.editor = User.objects.create_user(username="metadata-editor")
        cls.owner.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="materials",
                codename__in=[
                    "add_sample",
                    "change_sample",
                    "add_componentmeasurement",
                    "change_componentmeasurement",
                    "delete_componentmeasurement",
                    "add_materialpropertyvalue",
                ],
            )
        )
        cls.editor.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="materials", codename="change_sample"
            )
        )
        substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name()
        )
        cls.substrate = Material.objects.create(
            name="Measurement substrate",
            owner=cls.owner,
            publication_status="published",
        )
        cls.substrate.categories.add(substrate_category)
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Measurement sample",
            material=cls.substrate,
            standalone=True,
        )
        cls.other_sample = Sample.objects.create(
            owner=cls.owner,
            name="Other sample",
            material=cls.substrate,
            standalone=True,
        )
        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Proximate analysis",
            publication_status="published",
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Ash",
            publication_status="published",
        )
        cls.moisture = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Moisture",
            publication_status="published",
        )
        cls.unit = Unit.objects.create(
            name="%",
            symbol="percent",
            owner=cls.owner,
            publication_status="published",
        )
        cls.property = MaterialProperty.objects.create(
            owner=cls.owner,
            name="Biogas yield",
            publication_status="published",
        )
        cls.measurement = ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            group=cls.group,
            component=cls.component,
            unit=cls.unit,
            average=Decimal("12.5"),
        )
        cls.source = Source.objects.create(
            owner=cls.owner,
            abbreviation="M-1",
            title="Measurement report",
            publication_status="private",
        )
        ObjectEditorGrant.objects.create(content_object=cls.sample, editor=cls.editor)

    def setUp(self):
        self.client.force_login(self.owner)

    def section_url(self, section):
        return f"{self.sample.update_url}?section={section}"

    def measurement_formset(self, rows, initial=0):
        data = {
            "component_measurements-TOTAL_FORMS": str(len(rows)),
            "component_measurements-INITIAL_FORMS": str(initial),
            "component_measurements-MIN_NUM_FORMS": "0",
            "component_measurements-MAX_NUM_FORMS": "1000",
        }
        for index, row in enumerate(rows):
            for field, value in row.items():
                data[f"component_measurements-{index}-{field}"] = value
        return data

    def measurement_row(self, **overrides):
        return {
            "group": str(self.group.pk),
            "component": str(self.component.pk),
            "unit": str(self.unit.pk),
            "average": "8.25",
            **overrides,
        }

    def property_formset(self, rows, initial=0):
        data = {
            "property_values-TOTAL_FORMS": str(len(rows)),
            "property_values-INITIAL_FORMS": str(initial),
            "property_values-MIN_NUM_FORMS": "0",
            "property_values-MAX_NUM_FORMS": "1000",
        }
        for index, row in enumerate(rows):
            for field, value in row.items():
                data[f"property_values-{index}-{field}"] = value
        return data

    def test_edit_workspace_offers_measurement_and_property_sections(self):
        response = self.client.get(f"{self.sample.get_absolute_url()}?mode=edit")
        self.assertContains(response, 'data-workspace-section="measurements"')
        self.assertContains(response, 'data-workspace-section="properties"')
        self.assertNotContains(response, "component_measurements-TOTAL_FORMS")

    def test_measurement_sections_hidden_without_management_rights(self):
        self.client.force_login(self.editor)
        response = self.client.get(f"{self.sample.get_absolute_url()}?mode=edit")
        self.assertContains(response, 'data-workspace-section="overview"')
        self.assertNotContains(response, 'data-workspace-section="measurements"')
        self.assertNotContains(response, 'data-workspace-section="properties"')

    def test_measurements_editor_get_returns_lazy_formset_fragment(self):
        response = self.client.get(
            self.section_url("measurements"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["section"], "measurements")
        self.assertFalse(data["saved"])
        self.assertIn("component_measurements-TOTAL_FORMS", data["html"])
        self.assertIn("component_measurements-0-component", data["html"])
        self.assertIn("component_measurements-__prefix__-component", data["html"])

    def test_measurements_editor_denied_for_metadata_only_editor(self):
        self.client.force_login(self.editor)
        response = self.client.get(
            self.section_url("measurements"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 403)

    def test_properties_section_open_to_owner_of_published_sample(self):
        Sample.objects.filter(pk=self.sample.pk).update(publication_status="published")
        response = self.client.get(
            self.section_url("properties"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("property_values-TOTAL_FORMS", response.json()["html"])
        for section in ("overview", "measurements"):
            response = self.client.get(
                self.section_url(section), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
            )
            self.assertEqual(response.status_code, 403, section)

    def test_measurements_post_creates_rows_owned_by_requesting_user(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(id=str(self.measurement.pk)),
                    self.measurement_row(component=str(self.moisture.pk)),
                    self.measurement_row(
                        component=str(self.component.pk),
                        average="3.1",
                        standard_deviation="0.2",
                        sample_size="3",
                    ),
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        measurements = self.sample.component_measurements.order_by("pk")
        self.assertEqual(measurements.count(), 3)
        new = measurements.get(component=self.moisture)
        self.assertEqual(new.sample, self.sample)
        self.assertEqual(new.owner, self.owner)
        self.assertEqual(new.publication_status, "private")
        self.assertEqual(new.average, Decimal("8.25"))
        detailed = measurements.get(standard_deviation=Decimal("0.2"))
        self.assertEqual(detailed.sample_size, 3)

    def test_measurements_post_saves_sources_of_new_and_existing_rows(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        id=str(self.measurement.pk), sources=[str(self.source.pk)]
                    ),
                    self.measurement_row(
                        component=str(self.moisture.pk),
                        sources=[str(self.source.pk)],
                    ),
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["saved"])
        self.measurement.refresh_from_db()
        self.assertEqual(list(self.measurement.sources.all()), [self.source])
        new = self.sample.component_measurements.get(component=self.moisture)
        self.assertEqual(list(new.sources.all()), [self.source])

    def test_measurements_post_saves_normalization_exclusion(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        id=str(self.measurement.pk),
                        excluded_from_normalization="on",
                    )
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["saved"])
        self.measurement.refresh_from_db()
        self.assertTrue(self.measurement.excluded_from_normalization)

    def test_measurements_post_changes_group_of_existing_row(self):
        other_group = MaterialComponentGroup.objects.create(
            owner=self.editor,
            name="Carbohydrates",
            publication_status="published",
        )
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        id=str(self.measurement.pk),
                        group=str(other_group.pk),
                        component=str(self.moisture.pk),
                    )
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["saved"])
        self.measurement.refresh_from_db()
        self.assertEqual(self.measurement.group, other_group)
        self.assertEqual(self.measurement.component, self.moisture)

    def test_measurements_post_rejects_change_to_inaccessible_group(self):
        locked = MaterialComponentGroup.objects.create(
            owner=self.editor,
            name="Locked group",
            publication_status="private",
        )
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        id=str(self.measurement.pk), group=str(locked.pk)
                    )
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.measurement.refresh_from_db()
        self.assertEqual(self.measurement.group, self.group)

    def test_measurements_post_invalid_rows_roll_back_everything(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(component=str(self.moisture.pk)),
                    self.measurement_row(component="", average="4.0"),
                ]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(response.json()["saved"])
        self.assertEqual(self.sample.component_measurements.count(), 1)

    def test_measurements_post_blank_average_is_not_saved_as_zero(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [self.measurement_row(component=str(self.moisture.pk), average="")]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.assertFalse(self.sample.component_measurements.filter(average=0).exists())

    def test_measurements_post_rejects_rows_of_other_samples(self):
        foreign = ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.other_sample,
            group=self.group,
            component=self.moisture,
            unit=self.unit,
            average=Decimal("1.0"),
        )
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [self.measurement_row(id=str(foreign.pk), average="9.9")], initial=1
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        foreign.refresh_from_db()
        self.assertEqual(foreign.average, Decimal("1.0"))
        self.assertEqual(foreign.sample, self.other_sample)

    def test_measurements_post_rejects_inaccessible_component(self):
        locked = MaterialComponent.objects.create(
            owner=self.editor,
            name="Locked component",
            publication_status="private",
        )
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset([self.measurement_row(component=str(locked.pk))]),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.sample.component_measurements.count(), 1)

    def test_measurements_delete_flag_removes_row(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [self.measurement_row(id=str(self.measurement.pk), DELETE="on")],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        self.assertEqual(self.sample.component_measurements.count(), 0)

    def test_properties_editor_denied_without_property_permission(self):
        self.client.force_login(self.editor)
        response = self.client.get(
            self.section_url("properties"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 403)

    def test_properties_post_creates_values(self):
        response = self.client.post(
            self.section_url("properties"),
            self.property_formset(
                [
                    {
                        "property": str(self.property.pk),
                        "average": "312.5",
                        "unit": str(self.unit.pk),
                    }
                ]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        value = self.sample.property_values.get()
        self.assertEqual(value.property, self.property)
        self.assertEqual(value.owner, self.owner)
        self.assertEqual(value.average, Decimal("312.5"))

    def test_properties_editor_offers_comment_field(self):
        response = self.client.get(
            self.section_url("properties"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("property_values-__prefix__-comment", response.json()["html"])

    def test_measurements_editor_offers_limit_fields(self):
        response = self.client.get(
            self.section_url("measurements"), HTTP_X_REQUESTED_WITH="XMLHttpRequest"
        )
        self.assertEqual(response.status_code, 200)
        html = response.json()["html"]
        for field in ("value_qualifier", "limit_type", "detection_limit"):
            self.assertIn(f"component_measurements-__prefix__-{field}", html)

    def test_measurements_post_saves_reporting_limit(self):
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        average="0.8",
                        value_qualifier="less_than",
                        limit_type="rl",
                        detection_limit="0.8",
                    )
                ]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        measurement = self.sample.component_measurements.exclude(
            pk=self.measurement.pk
        ).get()
        self.assertEqual(measurement.value_qualifier, "less_than")
        self.assertEqual(measurement.limit_type, "rl")
        self.assertEqual(measurement.detection_limit, Decimal("0.8"))
        self.assertEqual(measurement.display_value, "<0.8")

    def test_measurements_post_drops_stale_raw_limit_text(self):
        measurement = ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.sample,
            group=self.group,
            component=self.component,
            unit=self.unit,
            average=Decimal("0.1"),
            raw_value="(0,1)<LD=6,57",
            value_qualifier=MeasurementValueQualifier.BELOW_DETECTION_LIMIT,
            detection_limit=Decimal("6.57"),
            raw_detection_limit="6,57",
        )
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        id=str(measurement.pk),
                        average="0.8",
                        value_qualifier="less_than",
                        limit_type="rl",
                        detection_limit="0.8",
                    )
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"], response.json())
        measurement.refresh_from_db()
        self.assertEqual(measurement.raw_value, "")
        self.assertEqual(measurement.raw_detection_limit, "")
        self.assertEqual(measurement.display_value, "<0.8")
        self.assertEqual(measurement.display_detection_limit, "0.8")

    def test_measurements_post_limit_type_change_drops_raw_limit_text(self):
        measurement = ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.sample,
            group=self.group,
            component=self.component,
            unit=self.unit,
            average=Decimal("0.1"),
            value_qualifier=MeasurementValueQualifier.LESS_THAN,
            limit_type=MeasurementLimitType.LOD,
            detection_limit=Decimal("6.57"),
            raw_detection_limit="LD=6,57",
        )
        response = self.client.post(
            self.section_url("measurements"),
            self.measurement_formset(
                [
                    self.measurement_row(
                        id=str(measurement.pk),
                        average="0.1",
                        value_qualifier="less_than",
                        limit_type="rl",
                        detection_limit="6.57",
                    )
                ],
                initial=1,
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertTrue(response.json()["saved"], response.json())
        measurement.refresh_from_db()
        self.assertEqual(measurement.limit_type, "rl")
        self.assertEqual(measurement.raw_detection_limit, "")
        self.assertEqual(measurement.display_detection_limit, "6.57")

    def test_properties_post_saves_limit_type(self):
        response = self.client.post(
            self.section_url("properties"),
            self.property_formset(
                [
                    {
                        "property": str(self.property.pk),
                        "average": "0.5",
                        "unit": str(self.unit.pk),
                        "value_qualifier": "less_than",
                        "limit_type": "loq",
                        "detection_limit": "0.5",
                    }
                ]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        value = self.sample.property_values.get()
        self.assertEqual(value.limit_type, "loq")
        self.assertEqual(value.detection_limit, Decimal("0.5"))

    def test_properties_post_saves_comment(self):
        response = self.client.post(
            self.section_url("properties"),
            self.property_formset(
                [
                    {
                        "property": str(self.property.pk),
                        "average": "312.5",
                        "unit": str(self.unit.pk),
                        "comment": "calculated; C approximated as OM/1.8",
                    }
                ]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        value = self.sample.property_values.get()
        self.assertEqual(value.comment, "calculated; C approximated as OM/1.8")

    def test_properties_post_records_creation_audit_on_evidence_row(self):
        response = self.client.post(
            self.section_url("properties"),
            self.property_formset(
                [
                    {
                        "property": str(self.property.pk),
                        "average": "312.5",
                        "unit": str(self.unit.pk),
                    }
                ]
            ),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["saved"])
        value = self.sample.property_values.get()
        event = ReviewAction.objects.get(
            content_type=ContentType.objects.get_for_model(MaterialPropertyValue),
            object_id=value.pk,
            action=ReviewAction.ACTION_CREATED,
        )
        self.assertEqual(event.user, self.owner)
        self.assertEqual(event.content_revision, value.content_revision)

    def test_denied_boundary_rolls_back_measurement_rows(self):
        from utils.object_management.policy import Decision

        with patch(
            "utils.object_management.services.decide",
            side_effect=lambda *args, **kwargs: Decision(False, "invalid_state"),
        ):
            response = self.client.post(
                self.section_url("measurements"),
                self.measurement_formset(
                    [self.measurement_row(component=str(self.moisture.pk))]
                ),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.sample.component_measurements.count(), 1)


# ----------- Sample utilities -----------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleAddPropertyViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = "add_materialpropertyvalue"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        content_type = ContentType.objects.get_for_model(MaterialPropertyValue)
        permission, _ = Permission.objects.get_or_create(
            codename="add_materialpropertyvalue",
            content_type=content_type,
            defaults={"name": "Can add material property value"},
        )
        cls.owner.user_permissions.add(permission)
        cls.owner.user_permissions.add(
            Permission.objects.get(
                codename="change_sample",
                content_type__app_label="materials",
            )
        )
        material = Material.objects.create(name="Test Material")
        series = SampleSeries.objects.create(
            owner=cls.owner, name="Test Series", material=material
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner, name="Test Sample", material=material, series=series
        )
        cls.default_basis = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Dry Matter",
        )
        cls.selected_basis = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Volatile Solids",
        )
        cls.property = MaterialProperty.objects.create(
            name="Test Property",
            owner=cls.owner,
            default_basis_component=cls.default_basis,
        )
        cls.unit = Unit.objects.create(name="mg/L", owner=cls.owner)
        cls.property.allowed_units.add(cls.unit)

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_http_200_ok_for_owners(self):
        self.client.force_login(self.sample.owner)
        response = self.client.get(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_form_contains_exactly_one_submit_button(self):
        self.client.force_login(self.sample.owner)
        response = self.client.get(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        )
        self.assertContains(response, 'type="submit"', count=1, status_code=200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_post_success_and_http_302_redirect_for_owners(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": MaterialProperty.objects.get(name="Test Property").pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        response = self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk}), data
        )
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

    def test_post_success_redirects_to_next_url(self):
        self.client.force_login(self.sample.owner)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )
        data = {
            "property": MaterialProperty.objects.get(name="Test Property").pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        response = self.client.post(
            f"{reverse('sample-add-property', kwargs={'pk': self.sample.pk})}?next={next_url}",
            data,
        )
        self.assertRedirects(response, next_url)

    def test_post_ignores_external_next_url(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": MaterialProperty.objects.get(name="Test Property").pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        response = self.client.post(
            f"{reverse('sample-add-property', kwargs={'pk': self.sample.pk})}?next=https://evil.example/",
            data,
        )
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

    def test_post_creates_value_and_adds_it_to_sample(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": MaterialProperty.objects.get(name="Test Property").pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"), standard_deviation=Decimal("0.1337")
        )
        self.assertEqual(value.owner, self.sample.owner)
        self.assertIn(value, self.sample.property_values.all())

    def test_post_persists_selected_unit(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": self.property.pk,
            "unit": self.unit.pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"),
            standard_deviation=Decimal("0.1337"),
        )
        self.assertEqual(value.unit, self.unit)

    def test_post_defaults_basis_component_from_property(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": self.property.pk,
            "unit": self.unit.pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"),
            standard_deviation=Decimal("0.1337"),
        )
        self.assertEqual(value.basis_component, self.default_basis)

    def test_post_persists_selected_basis_component(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": self.property.pk,
            "basis_component": self.selected_basis.pk,
            "unit": self.unit.pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"),
            standard_deviation=Decimal("0.1337"),
        )
        self.assertEqual(value.basis_component, self.selected_basis)

    def test_get_http_403_for_non_owner_with_permission(self):
        """Non-owner with add_materialpropertyvalue should be denied (#206)."""
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_post_http_403_for_non_owner_with_permission(self):
        """Non-owner with add_materialpropertyvalue should be denied on POST (#206)."""
        self.client.force_login(self.member)
        data = {
            "property": self.property.pk,
            "average": 99.0,
            "standard_deviation": 1.0,
        }
        response = self.client.post(
            reverse("sample-add-property", kwargs={"pk": self.sample.pk}), data
        )
        self.assertEqual(response.status_code, 403)


class SampleModalAddPropertyViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = "add_materialpropertyvalue"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        content_type = ContentType.objects.get_for_model(MaterialPropertyValue)
        permission, _ = Permission.objects.get_or_create(
            codename="add_materialpropertyvalue",
            content_type=content_type,
            defaults={"name": "Can add material property value"},
        )
        cls.owner.user_permissions.add(permission)
        cls.owner.user_permissions.add(
            Permission.objects.get(
                codename="change_sample",
                content_type__app_label="materials",
            )
        )
        material = Material.objects.create(name="Test Material")
        series = SampleSeries.objects.create(
            owner=cls.owner, name="Test Series", material=material
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner, name="Test Sample", material=material, series=series
        )
        cls.default_basis = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Dry Matter",
        )
        cls.selected_basis = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Volatile Solids",
        )
        cls.property = MaterialProperty.objects.create(
            name="Test Property",
            owner=cls.owner,
            default_basis_component=cls.default_basis,
        )
        cls.unit = Unit.objects.create(name="g/L", owner=cls.owner)
        cls.property.allowed_units.add(cls.unit)

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_http_200_ok_for_owners(self):
        self.client.force_login(self.sample.owner)
        response = self.client.get(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_form_contains_exactly_one_submit_button(self):
        self.client.force_login(self.sample.owner)
        response = self.client.get(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk})
        )
        self.assertContains(response, 'type="submit"', count=1, status_code=200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_post_success_and_http_302_redirect_for_owners(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": MaterialProperty.objects.get(name="Test Property").pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        response = self.client.post(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk}), data
        )
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

    def test_post_creates_value_and_adds_it_to_sample(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": MaterialProperty.objects.get(name="Test Property").pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"), standard_deviation=Decimal("0.1337")
        )
        self.assertIn(value, self.sample.property_values.all())

    def test_post_persists_selected_unit(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": self.property.pk,
            "unit": self.unit.pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"),
            standard_deviation=Decimal("0.1337"),
        )
        self.assertEqual(value.unit, self.unit)

    def test_post_defaults_basis_component_from_property(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": self.property.pk,
            "unit": self.unit.pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"),
            standard_deviation=Decimal("0.1337"),
        )
        self.assertEqual(value.basis_component, self.default_basis)

    def test_post_persists_selected_basis_component(self):
        self.client.force_login(self.sample.owner)
        data = {
            "property": self.property.pk,
            "basis_component": self.selected_basis.pk,
            "unit": self.unit.pk,
            "average": 123.321,
            "standard_deviation": 0.1337,
        }
        self.client.post(
            reverse("sample-add-property-modal", kwargs={"pk": self.sample.pk}), data
        )
        value = MaterialPropertyValue.objects.get(
            average=Decimal("123.321"),
            standard_deviation=Decimal("0.1337"),
        )
        self.assertEqual(value.basis_component, self.selected_basis)


class SampleCreateDuplicateViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = "add_sample"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        substrate_category, _ = MaterialCategory.objects.get_or_create(
            name=get_sample_substrate_category_name()
        )
        cls.material = Material.objects.create(name="Test Material")
        cls.material.categories.add(substrate_category)
        cls.series = SampleSeries.objects.create(
            name="Test Series", material=cls.material
        )
        distribution = TemporalDistribution.objects.create(name="Test Distribution")
        timestep = Timestep.objects.create(
            name="Test Timestep 1", distribution=distribution
        )
        Timestep.objects.create(name="Test Timestep 2", distribution=distribution)
        cls.sample = Sample.objects.create(
            name="Test Sample",
            material=cls.material,
            series=cls.series,
            timestep=timestep,
        )
        cls.sample.owner.user_permissions.add(
            Permission.objects.get(codename="change_sample"),
            Permission.objects.get(codename="add_sample"),
            Permission.objects.get(codename="change_samplegroup"),
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-duplicate", kwargs={"pk": self.sample.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_200_ok_for_owner(self):
        self.client.force_login(self.sample.owner)
        response = self.client.get(
            reverse("sample-duplicate", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_form_contains_exactly_one_submit_button(self):
        self.client.force_login(self.sample.owner)
        response = self.client.get(
            reverse("sample-duplicate", kwargs={"pk": self.sample.pk})
        )
        self.assertContains(response, 'type="submit"', count=1, status_code=200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-duplicate", kwargs={"pk": self.sample.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_success_and_http_302_redirect_for_owner(self):
        self.client.force_login(self.sample.owner)
        data = {
            "name": "Test Sample Duplicate",
            "material": self.material.pk,
            "series": self.series.pk,
            "timestep": Timestep.objects.get(name="Test Timestep 2").pk,
        }
        response = self.client.post(
            reverse("sample-duplicate", kwargs={"pk": self.sample.pk}),
            data,
            follow=True,
        )
        duplicate = Sample.objects.get(name="Test Sample Duplicate")
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": duplicate.pk})
        )

    def test_newly_created_sample_has_user_as_owner(self):
        self.client.force_login(self.sample.owner)
        data = {
            "name": "Test Sample Duplicate",
            "material": self.material.pk,
            "series": self.series.pk,
            "timestep": Timestep.objects.get(name="Test Timestep 2").pk,
        }
        self.client.post(
            reverse("sample-duplicate", kwargs={"pk": self.sample.pk}), data
        )
        self.assertEqual(
            Sample.objects.get(name="Test Sample Duplicate").owner, self.sample.owner
        )

    def test_get_preselects_editable_groups_and_post_copies_them(self):
        group = SampleGroup.objects.create(name="Owned group", owner=self.sample.owner)
        self.sample.sample_groups.add(group)
        self.client.force_login(self.sample.owner)
        url = reverse("sample-duplicate", kwargs={"pk": self.sample.pk})

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            response.context["form"].initial["sample_groups"], [group]
        )

        data = {
            "name": "Test Sample Duplicate",
            "material": self.material.pk,
            "series": self.series.pk,
            "timestep": Timestep.objects.get(name="Test Timestep 2").pk,
            "sample_groups": [group.pk],
        }
        self.client.post(url, data)
        duplicate = Sample.objects.get(name="Test Sample Duplicate")
        self.assertCountEqual(duplicate.sample_groups.all(), [group])

    def _create_standalone_sample_with_non_substrate_material(self):
        material = Material.objects.create(name="Legacy Bioresource Material")
        return Sample.objects.create(
            name="Standalone Sample",
            material=material,
            standalone=True,
            owner=self.sample.owner,
        )

    def test_get_preselects_original_references_with_search_endpoint(self):
        sample = self._create_standalone_sample_with_non_substrate_material()
        self.client.force_login(sample.owner)
        response = self.client.get(
            reverse("sample-duplicate", kwargs={"pk": sample.pk})
        )
        self.assertContains(
            response,
            f'<option value="{sample.material.pk}" selected>'
            f"{sample.material.name}</option>",
            html=False,
        )
        self.assertContains(
            response,
            'data-autocomplete-url="'
            f'{reverse("sample-substrate-material-autocomplete")}"',
        )
        self.assertContains(response, f'href="{sample.get_absolute_url()}"')

    def test_post_unchanged_form_keeps_original_material(self):
        sample = self._create_standalone_sample_with_non_substrate_material()
        self.client.force_login(sample.owner)
        url = reverse("sample-duplicate", kwargs={"pk": sample.pk})
        form = self.client.get(url).context["form"]
        data = {
            name: value
            for name, value in ((field.html_name, field.value()) for field in form)
            if value not in (None, "", [], False)
        }
        response = self.client.post(url, data)
        duplicate = Sample.objects.get(name="Standalone Sample (copy)")
        self.assertRedirects(
            response, duplicate.get_absolute_url(), fetch_redirect_response=False
        )
        self.assertEqual(duplicate.material, sample.material)

    def test_post_without_material_shows_form_error(self):
        sample = self._create_standalone_sample_with_non_substrate_material()
        self.client.force_login(sample.owner)
        response = self.client.post(
            reverse("sample-duplicate", kwargs={"pk": sample.pk}),
            {"name": "No Material Copy", "standalone": "on"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("material", response.context["form"].errors)
        self.assertFalse(Sample.objects.filter(name="No Material Copy").exists())

    def test_post_copies_selected_sources(self):
        sample = self._create_standalone_sample_with_non_substrate_material()
        kept = Source.objects.create(title="Kept source", owner=sample.owner)
        dropped = Source.objects.create(title="Dropped source", owner=sample.owner)
        sample.sources.add(kept, dropped)
        self.client.force_login(sample.owner)
        self.client.post(
            reverse("sample-duplicate", kwargs={"pk": sample.pk}),
            {
                "name": "Sourced Copy",
                "material": sample.material.pk,
                "standalone": "on",
                "sources": [kept.pk],
            },
        )
        duplicate = Sample.objects.get(name="Sourced Copy")
        self.assertCountEqual(duplicate.sources.all(), [kept])

    def test_post_with_changed_date_precision_is_copied(self):
        sample = self._create_standalone_sample_with_non_substrate_material()
        self.client.force_login(sample.owner)
        self.client.post(
            reverse("sample-duplicate", kwargs={"pk": sample.pk}),
            {
                "name": "Dated Copy",
                "material": sample.material.pk,
                "standalone": "on",
                "datetime": "2024",
            },
        )
        duplicate = Sample.objects.get(name="Dated Copy")
        self.assertEqual(duplicate.datetime_precision, "year")

    def _create_published_sample(self):
        Material.objects.filter(pk=self.material.pk).update(
            publication_status="published"
        )
        SampleSeries.objects.filter(pk=self.series.pk).update(
            publication_status="published"
        )
        TemporalDistribution.objects.filter(name="Test Distribution").update(
            publication_status="published"
        )
        Timestep.objects.filter(distribution__name="Test Distribution").update(
            publication_status="published"
        )
        return Sample.objects.create(
            name="Published Sample",
            material=self.material,
            series=self.series,
            timestep=Timestep.objects.get(name="Test Timestep 1"),
            owner=self.owner,
            publication_status="published",
        )

    def test_member_with_add_permission_can_duplicate_published_sample(self):
        published = self._create_published_sample()
        self.client.force_login(self.member)
        url = reverse("sample-duplicate", kwargs={"pk": published.pk})
        self.assertEqual(self.client.get(url).status_code, 200)
        data = {
            "name": "Own Version Of Sample",
            "material": self.material.pk,
            "series": self.series.pk,
            "timestep": Timestep.objects.get(name="Test Timestep 2").pk,
        }
        response = self.client.post(url, data)
        duplicate = Sample.objects.get(name="Own Version Of Sample")
        self.assertEqual(duplicate.owner, self.member)
        self.assertEqual(duplicate.publication_status, "private")
        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": duplicate.pk}),
            fetch_redirect_response=False,
        )
        published.refresh_from_db()
        self.assertEqual(published.name, "Published Sample")

    def test_duplicate_form_for_published_sample_does_not_claim_to_edit_it(self):
        published = self._create_published_sample()
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-duplicate", kwargs={"pk": published.pk})
        )
        self.assertContains(response, "Duplicate sample")
        self.assertContains(response, "Save private copy")
        self.assertContains(response, "creates a new private copy")
        self.assertNotContains(response, "Only a title is required")
        self.assertNotContains(response, "Save published changes")
        self.assertNotContains(response, "Saving updates the published")
        self.assertNotContains(response, "Update sample")

    def test_outsider_without_add_permission_cannot_duplicate_published_sample(self):
        published = self._create_published_sample()
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("sample-duplicate", kwargs={"pk": published.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_member_cannot_duplicate_archived_sample(self):
        archived = self._create_published_sample()
        archived.publication_status = "archived"
        archived.save()
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-duplicate", kwargs={"pk": archived.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_published_sample_detail_offers_duplicate_link_to_member(self):
        published = self._create_published_sample()
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": published.pk}) + "?experience=v2"
        )
        self.assertContains(
            response, reverse("sample-duplicate", kwargs={"pk": published.pk})
        )


# ----------- Composition CRUD -----------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class CompositionCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    modal_detail_view = True
    modal_create_view = True
    public_list_view = False
    private_list_view = False

    model = Composition

    view_explorer_name = "materials-explorer"
    view_create_name = "composition-create"
    view_modal_create_name = "composition-create-modal"
    view_detail_name = "composition-detail"
    view_modal_detail_name = "composition-detail-modal"
    view_update_name = "composition-update"
    view_delete_name = "composition-delete-modal"

    create_object_data = {"name": "Test Composition"}
    update_object_data = {"name": "Updated Test Composition"}

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.m2m_objects = cls.create_m2m_objects()
        # Compositions are owned children: every write on them is authorized
        # through edit access on the parent sample, so all actors that
        # legitimately mutate compositions need the parent change capability.
        change_sample = Permission.objects.get(codename="change_sample")
        cls.owner_user.user_permissions.add(change_sample)
        cls.staff_user.user_permissions.add(change_sample)
        cls.user_with_add_perm.user_permissions.add(change_sample)
        # The add-only actor also needs at least one editable parent for the
        # create form to be reachable at all.
        cls.add_perm_sample = Sample.objects.create(
            owner=cls.user_with_add_perm,
            name="Add perm actor's own sample",
            material=cls.related_objects["unpublished_sample"].material,
            standalone=True,
        )

    @classmethod
    def create_related_objects(cls):
        material = Material.objects.create(name="Test Material")
        published_sample = Sample.objects.create(
            owner=cls.owner_user,
            name="Published Test Sample",
            material=material,
            publication_status="published",
        )
        unpublished_sample = Sample.objects.create(
            owner=cls.owner_user,
            name="Private Test Sample",
            material=material,
        )
        group = MaterialComponentGroup.objects.create(
            name="Test Group", publication_status="published"
        )
        return {
            "published_sample": published_sample,
            "unpublished_sample": unpublished_sample,
            "group": group,
        }

    @classmethod
    def create_published_object(cls):
        data = cls.create_object_data.copy()
        data["publication_status"] = "published"
        data.update(
            {
                "sample": cls.related_objects["published_sample"],
                "group": cls.related_objects["group"],
            }
        )
        return cls.model.objects.create(owner=cls.owner_user, **data)

    @classmethod
    def create_unpublished_object(cls):
        data = cls.create_object_data.copy()
        data["publication_status"] = "private"
        data.update(
            {
                "sample": cls.related_objects["unpublished_sample"],
                "group": cls.related_objects["group"],
            }
        )
        return cls.model.objects.create(owner=cls.owner_user, **data)

    @classmethod
    def create_m2m_objects(cls):
        component_1 = MaterialComponent.objects.create(
            name="Test Component 1", publication_status="published"
        )
        component_2 = MaterialComponent.objects.create(
            name="Test Component 2", publication_status="published"
        )
        return {"components": {"component_1": component_1, "component_2": component_2}}

    def related_objects_post_data(self):
        return {
            "name": "Updated Test Composition",
            "sample": self.related_objects["unpublished_sample"].pk,
            "group": self.related_objects["group"].pk,
            "fractions_of": self.m2m_objects["components"]["component_1"].pk,
        }

    def _assert_create_for_owned_sample(self, url):
        sample = Sample.objects.create(
            owner=self.user_with_add_perm,
            name=f"Owned sample for {url}",
            material=self.related_objects["unpublished_sample"].material,
            standalone=True,
        )
        data = self.create_object_data.copy()
        data.update(self.related_objects_post_data())
        data["sample"] = sample.pk
        initial_count = self.model.objects.count()
        self.client.force_login(self.user_with_add_perm)

        response = self.client.post(url, data)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.model.objects.count(), initial_count + 1)
        new_object = self.model.objects.latest("pk")
        self.assertEqual(new_object.owner, self.user_with_add_perm)
        self.assertEqual(new_object.sample, sample)

    def test_create_view_post_as_authenticated_with_permission(self):
        self._assert_create_for_owned_sample(self.get_create_url())

    def test_modal_create_view_post_as_authenticated_with_permission(self):
        self._assert_create_for_owned_sample(self.get_modal_create_url())

    def test_create_view_rejects_sample_user_cannot_manage(self):
        self.client.force_login(self.user_with_add_perm)
        data = self.create_object_data.copy()
        data.update(self.related_objects_post_data())
        initial_count = self.model.objects.count()

        response = self.client.post(self.get_create_url(), data)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("sample", "invalid_choice"))
        self.assertEqual(self.model.objects.count(), initial_count)

    def test_update_view_redirects_to_next_url(self):
        self.client.force_login(self.owner_user)
        sample = self.related_objects["unpublished_sample"]
        next_url = f"{reverse('sample-detail', kwargs={'pk': sample.pk})}?mode=edit"

        response = self.client.post(
            f"{self.get_update_url(self.unpublished_object.pk)}?next={next_url}",
            self.related_objects_post_data(),
        )

        self.assertRedirects(response, next_url)

    def test_update_view_reparents_composition_for_editor_with_grants(self):
        """Reparenting an owned child re-checks both parents: an editor with
        grants on the source and target samples may move a composition."""
        editor = User.objects.create_user(username="composition-reparent-editor")
        editor.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="materials",
                codename__in=("change_sample", "change_composition"),
            )
        )
        editor.groups.clear()
        source = self.related_objects["unpublished_sample"]
        target = Sample.objects.create(
            owner=self.owner_user,
            name="Reparent target sample",
            material=source.material,
            standalone=True,
        )
        source.add_editor(editor, granted_by=self.owner_user)
        target.add_editor(editor, granted_by=self.owner_user)
        self.client.force_login(editor)

        data = self.related_objects_post_data()
        data["sample"] = target.pk
        response = self.client.post(
            self.get_update_url(self.unpublished_object.pk), data
        )

        self.assertEqual(response.status_code, 302)
        self.unpublished_object.refresh_from_db()
        self.assertEqual(self.unpublished_object.sample, target)

    def test_update_view_denies_reparent_to_ungranted_sample(self):
        editor = User.objects.create_user(username="composition-reparent-denied-editor")
        editor.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="materials",
                codename__in=("change_sample", "change_composition"),
            )
        )
        editor.groups.clear()
        source = self.related_objects["unpublished_sample"]
        target = Sample.objects.create(
            owner=self.owner_user,
            name="Ungranted reparent target sample",
            material=source.material,
            standalone=True,
        )
        source.add_editor(editor, granted_by=self.owner_user)
        self.client.force_login(editor)

        data = self.related_objects_post_data()
        data["sample"] = target.pk
        response = self.client.post(
            self.get_update_url(self.unpublished_object.pk), data
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("sample", "invalid_choice"))
        self.unpublished_object.refresh_from_db()
        self.assertEqual(self.unpublished_object.sample, source)

    def test_delete_view_redirects_to_next_url(self):
        self.client.force_login(self.owner_user)
        sample = self.related_objects["unpublished_sample"]
        next_url = f"{reverse('sample-detail', kwargs={'pk': sample.pk})}?mode=edit"

        response = self.client.post(
            f"{self.get_delete_url(self.unpublished_object.pk)}?next={next_url}"
        )

        self.assertRedirects(response, next_url)

    def test_update_view_ignores_external_next_url(self):
        self.client.force_login(self.owner_user)
        sample = self.related_objects["unpublished_sample"]

        response = self.client.post(
            f"{self.get_update_url(self.unpublished_object.pk)}?next=https://evil.example/",
            self.related_objects_post_data(),
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": sample.pk}),
        )

    def test_delete_view_ignores_external_next_url(self):
        self.client.force_login(self.owner_user)
        sample = self.related_objects["unpublished_sample"]

        response = self.client.post(
            f"{self.get_delete_url(self.unpublished_object.pk)}?next=https://evil.example/"
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": sample.pk}),
        )

    def test_modal_create_view_rejects_sample_user_cannot_manage(self):
        self.client.force_login(self.user_with_add_perm)
        data = self.create_object_data.copy()
        data.update(self.related_objects_post_data())
        initial_count = self.model.objects.count()

        response = self.client.post(self.get_modal_create_url(), data)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("sample", "invalid_choice"))
        self.assertEqual(self.model.objects.count(), initial_count)

    def test_update_view_rejects_new_sample_user_cannot_manage(self):
        target_sample = Sample.objects.create(
            owner=self.user_with_add_perm,
            name="Unauthorized update target",
            material=self.related_objects["unpublished_sample"].material,
            standalone=True,
        )
        data = self.related_objects_post_data()
        data["sample"] = target_sample.pk
        self.client.force_login(self.owner_user)

        response = self.client.post(
            self.get_update_url(self.unpublished_object.pk),
            data,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("sample", "invalid_choice"))
        self.unpublished_object.refresh_from_db()
        self.assertEqual(
            self.unpublished_object.sample,
            self.related_objects["unpublished_sample"],
        )

    def get_update_success_url(self, pk=None):
        return reverse(
            "sample-detail",
            kwargs={"pk": self.related_objects["unpublished_sample"].pk},
        )

    def get_delete_success_url(self, publication_status=None):
        if publication_status == "private":
            return reverse(
                "sample-detail",
                kwargs={"pk": self.related_objects["unpublished_sample"].pk},
            )
        return reverse(
            "sample-detail", kwargs={"pk": self.related_objects["published_sample"].pk}
        )

    def test_detail_view_published_as_anonymous(self):
        url = self.get_detail_url(self.published_object.pk)
        response = self.client.get(url, follow=True)
        redirect_url = reverse(
            "sample-detail", kwargs={"pk": self.published_object.sample.pk}
        )
        self.assertRedirects(response, redirect_url)

    def test_detail_view_published_as_authenticated_owner(self):
        self.client.force_login(self.owner_user)
        url = self.get_detail_url(self.published_object.pk)
        response = self.client.get(url, follow=True)
        redirect_url = reverse(
            "sample-detail", kwargs={"pk": self.published_object.sample.pk}
        )
        self.assertRedirects(response, redirect_url)

    def test_detail_view_published_as_authenticated_non_owner(self):
        self.client.force_login(self.non_owner_user)
        url = self.get_detail_url(self.published_object.pk)
        response = self.client.get(url, follow=True)
        redirect_url = reverse(
            "sample-detail", kwargs={"pk": self.published_object.sample.pk}
        )
        self.assertRedirects(response, redirect_url)

    def test_detail_view_unpublished_as_owner(self):
        self.client.force_login(self.owner_user)
        url = self.get_detail_url(self.unpublished_object.pk)
        response = self.client.get(url, follow=True)
        redirect_url = reverse(
            "sample-detail", kwargs={"pk": self.unpublished_object.sample.pk}
        )
        self.assertRedirects(response, redirect_url)

    def test_detail_view_unpublished_as_non_owner(self):
        self.client.force_login(self.non_owner_user)
        url = self.get_detail_url(self.unpublished_object.pk)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, self.permission_denied_message, status_code=403)

    def test_detail_view_unpublished_as_anonymous(self):
        url = self.get_detail_url(self.unpublished_object.pk)
        response = self.client.get(url)
        redirect_url = reverse(
            "composition-detail", kwargs={"pk": self.unpublished_object.pk}
        )
        self.assertRedirects(response, f"{reverse('auth_login')}?next={redirect_url}")

    def test_detail_view_nonexistent_object(self):
        url = self.get_detail_url(pk=9999)  # Assuming this PK does not exist
        response = self.client.get(url)
        self.assertEqual(response.status_code, 404)


# ----------- Composition utilities ------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class AddSeasonalVariationViewTestCase(ViewWithPermissionsTestCase):
    """The seasonal-variation attach view governs the actual SampleSeries
    mutation and the created timestep samples, not the composition that
    merely addresses the series."""

    member_permissions = ("change_sampleseries", "add_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(owner=cls.member, name="Test Material")
        group = MaterialComponentGroup.objects.create(
            owner=cls.member, name="Test Group"
        )
        cls.series = SampleSeries.objects.create(
            owner=cls.member, name="Test Series", material=material
        )
        sample = Sample.objects.get(
            series=cls.series, timestep=Timestep.objects.default()
        )
        cls.composition = Composition.objects.create(
            owner=cls.member,
            sample=sample,
            group=group,
            fractions_of=MaterialComponent.objects.default(),
        )
        cls.distribution = TemporalDistribution.objects.create(
            owner=cls.member,
            name="Seasonal",
            publication_status="published",
        )
        cls.timestep_1 = Timestep.objects.create(
            owner=cls.member, name="Spring", distribution=cls.distribution
        )
        cls.timestep_2 = Timestep.objects.create(
            owner=cls.member, name="Autumn", distribution=cls.distribution
        )

    def get_url(self):
        return reverse("add_seasonal_variation", kwargs={"pk": self.composition.pk})

    def post_data(self, distribution=None):
        return {"temporal_distribution": (distribution or self.distribution).pk}

    def test_post_anonymous_redirects_to_login(self):
        url = self.get_url()
        response = self.client.post(url, self.post_data())
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")
        self.assertNotIn(self.distribution, self.series.temporal_distributions.all())

    def test_post_denied_for_outsider_and_creates_nothing(self):
        self.client.force_login(self.outsider)
        sample_count = self.series.samples.count()

        response = self.client.post(self.get_url(), self.post_data())

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.distribution, self.series.temporal_distributions.all())
        self.assertEqual(self.series.samples.count(), sample_count)

    def test_post_denied_for_sample_editor_without_series_access(self):
        """Edit access on the addressed sample must not mutate the
        independently governed series: denied, no rows."""
        sample_editor = User.objects.create(username="sample-only-editor")
        sample_editor.user_permissions.add(
            Permission.objects.get(codename="change_sample"),
            Permission.objects.get(codename="add_sample"),
        )
        self.composition.sample.add_editor(sample_editor, granted_by=self.member)
        sample_count = self.series.samples.count()
        self.client.force_login(sample_editor)

        response = self.client.post(self.get_url(), self.post_data())

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.distribution, self.series.temporal_distributions.all())
        self.assertEqual(self.series.samples.count(), sample_count)

    def test_post_denied_for_frozen_series(self):
        """A published series is immutable — even for its owner."""
        self.series.publication_status = "published"
        self.series.save(update_fields=["publication_status"])
        sample_count = self.series.samples.count()
        self.client.force_login(self.member)

        response = self.client.post(self.get_url(), self.post_data())

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(self.distribution, self.series.temporal_distributions.all())
        self.assertEqual(self.series.samples.count(), sample_count)

    def test_post_denied_for_foreign_private_distribution(self):
        """A forged reference to an unreadable private distribution is
        re-decided inside the locked write boundary and denied."""
        foreign_distribution = TemporalDistribution.objects.create(
            owner=self.owner,
            name="Foreign Private Distribution",
            publication_status="private",
        )
        sample_count = self.series.samples.count()
        self.client.force_login(self.member)

        response = self.client.post(
            self.get_url(), self.post_data(distribution=foreign_distribution)
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.context["form"].has_error(
                "temporal_distribution", "invalid_choice"
            )
        )
        self.assertNotIn(foreign_distribution, self.series.temporal_distributions.all())
        self.assertEqual(self.series.samples.count(), sample_count)

    def test_post_authorized_creates_samples_and_audit(self):
        self.client.force_login(self.member)
        series_revision = self.series.content_revision

        response = self.client.post(self.get_url(), self.post_data())

        self.assertRedirects(response, self.composition.get_absolute_url())
        self.assertIn(self.distribution, self.series.temporal_distributions.all())
        for timestep in (self.timestep_1, self.timestep_2):
            sample = Sample.objects.get(series=self.series, timestep=timestep)
            self.assertEqual(sample.owner, self.member)
        self.series.refresh_from_db()
        self.assertEqual(self.series.content_revision, series_revision + 1)
        content_type = ContentType.objects.get_for_model(SampleSeries)
        self.assertTrue(
            ReviewAction.objects.filter(
                content_type=content_type,
                object_id=self.series.pk,
                action=ReviewAction.ACTION_EDITED,
                user=self.member,
            ).exists()
        )


class RemoveSeasonalVariationViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("change_sampleseries", "delete_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(owner=cls.member, name="Test Material")
        group = MaterialComponentGroup.objects.create(
            owner=cls.member, name="Test Group"
        )
        series = SampleSeries.objects.create(
            owner=cls.member, name="Test Series", material=material
        )
        sample = Sample.objects.get(series=series, timestep=Timestep.objects.default())
        cls.composition = Composition.objects.create(
            owner=cls.member,
            sample=sample,
            group=group,
            fractions_of=MaterialComponent.objects.default(),
        )
        cls.distribution = TemporalDistribution.objects.create(
            owner=cls.member, name="Seasons & <months>"
        )
        Timestep.objects.create(
            owner=cls.member, name="Winter", distribution=cls.distribution
        )
        cls.composition.add_temporal_distribution(cls.distribution)

    def get_url(self):
        return reverse(
            "remove_seasonal_variation",
            kwargs={
                "pk": self.composition.pk,
                "distribution_pk": self.distribution.pk,
            },
        )

    def test_confirmation_identifies_distribution_and_offers_cancel(self):
        self.client.force_login(self.member)

        response = self.client.get(self.get_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f"Remove “{escape(self.distribution.name)}” from this composition?",
        )
        self.assertNotContains(response, f"Delete “{escape(str(self.composition))}”?")
        self.assertContains(
            response,
            '<button type="submit" class="btn btn-danger">Remove</button>',
            html=True,
        )
        self.assertContains(
            response,
            '<button type="button" class="btn btn-secondary" '
            'data-bs-dismiss="modal">Cancel</button>',
            html=True,
        )

    def test_get_http_404_for_unknown_distribution(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "remove_seasonal_variation",
                kwargs={"pk": self.composition.pk, "distribution_pk": 9999},
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_get_http_404_for_distribution_not_used_by_the_composition(self):
        unrelated = TemporalDistribution.objects.create(
            owner=self.member, name="Unrelated distribution"
        )
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "remove_seasonal_variation",
                kwargs={
                    "pk": self.composition.pk,
                    "distribution_pk": unrelated.pk,
                },
            )
        )

        self.assertEqual(response.status_code, 404)

    def test_post_removes_only_the_selected_distribution(self):
        self.client.force_login(self.member)

        response = self.client.post(self.get_url())

        self.assertRedirects(response, self.composition.get_absolute_url())
        self.assertNotIn(
            self.distribution,
            self.composition.sample.series.temporal_distributions.all(),
        )
        self.assertTrue(Composition.objects.filter(pk=self.composition.pk).exists())

    def test_post_anonymous_redirects_to_login(self):
        url = self.get_url()

        response = self.client.post(url)

        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")
        self.assertIn(
            self.distribution,
            self.composition.sample.series.temporal_distributions.all(),
        )

    def test_post_denied_for_outsider_and_preserves_rows(self):
        """A user without edit access deletes nothing and unlinks nothing."""
        self.client.force_login(self.outsider)
        series = self.composition.sample.series
        sample_count = series.samples.count()

        response = self.client.post(self.get_url())

        self.assertEqual(response.status_code, 403)
        self.assertEqual(series.samples.count(), sample_count)
        self.assertIn(self.distribution, series.temporal_distributions.all())

    def test_post_denied_for_series_editor_without_delete_sample(self):
        """Edit access on the series alone cannot delete timestep samples."""
        series = self.composition.sample.series
        editor = User.objects.create(username="series-editor")
        editor.user_permissions.add(
            Permission.objects.get(codename="change_sampleseries")
        )
        series.add_editor(editor, granted_by=self.member)
        sample_count = series.samples.count()
        self.client.force_login(editor)

        response = self.client.post(self.get_url())

        self.assertEqual(response.status_code, 403)
        self.assertEqual(series.samples.count(), sample_count)
        self.assertIn(self.distribution, series.temporal_distributions.all())


class SeasonalVariationStandaloneSampleTestCase(ViewWithPermissionsTestCase):
    """Standalone samples have no series; the seasonal routes must 404."""

    member_permissions = "change_composition"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(owner=cls.member, name="Test Material")
        group = MaterialComponentGroup.objects.create(
            owner=cls.member, name="Test Group"
        )
        sample = Sample.objects.create(
            owner=cls.member,
            name="Standalone sample",
            material=material,
            standalone=True,
        )
        cls.composition = Composition.objects.create(
            owner=cls.member,
            sample=sample,
            group=group,
            fractions_of=MaterialComponent.objects.default(),
        )

    def test_add_seasonal_variation_returns_404(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("add_seasonal_variation", kwargs={"pk": self.composition.pk})
        )

        self.assertEqual(response.status_code, 404)

    def test_remove_seasonal_variation_returns_404(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "remove_seasonal_variation",
                kwargs={"pk": self.composition.pk, "distribution_pk": 1},
            )
        )

        self.assertEqual(response.status_code, 404)


class ComponentOrderUpViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("change_composition", "change_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(name="Test Material")
        cls.component_group = MaterialComponentGroup.objects.create(
            owner=cls.member, name="Test Group"
        )
        cls.series = SampleSeries.objects.create(
            owner=cls.member, name="Test Series", material=material
        )
        MaterialComponent.objects.create(name="Test Component")
        cls.default_component = MaterialComponent.objects.default()
        cls.sample = Sample.objects.get(
            series=cls.series, timestep=Timestep.objects.default()
        )

    def setUp(self):
        self.composition = Composition.objects.create(
            owner=self.member,
            sample=self.sample,
            group=self.component_group,
            fractions_of=self.default_component,
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("composition-order-up", kwargs={"pk": self.composition.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("composition-order-up", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_success_and_http_302_redirect_for_owner(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("composition-order-up", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertTemplateUsed("sample-detail.html")

    def test_get_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.get(
            f"{reverse('composition-order-up', kwargs={'pk': self.composition.pk})}?next={next_url}"
        )

        self.assertRedirects(response, next_url)

    def test_get_ignores_external_next_url(self):
        self.client.force_login(self.member)

        response = self.client.get(
            f"{reverse('composition-order-up', kwargs={'pk': self.composition.pk})}?next=https://evil.example/"
        )

        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

    def test_get_success_and_http_302_redirect_for_owner_with_derived_displays(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("composition-order-up", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertTemplateUsed("sample-detail.html")

    def test_get_success_and_http_302_redirect_for_owner_with_derived_composition_reorder_actions(
        self,
    ):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("composition-order-up", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertTemplateUsed("sample-detail.html")

    def test_get_success_and_http_302_redirect_for_owner_with_updated_dm_basis_expectations(
        self,
    ):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("composition-order-up", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertTemplateUsed("sample-detail.html")


class ComponentOrderDownViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("change_composition", "change_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(owner=cls.member, name="Test Material")
        cls.component_group = MaterialComponentGroup.objects.create(
            owner=cls.member, name="Test Group"
        )
        cls.series = SampleSeries.objects.create(
            owner=cls.member, name="Test Series", material=material
        )
        cls.default_component = MaterialComponent.objects.default()
        cls.sample = Sample.objects.get(
            series=cls.series, timestep=Timestep.objects.default()
        )
        cls.composition = Composition.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.component_group,
            fractions_of=cls.default_component,
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.member, name="Test Component"
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("composition-order-down", kwargs={"pk": self.composition.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("composition-order-down", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_success_and_http_302_redirect_for_owner(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("composition-order-down", kwargs={"pk": self.composition.pk})
        )
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertTemplateUsed("sample-detail.html")

    def test_get_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.get(
            f"{reverse('composition-order-down', kwargs={'pk': self.composition.pk})}?next={next_url}"
        )

        self.assertRedirects(response, next_url)

    def test_get_ignores_external_next_url(self):
        self.client.force_login(self.member)

        response = self.client.get(
            f"{reverse('composition-order-down', kwargs={'pk': self.composition.pk})}?next=https://evil.example/"
        )

        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )


class DerivedCompositionOrderViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("change_composition", "change_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.material = Material.objects.create(owner=cls.member, name="Test Material")
        cls.sample = Sample.objects.create(
            owner=cls.member,
            name="Sample With Derived Groups",
            material=cls.material,
            publication_status="private",
        )
        cls.sample.compositions.all().delete()

        cls.unit_percent = Unit.objects.filter(name="%").first()
        if cls.unit_percent is None:
            cls.unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=cls.member
            )
        elif not cls.unit_percent.symbol:
            cls.unit_percent.symbol = "percent"
            cls.unit_percent.save(update_fields=["symbol"])

        cls.chemical_group = MaterialComponentGroup.objects.create(
            owner=cls.member,
            name="Chemical Elements",
            publication_status="published",
        )
        cls.organic_group = MaterialComponentGroup.objects.create(
            owner=cls.member,
            name="Organic/Inorganic",
            publication_status="published",
        )
        cls.carbon = MaterialComponent.objects.create(
            owner=cls.member,
            name="Carbon",
            publication_status="published",
        )
        cls.nitrogen = MaterialComponent.objects.create(
            owner=cls.member,
            name="Nitrogen",
            publication_status="published",
        )
        cls.organic = MaterialComponent.objects.create(
            owner=cls.member,
            name="Organic matter",
            publication_status="published",
        )
        cls.ash = MaterialComponent.objects.create(
            owner=cls.member,
            name="Total Ash",
            publication_status="published",
        )

        ComponentMeasurement.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.chemical_group,
            component=cls.carbon,
            unit=cls.unit_percent,
            average=Decimal("70"),
        )
        ComponentMeasurement.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.chemical_group,
            component=cls.nitrogen,
            unit=cls.unit_percent,
            average=Decimal("30"),
        )
        ComponentMeasurement.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.organic_group,
            component=cls.organic,
            unit=cls.unit_percent,
            average=Decimal("80"),
        )
        ComponentMeasurement.objects.create(
            owner=cls.member,
            sample=cls.sample,
            group=cls.organic_group,
            component=cls.ash,
            unit=cls.unit_percent,
            average=Decimal("20"),
        )

    def test_sample_detail_shows_reorder_links_for_derived_compositions(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}),
            {"mode": "edit"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse(
                "derived-composition-order-down",
                kwargs={"sample_pk": self.sample.pk, "group_pk": self.organic_group.pk},
            ),
        )
        self.assertContains(
            response,
            reverse(
                "derived-composition-order-up",
                kwargs={"sample_pk": self.sample.pk, "group_pk": self.organic_group.pk},
            ),
        )

    def test_order_down_creates_settings_and_moves_derived_group_left(self):
        self.client.force_login(self.member)

        initial_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        initial_content = initial_response.content.decode()
        self.assertLess(
            initial_content.index(f'id="group-{self.chemical_group.pk}"'),
            initial_content.index(f'id="group-{self.organic_group.pk}"'),
        )

        response = self.client.get(
            reverse(
                "derived-composition-order-down",
                kwargs={"sample_pk": self.sample.pk, "group_pk": self.organic_group.pk},
            )
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.sample.compositions.count(), 2)

        reordered_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        reordered_content = reordered_response.content.decode()
        self.assertLess(
            reordered_content.index(f'id="group-{self.organic_group.pk}"'),
            reordered_content.index(f'id="group-{self.chemical_group.pk}"'),
        )

    def test_order_down_creates_settings_with_measured_basis(self):
        dry_matter = MaterialComponent.objects.create(
            owner=self.member,
            name="Dry Matter",
            publication_status="published",
        )
        volatile_solids = MaterialComponent.objects.create(
            owner=self.member,
            name="Volatile Solids",
            publication_status="published",
        )
        self.sample.component_measurements.filter(group=self.chemical_group).update(
            basis_component=dry_matter
        )
        organic_measurements = self.sample.component_measurements.filter(
            group=self.organic_group
        ).order_by("id")
        organic_measurements.filter(pk=organic_measurements[0].pk).update(
            basis_component=dry_matter
        )
        organic_measurements.filter(pk=organic_measurements[1].pk).update(
            basis_component=volatile_solids
        )
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "derived-composition-order-down",
                kwargs={"sample_pk": self.sample.pk, "group_pk": self.organic_group.pk},
            )
        )

        self.assertEqual(response.status_code, 302)
        settings_by_group = {
            composition.group_id: composition.fractions_of
            for composition in self.sample.compositions.all()
        }
        self.assertEqual(settings_by_group[self.chemical_group.pk], dry_matter)
        self.assertEqual(
            settings_by_group[self.organic_group.pk],
            MaterialComponent.objects.default(),
        )

        detail_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        self.assertNotContains(
            detail_response,
            "The configured composition basis differs from the measurement basis.",
        )

    def test_order_down_basis_inference_ignores_excluded_measurements(self):
        dry_matter = MaterialComponent.objects.create(
            owner=self.member,
            name="Dry Matter",
            publication_status="published",
        )
        fresh_matter = MaterialComponent.objects.create(
            owner=self.member,
            name="Fresh Matter",
            publication_status="published",
        )
        organic_measurements = self.sample.component_measurements.filter(
            group=self.organic_group
        ).order_by("id")
        organic_measurements.filter(pk=organic_measurements[0].pk).update(
            basis_component=dry_matter
        )
        organic_measurements.filter(pk=organic_measurements[1].pk).update(
            basis_component=fresh_matter,
            excluded_from_normalization=True,
        )
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "derived-composition-order-down",
                kwargs={"sample_pk": self.sample.pk, "group_pk": self.organic_group.pk},
            )
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.sample.compositions.get(group=self.organic_group).fractions_of,
            dry_matter,
        )

    def test_order_down_creates_settings_when_all_group_measurements_are_excluded(self):
        self.sample.component_measurements.filter(group=self.organic_group).update(
            excluded_from_normalization=True
        )
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "derived-composition-order-down",
                kwargs={"sample_pk": self.sample.pk, "group_pk": self.organic_group.pk},
            )
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.sample.compositions.get(group=self.organic_group).fractions_of,
            MaterialComponent.objects.default(),
        )

    def test_order_down_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )

        response = self.client.get(
            reverse(
                "derived-composition-order-down",
                kwargs={
                    "sample_pk": self.sample.pk,
                    "group_pk": self.organic_group.pk,
                },
            )
            + f"?next={next_url}"
        )

        self.assertRedirects(response, next_url)

    def test_order_down_ignores_external_next_url(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "derived-composition-order-down",
                kwargs={
                    "sample_pk": self.sample.pk,
                    "group_pk": self.organic_group.pk,
                },
            )
            + "?next=https://evil.example/"
        )

        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )


# ----------- Materials/Components/Groups Relations --------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class AddCompositionViewTestCase(ViewWithPermissionsTestCase):
    """Manifest-provisioned access to the series composition attach view.

    The member holds only the ``registered`` role: ``add_composition`` is
    deliberately absent from the role manifest because Composition is an
    owned child of Sample, so the object-level create decision on each
    sample is the sole gate.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        call_command("sync_roles", "--apply", stdout=StringIO(), stderr=StringIO())
        cls.member.groups.add(Group.objects.get(name="registered"))
        material = Material.objects.create(name="Test Material")
        cls.component_group = MaterialComponentGroup.objects.create(
            name="Test Group", publication_status="published"
        )
        # The shared default component is private ownerless data; only a
        # readable reference may be submitted.
        cls.default_component = MaterialComponent.objects.default()
        cls.default_component.publication_status = "published"
        cls.default_component.save(update_fields=["publication_status"])
        cls.series = SampleSeries.objects.create(
            owner=cls.member, name="Test Series", material=material
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_http_200_ok_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_form_contains_exactly_one_submit_button(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        )
        self.assertContains(response, 'type="submit"', count=1, status_code=200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_post_success_and_http_302_redirect_for_members(self):
        self.client.force_login(self.member)
        data = {
            "group": self.component_group.pk,
            "fractions_of": self.default_component.pk,
        }
        response = self.client.post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk}), data
        )
        self.assertRedirects(
            response, reverse("sampleseries-detail", kwargs={"pk": self.series.pk})
        )

    def test_post_adds_group_and_weight_shares_to_sample_series(self):
        self.client.force_login(self.member)
        data = {
            "group": self.component_group.pk,
            "fractions_of": self.default_component.pk,
        }
        self.client.post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk}), data
        )
        for sample in self.series.samples.all():
            Composition.objects.get(sample=sample, group=self.component_group)

    def test_post_denied_when_a_series_sample_is_not_editable(self):
        """One non-editable sample in the series fails the whole write."""
        foreign_sample = Sample.objects.create(
            owner=self.owner,
            name="Foreign sample",
            series=self.series,
            material=self.series.material,
        )
        self.client.force_login(self.member)
        data = {
            "group": self.component_group.pk,
            "fractions_of": self.default_component.pk,
        }

        response = self.client.post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk}),
            data,
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            Composition.objects.filter(
                group=self.component_group, sample__series=self.series
            ).exists()
        )
        self.assertFalse(
            Composition.objects.filter(
                group=self.component_group, sample=foreign_sample
            ).exists()
        )

    def test_get_does_not_list_foreign_private_groups(self):
        """Unreadable private groups must not leak their name as a choice."""
        MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Foreign Private Group",
            publication_status="private",
        )
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Foreign Private Group")

    def test_post_rejects_foreign_private_group(self):
        """A submitted foreign private group is not a valid form choice."""
        foreign_group = MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Foreign Private Group",
            publication_status="private",
        )
        self.client.force_login(self.member)
        response = self.client.post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk}),
            {
                "group": foreign_group.pk,
                "fractions_of": self.default_component.pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("group", response.context["form"].errors)
        self.assertFalse(
            Composition.objects.filter(
                group=foreign_group, sample__series=self.series
            ).exists()
        )

    def test_write_boundary_revalidates_reference_read_access(self):
        """References are re-decided inside the locked write transaction so a
        stale or forged cleaned_data can never link an unreadable record."""
        foreign_group = MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Foreign Private Group",
            publication_status="private",
        )
        request = RequestFactory().post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk})
        )
        request.user = self.member
        view = AddCompositionView()
        view.request = request
        view.kwargs = {"pk": self.series.pk}
        view.object = self.series
        form = AddCompositionModalForm(instance=self.series)
        form.cleaned_data = {
            "group": foreign_group,
            "fractions_of": self.default_component,
        }

        with self.assertRaises(PermissionDenied):
            view.form_valid(form)
        self.assertFalse(
            Composition.objects.filter(
                group=foreign_group, sample__series=self.series
            ).exists()
        )

    def test_post_denied_for_staff_without_object_access(self):
        """The Django staff flag alone grants no write access."""
        bare_staff = User.objects.create_user(username="bare-staff", is_staff=True)
        self.client.force_login(bare_staff)
        response = self.client.post(
            reverse("sampleseries-add-composition", kwargs={"pk": self.series.pk}),
            {
                "group": self.component_group.pk,
                "fractions_of": self.default_component.pk,
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            Composition.objects.filter(
                group=self.component_group, sample__series=self.series
            ).exists()
        )


class SampleAddCompositionViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = ("add_composition", "change_sample")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        material = Material.objects.create(name="Test Material for Sample Composition")
        cls.component_group = MaterialComponentGroup.objects.create(
            name="Test Group for Sample Composition",
            publication_status="published",
        )
        # The posted ``fractions_of`` reference must be readable by the
        # member; the shared default component is private ownerless data.
        cls.default_component = MaterialComponent.objects.default()
        cls.default_component.publication_status = "published"
        cls.default_component.save(update_fields=["publication_status"])
        series = SampleSeries.objects.create(
            owner=cls.member, name="Test Series", material=material
        )
        cls.sample = Sample.objects.create(
            owner=cls.member, series=series, material=material
        )
        cls.other_users_sample = Sample.objects.create(
            owner=cls.owner,
            name="Other user's sample",
            standalone=True,
            material=material,
        )

    def test_get_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        response = self.client.get(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_get_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_http_200_ok_for_members(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_get_does_not_crash_when_get_sample_called_multiple_times(self):
        # Regression test for #102: get_sample() was non-idempotent and returned
        # None on the second call (from get_initial()), causing the form to crash.
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="submit"')

    @override_settings(DEFAULT_MATERIALCOMPONENT_NAME="Missing Default Component")
    def test_get_http_200_ok_when_default_component_is_missing(self):
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)

    def test_post_http_302_redirect_to_login_for_anonymous(self):
        url = reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        response = self.client.post(url)
        self.assertRedirects(response, f"{reverse('auth_login')}?next={url}")

    def test_post_http_403_forbidden_for_outsiders(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 403)

    def test_get_forbidden_for_non_owner_with_add_permission(self):
        self.client.force_login(self.member)

        response = self.client.get(
            reverse(
                "sample-add-composition",
                kwargs={"pk": self.other_users_sample.pk},
            )
        )

        self.assertEqual(response.status_code, 403)

    def test_post_forbidden_for_non_owner_with_add_permission(self):
        self.client.force_login(self.member)
        response = self.client.post(
            reverse(
                "sample-add-composition",
                kwargs={"pk": self.other_users_sample.pk},
            ),
            {
                "sample": self.other_users_sample.pk,
                "group": self.component_group.pk,
                "fractions_of": MaterialComponent.objects.default().pk,
            },
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(
            Composition.objects.filter(
                sample=self.other_users_sample,
                group=self.component_group,
            ).exists()
        )

    def test_post_success_and_http_302_redirect_for_members(self):
        self.client.force_login(self.member)
        data = {
            "sample": self.sample.pk,
            "group": self.component_group.pk,
            "fractions_of": MaterialComponent.objects.default().pk,
        }
        response = self.client.post(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk}), data
        )
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

    def test_post_success_redirects_to_next_url(self):
        self.client.force_login(self.member)
        next_url = (
            f"{reverse('sample-detail', kwargs={'pk': self.sample.pk})}?mode=edit"
        )
        data = {
            "sample": self.sample.pk,
            "group": self.component_group.pk,
            "fractions_of": MaterialComponent.objects.default().pk,
        }
        response = self.client.post(
            f"{reverse('sample-add-composition', kwargs={'pk': self.sample.pk})}?next={next_url}",
            data,
        )
        self.assertRedirects(response, next_url)

    def test_post_ignores_external_next_url(self):
        self.client.force_login(self.member)
        data = {
            "sample": self.sample.pk,
            "group": self.component_group.pk,
            "fractions_of": MaterialComponent.objects.default().pk,
        }
        response = self.client.post(
            f"{reverse('sample-add-composition', kwargs={'pk': self.sample.pk})}?next=https://evil.example/",
            data,
        )
        self.assertRedirects(
            response, reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

    def test_post_creates_composition_for_sample(self):
        self.client.force_login(self.member)
        data = {
            "sample": self.sample.pk,
            "group": self.component_group.pk,
            "fractions_of": MaterialComponent.objects.default().pk,
        }
        self.client.post(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk}), data
        )
        self.assertTrue(
            Composition.objects.filter(
                sample=self.sample, group=self.component_group
            ).exists()
        )

    def test_post_http_302_for_editor_with_grant(self):
        """An editor with a direct grant on the sample may add compositions:
        owned children resolve through parent edit, not sample ownership."""
        editor = User.objects.create_user(username="sample-composition-editor")
        editor.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="materials",
                codename__in=("change_sample", "change_composition"),
            )
        )
        editor.groups.clear()
        self.other_users_sample.add_editor(editor, granted_by=self.owner)
        self.client.force_login(editor)

        response = self.client.post(
            reverse(
                "sample-add-composition",
                kwargs={"pk": self.other_users_sample.pk},
            ),
            {
                "sample": self.other_users_sample.pk,
                "group": self.component_group.pk,
                "fractions_of": MaterialComponent.objects.default().pk,
            },
        )

        self.assertRedirects(
            response,
            reverse("sample-detail", kwargs={"pk": self.other_users_sample.pk}),
        )
        self.assertTrue(
            Composition.objects.filter(
                sample=self.other_users_sample, group=self.component_group
            ).exists()
        )

    def test_get_does_not_list_foreign_private_groups(self):
        """Unreadable private groups must not leak their name as a choice."""
        MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Foreign Private Group",
            publication_status="private",
        )
        self.client.force_login(self.member)
        response = self.client.get(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk})
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Foreign Private Group")

    def test_post_rejects_foreign_private_group(self):
        """A submitted foreign private group is not a valid form choice."""
        foreign_group = MaterialComponentGroup.objects.create(
            owner=self.owner,
            name="Foreign Private Group",
            publication_status="private",
        )
        self.client.force_login(self.member)
        response = self.client.post(
            reverse("sample-add-composition", kwargs={"pk": self.sample.pk}),
            {
                "sample": self.sample.pk,
                "group": foreign_group.pk,
                "fractions_of": MaterialComponent.objects.default().pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("group", response.context["form"].errors)
        self.assertFalse(
            Composition.objects.filter(group=foreign_group, sample=self.sample).exists()
        )


class SampleDetailPresentationMixin:
    """Shared fixtures for the sample-detail and list-presentation tests."""

    @classmethod
    def setUpTestData(cls):
        cls.regular_user = User.objects.create_user(
            username="regular",
        )
        cls.staff_user = User.objects.create_user(username="staff", is_staff=True)

        content_types = {
            "material": ContentType.objects.get_for_model(Material),
            "sample": ContentType.objects.get_for_model(Sample),
            "sampleseries": ContentType.objects.get_for_model(SampleSeries),
            "materialcategory": ContentType.objects.get_for_model(MaterialCategory),
            "materialcomponent": ContentType.objects.get_for_model(MaterialComponent),
            "materialcomponentgroup": ContentType.objects.get_for_model(
                MaterialComponentGroup
            ),
            "materialproperty": ContentType.objects.get_for_model(MaterialProperty),
            "analyticalmethod": ContentType.objects.get_for_model(AnalyticalMethod),
        }

        for model_name, ct in content_types.items():
            perm, _ = Permission.objects.get_or_create(
                codename=f"add_{model_name}",
                content_type=ct,
            )
            cls.staff_user.user_permissions.add(perm)

    def _create_unused_category(self):
        """Create a category guaranteed not to be assigned in this test."""
        return MaterialCategory.objects.create(
            name=f"unused-category-{uuid4()}",
            owner=self.staff_user,
            publication_status="published",
        )


class EmptyStateViewsTestCase(SampleDetailPresentationMixin, TestCase):
    """Test empty state messaging and CTAs across Materials views."""

    def test_material_list_empty_anonymous_shows_login_hint(self):
        category = self._create_unused_category()
        response = self.client.get(
            reverse("material-list") + f"?scope=published&category={category.pk}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No items match your current filters.")
        self.assertContains(response, "Reset filters")
        self.assertContains(response, "Log in to enable export and additional options.")
        self.assertNotContains(response, "Create new material")

    def test_material_list_empty_staff_shows_create_cta(self):
        self.client.force_login(self.staff_user)
        category = self._create_unused_category()
        response = self.client.get(
            reverse("material-list-owned") + f"?scope=private&category={category.pk}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No items match your current filters.")
        self.assertContains(response, "Reset filters")
        self.assertContains(response, "Create new material")
        self.assertNotContains(response, "Log in to create")

    def test_material_list_empty_regular_no_create_cta(self):
        self.client.force_login(self.regular_user)
        category = self._create_unused_category()
        response = self.client.get(
            reverse("material-list-owned") + f"?scope=private&category={category.pk}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No items match your current filters.")
        self.assertContains(response, "Reset filters")
        self.assertNotContains(response, "Create your first material")
        self.assertNotContains(response, "Log in to create")

    def test_private_material_list_places_bulk_access_form_in_options_pane(self):
        self.client.force_login(self.regular_user)
        response = self.client.get(reverse("material-list-owned") + "?scope=private")

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        pane_start = content.index('id="options-pane"')
        self.assertIn('id="bulk-access-form"', content[pane_start:])
        self.assertNotIn('id="bulk-access-form"', content[:pane_start])

    def test_private_sample_list_hides_access_heading_with_toolbar(self):
        self.client.force_login(self.regular_user)
        response = self.client.get(reverse("sample-list-owned") + "?scope=private")

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertNotIn('name="items"', content)
        toolbar_start = content.index('id="bulk-access-toolbar"')
        heading = content.index("Manage access for selected items")
        form_start = content.index('id="bulk-access-form"')
        self.assertLess(toolbar_start, heading)
        self.assertLess(heading, form_start)
        self.assertIn("getElementById('bulk-access-toolbar')", content)

    def test_material_review_list_renders_filter_context_for_staff(self):
        # The review queue requires the moderation capability; the staff
        # flag alone grants nothing.
        self.staff_user.user_permissions.add(
            Permission.objects.get(codename="can_moderate_material")
        )
        Material.objects.create(
            name="Review Material",
            type="material",
            owner=self.regular_user,
            publication_status="review",
        )

        self.client.force_login(self.staff_user)
        response = self.client.get(reverse("material-list-review"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.redirect_chain,
            [(f"{reverse('material-list-review')}?scope=review", 302)],
        )
        self.assertContains(response, "Reset filters")
        self.assertContains(response, "Review Material")

    def test_sample_detail_empty_properties_anonymous(self):
        sample = Sample.objects.create(
            name="Test Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No properties yet")
        self.assertContains(response, "Properties")
        self.assertContains(
            response,
            "Add measurements such as moisture, density, pH, or other sample properties",
        )
        self.assertNotContains(response, "Add the first property")

    def test_sample_detail_empty_properties_owner_sees_actionable_message(self):
        sample = Sample.objects.create(
            name="Test Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.regular_user,
            publication_status="published",
        )
        content_type = ContentType.objects.get_for_model(MaterialPropertyValue)
        permission, _ = Permission.objects.get_or_create(
            codename="add_materialpropertyvalue",
            content_type=content_type,
            defaults={"name": "Can add material property value"},
        )
        self.regular_user.user_permissions.add(permission)
        self.client.force_login(self.regular_user)
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No properties yet")
        self.assertContains(response, "Add the first property")

    def test_sample_detail_empty_mass_measurements_anonymous(self):
        sample = Sample.objects.create(
            name="Massless Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No composition data yet")
        self.assertContains(
            response,
            "Composition groups appear here once component measurements can be normalized",
        )
        self.assertNotContains(
            response,
            f"{reverse('componentmeasurement-create')}?sample={sample.pk}",
        )

    def test_sample_detail_empty_mass_measurements_owner_sees_cta_with_permission(self):
        sample = Sample.objects.create(
            name="Massless Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.regular_user,
            publication_status="private",
        )
        content_type = ContentType.objects.get_for_model(ComponentMeasurement)
        permission, _ = Permission.objects.get_or_create(
            codename="add_componentmeasurement",
            content_type=content_type,
            defaults={"name": "Can add component measurement"},
        )
        self.regular_user.user_permissions.add(permission)
        sample.compositions.all().delete()

        self.client.force_login(self.regular_user)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add measurement")

    def test_sample_detail_empty_compositions_owner_sees_manual_and_measurement_actions(
        self,
    ):
        sample = Sample.objects.create(
            name="Compositionless Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.regular_user,
            publication_status="private",
        )
        content_type = ContentType.objects.get_for_model(ComponentMeasurement)
        permission, _ = Permission.objects.get_or_create(
            codename="add_componentmeasurement",
            content_type=content_type,
            defaults={"name": "Can add component measurement"},
        )
        self.regular_user.user_permissions.add(permission)
        composition_permission, _ = Permission.objects.get_or_create(
            codename="add_composition",
            content_type=ContentType.objects.get_for_model(Composition),
            defaults={"name": "Can add composition"},
        )
        self.regular_user.user_permissions.add(composition_permission)
        # The edit affordances require parent edit on the private sample.
        self.regular_user.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )
        sample.compositions.all().delete()

        self.client.force_login(self.regular_user)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No composition data yet")
        self.assertContains(
            response,
            "Composition groups appear here once component measurements can be normalized",
        )
        self.assertContains(response, "Add composition")
        self.assertContains(response, "Add measurement")

    def test_analytical_method_list_empty_anonymous(self):
        response = self.client.get(
            reverse("analyticalmethod-list") + "?scope=published&name=no-match-token"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No items match your current filters.")
        self.assertContains(response, "Log in to create new analytical methods.")

    def test_analytical_method_list_empty_staff_shows_create_cta(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(
            reverse("analyticalmethod-list-owned")
            + "?scope=private&name=no-match-token"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Create your first analytical method to get started."
        )

    def test_reset_filter_link_preserves_scope(self):
        scopes = ["published", "private", "review"]
        for scope in scopes:
            with self.subTest(scope=scope):
                self.client.force_login(self.staff_user)
                url = reverse("material-list") + f"?scope={scope}"
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)

                expected_reset_url = f"?scope={scope}"
                self.assertContains(response, expected_reset_url)

    def test_empty_state_with_existing_reset_behavior(self):
        Material.objects.create(
            name="Test Material",
            type="material",
            owner=self.staff_user,
            publication_status="published",
        )

        empty_category = self._create_unused_category()

        self.client.force_login(self.staff_user)
        response = self.client.get(
            reverse("material-list") + f"?scope=published&category={empty_category.pk}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No items match your current filters.")
        self.assertContains(response, "Reset filters")

        reset_url = reverse("material-list") + "?scope=published"
        response = self.client.get(reset_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Test Material")


class SampleDetailV2PresentationTestCase(SampleDetailPresentationMixin, TestCase):
    """Sample detail v2 chrome: hero, rails, toolbar, anchor nav, actions, and metadata."""

    def test_sample_detail_shows_sample_identity_block_and_summary(self):
        sample = Sample.objects.create(
            name="Spruce Sample",
            material=Material.objects.create(name="Wood chips", type="material"),
            owner=self.regular_user,
            location="Hamburg",
            publication_status="published",
        )
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="sdv2-hero')
        self.assertContains(response, "Spruce Sample")
        self.assertContains(response, "Wood chips")
        self.assertContains(response, "Hamburg")
        self.assertContains(response, "Composition")
        self.assertContains(response, "Properties")
        self.assertNotContains(response, "sdv2-hero-stats")

    def test_sample_detail_v2_flag_renders_prototype_template(self):
        sample = Sample.objects.create(
            name="Prototype Sample",
            material=Material.objects.create(name="Proto Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "materials/sample_detail_v2.html")
        self.assertContains(response, 'class="sdv2"')

    def test_sample_detail_uses_v2_by_default(self):
        sample = Sample.objects.create(
            name="Default Sample",
            material=Material.objects.create(name="Default Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "materials/sample_detail_v2.html")
        self.assertContains(response, 'class="sdv2"')

    def test_sample_detail_classic_flag_falls_forward_to_v2_after_retirement(self):
        sample = Sample.objects.create(
            name="Classic Sample",
            material=Material.objects.create(name="Classic Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=classic"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "materials/sample_detail_v2.html")
        self.assertTemplateNotUsed(response, "materials/sample_detail.html")
        self.assertContains(response, 'class="sdv2"')
        self.assertNotContains(response, "Classic view")

    def test_sampled_metadata_omits_unknown_time_for_legacy_dates(self):
        sample = self._create_v2_public_sample_with_metadata()
        sample.datetime = timezone.make_aware(
            datetime(2024, 8, 27), timezone.get_default_timezone()
        )
        sample.save()

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertContains(response, '<span class="sdv2-meta-label">Sampled</span>')
        self.assertContains(
            response, '<time datetime="2024-08-27">27 Aug 2024</time>', html=True
        )
        self.assertNotContains(response, '<span class="sdv2-meta-label">When</span>')

    def test_sampled_metadata_matches_explicit_precision(self):
        sample = self._create_v2_public_sample_with_metadata()
        for precision, value, markup in (
            ("year", datetime(2024, 1, 1), "<span>2024</span>"),
            (
                "date",
                datetime(2024, 8, 27),
                '<time datetime="2024-08-27">27 Aug 2024</time>',
            ),
            (
                "time",
                datetime(2024, 8, 27, 14, 30),
                '<time datetime="2024-08-27 14:30">27 Aug 2024, 14:30</time>',
            ),
            (
                "time",
                datetime(2024, 8, 27),
                '<time datetime="2024-08-27 00:00">27 Aug 2024, 00:00</time>',
            ),
        ):
            with self.subTest(precision=precision, value=value):
                sample.datetime = timezone.make_aware(
                    value, timezone.get_default_timezone()
                )
                sample.datetime_precision = precision
                sample.save()
                response = self.client.get(
                    reverse("sample-detail", kwargs={"pk": sample.pk})
                )
                self.assertContains(response, markup, html=True)
                self.assertContains(
                    response, '<span class="sdv2-meta-label">Sampled</span>'
                )
                if precision == "year":
                    self.assertNotContains(response, 'datetime="2024-01-01')

    def test_unknown_sampling_date_omits_sampled_metadata(self):
        sample = self._create_v2_public_sample_with_metadata()
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertNotContains(response, '<span class="sdv2-meta-label">Sampled</span>')

    def test_sampling_precision_is_displayed_in_list_and_gallery(self):
        sample = self._create_v2_public_sample_with_metadata()
        sample.image = "materials_sample/dated-sample.jpg"
        for precision, value, display in (
            ("year", datetime(2024, 1, 1), "2024"),
            ("date", datetime(2024, 8, 27), "27 Aug 2024"),
            ("time", datetime(2024, 8, 27, 14, 30), "27 Aug 2024, 14:30"),
        ):
            sample.datetime = timezone.make_aware(
                value, timezone.get_default_timezone()
            )
            sample.datetime_precision = precision
            sample.save()
            for route in ("sample-list", "sample-gallery"):
                with self.subTest(route=route, precision=precision):
                    response = self.client.get(reverse(route), {"scope": "published"})
                    self.assertContains(response, sample.name)
                    self.assertContains(response, display)
                    if precision == "year":
                        self.assertNotContains(response, "2024-01-01")

    def _create_v2_owner_sample(self, name, status):
        owner = User.objects.create_user(
            username=f"{name}-owner",
        )
        return Sample.objects.create(
            name=name,
            material=Material.objects.create(name=f"{name} Material", type="material"),
            owner=owner,
            publication_status=status,
        ), owner

    def test_v2_hero_distinguishes_sampling_and_analysis_time(self):
        sample, owner = self._create_v2_owner_sample("V2 Times", "private")
        sample.datetime = timezone.make_aware(datetime(2024, 3, 5, 9, 30))
        sample.analysis_date = timezone.make_aware(datetime(2024, 4, 12, 14, 0))
        sample.save()
        self.client.force_login(owner)
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<span class="sdv2-meta-label">Sampled</span>')
        self.assertContains(response, "5 Mar 2024, 09:30")
        self.assertContains(response, '<span class="sdv2-meta-label">Analysed</span>')
        self.assertContains(response, "2024-04-12 14:00")
        self.assertNotContains(response, '<span class="sdv2-meta-label">When</span>')

    def test_v2_private_sample_edit_mode_shows_submit_for_review(self):
        sample, owner = self._create_v2_owner_sample("V2 Private", "private")
        self.client.force_login(owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk})
            + "?experience=v2&mode=edit"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "materials/sample_detail_v2.html")
        self.assertContains(response, "Submit for review")
        self.assertContains(response, "submit-for-review")

    def test_v2_declined_sample_shows_review_feedback_entry(self):
        sample, owner = self._create_v2_owner_sample("V2 Declined", "declined")
        self.client.force_login(owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review feedback")

    def test_v2_edit_mode_offers_delete_in_actions_menu(self):
        sample, owner = self._create_v2_owner_sample("V2 Delete", "private")
        owner.user_permissions.add(
            Permission.objects.get(codename="change_sample"),
            Permission.objects.get(codename="delete_sample"),
        )
        self.client.force_login(owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk})
            + "?experience=v2&mode=edit"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "sdv2-rail-delete")
        self.assertContains(response, "delete/modal")

    def test_v2_does_not_render_disabled_compare_stub(self):
        sample = Sample.objects.create(
            name="No Stub Sample",
            material=Material.objects.create(name="Stub Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Compare mode (coming soon)")

    def _create_v2_public_sample_with_metadata(self):
        return Sample.objects.create(
            name="Minimal Sample",
            material=Material.objects.create(name="Minimal Material", type="material"),
            owner=self.staff_user,
            location="Hamburg",
            description="A publicly visible sample record.",
            analysis_laboratory="TUHH Lab",
            publication_status="published",
        )

    def test_v2_anonymous_gets_minimal_layout_without_editorial_chrome(self):
        sample = self._create_v2_public_sample_with_metadata()
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "materials/sample_detail_v2.html")
        # Editorial chrome: action rail, hero stats, completeness strip,
        # provenance timeline, and command palette are owner/editor tools.
        self.assertNotContains(response, "sdv2-rail")
        self.assertNotContains(response, "sdv2-hero-stats")
        self.assertNotContains(response, "sdv2-completeness")
        self.assertNotContains(response, "sdv2-timeline")
        self.assertNotContains(response, "sdv2-palette")
        self.assertNotContains(response, "Quick actions")

    def test_v2_anonymous_still_sees_data_and_metadata(self):
        sample = self._create_v2_public_sample_with_metadata()
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        # Identity + metadata.
        self.assertContains(response, "Minimal Sample")
        self.assertContains(response, "Minimal Material")
        self.assertContains(response, "Hamburg")
        self.assertContains(response, "TUHH Lab")
        # The actual data sections remain.
        self.assertContains(response, "sdv2-properties")
        self.assertContains(response, "Composition")
        # An empty related-samples rail does not take space from the data.
        self.assertNotContains(response, "sdv2-related")
        self.assertContains(response, "sdv2-layout-full")

    def test_v2_uses_one_visual_canvas_and_consistent_section_surfaces(self):
        sample, _group = self._create_sample_with_composition_and_property()
        sample.description = "A sample with a complete reading surface."
        sample.save(update_fields=["description"])

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="sdv2-canvas sdv2-canvas-fluid"')
        self.assertContains(response, "sdv2-hero sdv2-surface")
        self.assertContains(response, "sdv2-about sdv2-section-panel")
        self.assertContains(response, "sdv2-group-card sdv2-surface")
        self.assertContains(response, "sdv2-properties sdv2-section-panel")
        self.assertContains(
            response,
            'class="sdv2-raw-component"',
            count=sample.component_measurements.count(),
        )

    def test_v2_keeps_related_rail_when_related_samples_exist(self):
        sample = self._create_v2_public_sample_with_metadata()
        related_sample = Sample.objects.create(
            name="Related material sample",
            material=sample.material,
            owner=self.staff_user,
            publication_status="published",
        )

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="sdv2-related"')
        self.assertNotContains(response, "sdv2-layout-full")
        self.assertContains(response, related_sample.name)

    def test_v2_renders_uploaded_sample_image_in_hero(self):
        sample = self._create_v2_public_sample_with_metadata()
        sample.image = SimpleUploadedFile(
            "sample-photo.jpg",
            b"sample image content",
            content_type="image/jpeg",
        )
        sample.image_alt_text = "Close-up of roadside pruning wood"
        sample.image_caption = "Sample after size reduction"
        sample.image_rights_notice = "CC BY 4.0"
        sample.save()

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "sdv2-hero-with-media")
        self.assertContains(response, "sdv2-hero-media")
        self.assertContains(response, sample.display_image.url)
        self.assertContains(response, sample.display_image_alt_text)
        self.assertContains(response, sample.display_image_caption)
        self.assertContains(response, sample.display_image_rights_notice)

    def test_v2_hero_collapses_when_sample_has_no_display_image(self):
        sample = self._create_v2_public_sample_with_metadata()

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "sdv2-hero-no-media")
        self.assertNotContains(response, "sdv2-hero-media")

    def test_v2_uses_series_image_as_hero_fallback(self):
        material = Material.objects.create(
            name="Series image material",
            type="material",
            owner=self.staff_user,
            publication_status="published",
        )
        series = SampleSeries.objects.create(
            name="Series with image",
            material=material,
            owner=self.staff_user,
            publication_status="published",
            image=SimpleUploadedFile(
                "series-photo.jpg",
                b"series image content",
                content_type="image/jpeg",
            ),
            image_alt_text="Representative image for the sample series",
        )
        sample = self._create_v2_public_sample_with_metadata()
        sample.series = series
        sample.save(update_fields=["series"])

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, series.image.url)
        self.assertContains(response, series.image_alt_text)
        self.assertContains(response, "Showing the image from the linked sample series")
        self.assertContains(
            response,
            f'<a href="{reverse("sampleseries-detail", kwargs={"pk": series.pk})}">'
            f"{series.name}</a>",
            html=True,
        )

    def test_v2_uses_single_contextual_edit_mode_action(self):
        sample = self._create_v2_public_sample_with_metadata()
        # Edit mode is only offered on editable (non-frozen) samples.
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        self.staff_user.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )
        self.client.force_login(self.staff_user)

        explore_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        edit_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk})
            + "?experience=v2&mode=edit"
        )

        self.assertNotContains(explore_response, "sdv2-mode-toggle")
        self.assertContains(explore_response, "sdv2-mode-action")
        self.assertContains(explore_response, "?mode=edit")
        self.assertContains(explore_response, "Edit")
        self.assertContains(edit_response, "sdv2-editing-state")
        self.assertContains(
            edit_response,
            f'sdv2-mode-action" href="{reverse("sample-detail", kwargs={"pk": sample.pk})}"',
        )
        self.assertContains(edit_response, "Done")

    def test_sample_toolbar_separates_navigation_status_and_actions(self):
        sample = self._create_v2_public_sample_with_metadata()
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        self.staff_user.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertContains(response, 'aria-label="Sample toolbar"')
        self.assertContains(response, 'aria-label="Sample status"')
        self.assertContains(response, 'aria-label="Sample actions"')
        self.assertContains(response, "Edit sample")
        self.assertContains(response, "More actions")
        content = response.content.decode()
        self.assertLess(
            content.index('aria-label="Sample navigation"'),
            content.index('aria-label="Sample status"'),
        )
        self.assertLess(
            content.index("sdv2-actions-trigger"), content.index("sdv2-mode-action")
        )

    def test_sample_toolbar_edit_state_is_not_styled_as_a_button(self):
        sample = self._create_v2_public_sample_with_metadata()
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        self.staff_user.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )
        self.client.force_login(self.staff_user)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}), {"mode": "edit"}
        )

        self.assertContains(
            response,
            '<span class="sdv2-editing-state">'
            '<i class="fas fa-pen-to-square" aria-hidden="true"></i>'
            "Editing sample</span>",
            html=True,
        )
        self.assertContains(response, "Done editing")
        self.assertNotContains(response, 'aria-label="Edit mode"')

    def test_sample_navigation_uses_links_not_toggle_buttons(self):
        sample = self._create_v2_public_sample_with_metadata()
        url = reverse("sample-detail", kwargs={"pk": sample.pk})
        for authenticated in (False, True):
            with self.subTest(authenticated=authenticated):
                if authenticated:
                    self.client.force_login(self.staff_user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                navigation = (
                    response.content.decode()
                    .split('aria-label="Sample navigation">', 1)[1]
                    .split("</nav>", 1)[0]
                )
                self.assertNotIn('role="button"', navigation)
                self.assertNotIn("aria-pressed", navigation)
                for route, label in (
                    ("sample-list", "View as list"),
                    ("sample-gallery", "View as gallery"),
                    ("materials-explorer", "Materials explorer"),
                ):
                    self.assertIn(reverse(route), navigation)
                    self.assertIn(label, navigation)

    def test_v2_explore_mode_is_decluttered_for_authenticated_users(self):
        sample = self._create_v2_public_sample_with_metadata()
        self.client.force_login(self.staff_user)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        # Reading layout: stats, sparkband, completeness, and timeline are
        # noise on top of data that is already visible as cards and tables.
        self.assertNotContains(response, "sdv2-hero-stats")
        self.assertNotContains(response, "sdv2-sparkband")
        self.assertNotContains(response, "sdv2-completeness")
        self.assertNotContains(response, "sdv2-timeline")
        # Data and metadata still dominate.
        self.assertContains(response, "TUHH Lab")
        self.assertContains(response, "sdv2-properties")

    def test_v2_edit_mode_exposes_editorial_sections(self):
        owner = User.objects.create_user(
            username="editorial-owner",
        )
        change_perm, _ = Permission.objects.get_or_create(
            codename="change_sample",
            content_type=ContentType.objects.get_for_model(Sample),
            defaults={"name": "Can change sample"},
        )
        owner.user_permissions.add(change_perm)
        sample = Sample.objects.create(
            name="Editorial Sample",
            material=Material.objects.create(
                name="Editorial Material", type="material"
            ),
            owner=owner,
            publication_status="private",
        )
        self.client.force_login(owner)
        explore_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertNotContains(explore_response, "sdv2-completeness")
        self.assertNotContains(explore_response, "sdv2-timeline")

        edit_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk})
            + "?experience=v2&mode=edit"
        )
        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, "sdv2-completeness")
        self.assertContains(edit_response, "sdv2-timeline")

    def test_v2_edit_mode_failing_completeness_checks_link_to_sections(self):
        sample, owner = self._create_v2_owner_sample("Check Links", "private")
        # Owners need materials.change_sample for the overview/sources
        # sections to show up as editable.
        owner.user_permissions.add(
            Permission.objects.get(
                codename="change_sample",
                content_type=ContentType.objects.get_for_model(Sample),
            )
        )
        self.client.force_login(owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )
        self.assertEqual(response.status_code, 200)

        checks = {
            check["label"]: check
            for check in response.context["sample_completeness"]["checks"]
        }
        update_url = sample.update_url

        # Failing checks deep-link into the matching section editor.
        self.assertEqual(
            checks["Description present"]["section_url"],
            f"{update_url}?section=overview",
        )
        self.assertEqual(
            checks["At least one source linked"]["section_url"],
            f"{update_url}?section=sources",
        )
        self.assertEqual(
            checks["At least one raw data group"]["section_url"],
            f"{update_url}?section=measurements",
        )

        # The rendered items carry the workspace link so the editor opens inline.
        self.assertContains(response, "sdv2-check-link")
        self.assertContains(response, 'data-workspace-edit="overview"')

        # Completed checks stay plain text.
        sample.description = "Described."
        sample.save()
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )
        checks = {
            check["label"]: check
            for check in response.context["sample_completeness"]["checks"]
        }
        self.assertNotIn("section_url", checks["Description present"])

    def test_v2_edit_mode_completeness_links_respect_section_permissions(self):
        """Checks whose target section the user cannot edit stay plain text."""
        sample, owner = self._create_v2_owner_sample("Check Perms", "private")
        # Edit mode needs the model change capability; the targeted section
        # permissions are exercised separately below.
        owner.user_permissions.add(Permission.objects.get(codename="change_sample"))
        # A property value without analytical method makes the "Methods
        # complete" check fail and point at the gated "properties" section.
        MaterialPropertyValue.objects.create(
            owner=owner,
            sample=sample,
            property=MaterialProperty.objects.create(
                name="Check Perm Property", owner=owner
            ),
            average=Decimal("1.5"),
        )

        self.client.force_login(owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )
        checks = {
            check["label"]: check
            for check in response.context["sample_completeness"]["checks"]
        }
        # The owner lacks materials.add_materialpropertyvalue, so the failing
        # check cannot link to the "properties" section.
        self.assertFalse(checks["Methods complete"]["complete"])
        self.assertNotIn("section_url", checks["Methods complete"])

        # With the permission, the properties section becomes editable and the
        # failing check links to it.
        permission = Permission.objects.get(
            codename="add_materialpropertyvalue",
            content_type=ContentType.objects.get_for_model(MaterialPropertyValue),
        )
        owner.user_permissions.add(permission)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )
        checks = {
            check["label"]: check
            for check in response.context["sample_completeness"]["checks"]
        }
        self.assertEqual(
            checks["Methods complete"]["section_url"],
            f"{sample.update_url}?section=properties",
        )

    def test_v2_edit_mode_completeness_links_prefer_editable_incomplete_section(self):
        """Property-only editors get links when both data types are incomplete."""
        sample, owner = self._create_v2_owner_sample("Check Fallback", "published")
        # Owners of published samples cannot manage measurements but may add
        # property values with the matching permission.
        owner.user_permissions.add(
            Permission.objects.get(
                codename="add_materialpropertyvalue",
                content_type=ContentType.objects.get_for_model(MaterialPropertyValue),
            )
        )
        self.client.force_login(owner)
        detail_url = reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        properties_url = f"{sample.update_url}?section=properties"

        def get_checks():
            response = self.client.get(detail_url)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.context["sample_policy"]["can_manage_samples"])
            return {
                check["label"]: check
                for check in response.context["sample_completeness"]["checks"]
            }

        # Without any data the property editor can still populate properties.
        checks = get_checks()
        self.assertFalse(checks["Methods complete"]["complete"])
        self.assertEqual(checks["Methods complete"]["section_url"], properties_url)
        self.assertEqual(checks["Methods complete"]["section"], "properties")
        self.assertEqual(checks["Units complete"]["section_url"], properties_url)

        # Both a measurement and a property value lack an analytical method.
        ComponentMeasurement.objects.create(
            owner=owner,
            sample=sample,
            group=MaterialComponentGroup.objects.create(
                owner=owner, name="Check Fallback Group"
            ),
            component=MaterialComponent.objects.create(
                owner=owner, name="Check Fallback Component"
            ),
            average=Decimal("10.0"),
        )
        MaterialPropertyValue.objects.create(
            owner=owner,
            sample=sample,
            property=MaterialProperty.objects.create(
                name="Check Fallback Property", owner=owner
            ),
            average=Decimal("1.5"),
        )
        checks = get_checks()
        self.assertFalse(checks["Methods complete"]["complete"])
        self.assertEqual(checks["Methods complete"]["section_url"], properties_url)
        self.assertContains(
            self.client.get(detail_url), 'data-workspace-edit="properties"'
        )

    def test_v2_edit_mode_exposes_composition_creation_actions(self):
        sample, _group = self._create_sample_with_composition_and_property()
        # Data-management actions exist only on editable (non-frozen) samples.
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        for model, codename in (
            (ComponentMeasurement, "add_componentmeasurement"),
            (Composition, "add_composition"),
            (Sample, "change_sample"),
        ):
            permission, _ = Permission.objects.get_or_create(
                codename=codename,
                content_type=ContentType.objects.get_for_model(model),
                defaults={"name": f"Can {codename.replace('_', ' ')}"},
            )
            self.staff_user.user_permissions.add(permission)
        self.client.force_login(self.staff_user)
        base_url = reverse("sample-detail", kwargs={"pk": sample.pk})

        explore_response = self.client.get(base_url + "?experience=v2")
        edit_response = self.client.get(base_url + "?experience=v2&mode=edit")

        self.assertNotContains(explore_response, "sdv2-composition-actions")
        self.assertContains(edit_response, "sdv2-composition-actions")
        self.assertContains(edit_response, "Add measurement")
        self.assertContains(edit_response, "Add composition")
        self.assertContains(
            edit_response,
            f"{reverse('componentmeasurement-create')}?sample={sample.pk}",
        )
        self.assertContains(
            edit_response,
            reverse("sample-add-composition", kwargs={"pk": sample.pk}),
        )
        self.assertEqual(
            self.client.get(
                reverse("componentmeasurement-create") + f"?sample={sample.pk}"
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                reverse("sample-add-composition", kwargs={"pk": sample.pk})
            ).status_code,
            200,
        )

    def test_v2_superuser_can_add_data_to_private_sample(self):
        sample, _group = self._create_sample_with_composition_and_property()
        # Published samples are frozen for everyone — the data affordances
        # live on editable (private) samples even for administrators.
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        superuser = User.objects.create_superuser(
            username="sample-superuser",
        )
        self.client.force_login(superuser)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk})
            + "?experience=v2&mode=edit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "sdv2-composition-actions")
        self.assertContains(response, "Add measurement")
        self.assertContains(response, "Add composition")

    def test_v2_edit_mode_exposes_all_sample_data_management_actions(self):
        sample, group = self._create_sample_with_composition_and_property()
        # Frozen records offer no write affordances; flip the fixtures to
        # private so the staff owner may manage them.
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        setting = Composition.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            fractions_of=MaterialComponent.objects.default(),
        )
        prop = sample.property_values.get()
        prop.publication_status = "private"
        prop.save(update_fields=["publication_status"])
        self.staff_user.user_permissions.add(
            Permission.objects.get(codename="change_sample"),
            Permission.objects.get(codename="delete_materialpropertyvalue"),
        )
        self.client.force_login(self.staff_user)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<td class="sdv2-num sdv2-edit-cell">')
        self.assertContains(
            response,
            reverse(
                "derived-composition-order-down",
                kwargs={"sample_pk": sample.pk, "group_pk": group.pk},
            ),
        )
        self.assertContains(
            response,
            reverse(
                "derived-composition-order-up",
                kwargs={"sample_pk": sample.pk, "group_pk": group.pk},
            ),
        )
        self.assertContains(
            response, reverse("composition-update", kwargs={"pk": setting.pk})
        )
        self.assertContains(
            response,
            reverse("composition-delete-modal", kwargs={"pk": setting.pk}),
        )
        self.assertContains(
            response,
            reverse("materialpropertyvalue-delete-modal", kwargs={"pk": prop.pk}),
        )
        self.assertContains(response, "Manage access")
        self.assertContains(response, "object_management/modal/manage-access")

    def test_v2_modal_actions_are_wired_as_modal_links(self):
        sample = self._create_v2_public_sample_with_metadata()
        sample.publication_status = "private"
        sample.save(update_fields=["publication_status"])
        self.staff_user.user_permissions.add(
            Permission.objects.get(codename="change_sample"),
            Permission.objects.get(codename="delete_sample"),
        )
        self.client.force_login(self.staff_user)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )

        self.assertContains(
            response,
            'class="dropdown-item text-danger modal-link"',
            html=False,
        )

    def test_v2_in_review_sample_links_to_review_workspace(self):
        sample, owner = self._create_v2_owner_sample("V2 Review", "review")
        self.client.force_login(owner)
        review_url = reverse(
            "object_management:review_item_detail",
            kwargs={
                "content_type_id": ContentType.objects.get_for_model(Sample).pk,
                "object_id": sample.pk,
            },
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertContains(response, "Review view")
        self.assertContains(response, review_url)

    def test_v2_review_query_renders_embedded_review_panel(self):
        sample, owner = self._create_v2_owner_sample("V2 Panel", "review")
        self.client.force_login(owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?review=1"
        )

        self.assertContains(response, 'id="review-panel"')

    def test_v2_preserves_full_provenance_and_measurement_context(self):
        sample, _group = self._create_sample_with_composition_and_property()
        sample.datetime = timezone.make_aware(datetime(2026, 8, 27, 14, 35))
        sample.lab_accreditation = "ISO/IEC 17025"
        sample.analysis_objective = "Determine suitability for fibre recovery."
        sample.save()
        sources = [
            Source.objects.create(
                abbreviation=f"SRC-{index}",
                title=f"Source {index}",
                owner=self.staff_user,
                publication_status="published",
            )
            for index in (1, 2)
        ]
        sample.sources.set(sources)
        measurement = sample.component_measurements.order_by("pk").first()
        measurement.component.abbreviation = "CELL"
        measurement.component.save(update_fields=["abbreviation"])
        measurement.comment = "Measured after conditioning."
        measurement.save(update_fields=["comment"])

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertContains(response, "14:35")
        self.assertContains(response, "ISO/IEC 17025")
        self.assertContains(response, "Determine suitability for fibre recovery.")
        self.assertContains(response, "CELL")
        self.assertContains(response, "Measured after conditioning.")
        for source in sources:
            self.assertContains(
                response, reverse("source-detail-modal", kwargs={"pk": source.pk})
            )

    def test_v2_preserves_navigation_and_raw_group_controls(self):
        sample, _group = self._create_sample_with_composition_and_property()
        back_url = reverse("sample-list") + "?scope=published"

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}),
            {"back": back_url},
        )

        self.assertContains(response, back_url.replace("&", "&amp;"))
        self.assertContains(response, reverse("sample-list"))
        self.assertContains(response, reverse("sample-gallery"))
        self.assertContains(response, reverse("materials-explorer"))
        self.assertContains(response, 'data-sdv2-raws-toggle="expand"')
        self.assertContains(response, 'data-sdv2-raws-toggle="collapse"')

    def test_v2_export_lives_in_actions_dropdown_not_rail_button(self):
        sample = self._create_v2_public_sample_with_metadata()
        self.client.force_login(self.staff_user)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "sdv2-export-trigger")
        self.assertContains(response, "Export sample to Excel")
        self.assertContains(
            response, reverse("sample-export", kwargs={"pk": sample.pk})
        )

    def test_sample_detail_shows_section_intro_and_quick_nav(self):
        sample = Sample.objects.create(
            name="Navigable Sample",
            material=Material.objects.create(
                name="Navigable Material", type="material"
            ),
            owner=self.staff_user,
            publication_status="published",
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "sdv2-context-nav")
        self.assertContains(response, 'aria-label="View toggle"')
        self.assertContains(response, reverse("sample-list"))
        self.assertContains(response, reverse("sample-gallery"))
        self.assertContains(response, "Materials explorer")

        # The command palette and classic fallback are retired; secondary
        # actions live in the conventional Bootstrap dropdown in the rail.
        self.client.force_login(self.staff_user)
        v2_response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk})
        )
        self.assertEqual(v2_response.status_code, 200)
        self.assertNotContains(v2_response, "Quick actions")
        self.assertNotContains(v2_response, "sdv2Palette")
        self.assertNotContains(v2_response, "Classic view")

    def test_v2_rail_actions_dropdown_carries_secondary_editorial_actions(self):
        owner = User.objects.create_user(
            username="dropdown-owner",
        )
        sample = Sample.objects.create(
            name="Dropdown Sample",
            material=Material.objects.create(name="Dropdown Material", type="material"),
            owner=owner,
            publication_status="private",
        )
        add_perm, _ = Permission.objects.get_or_create(
            codename="add_sample",
            content_type=ContentType.objects.get_for_model(Sample),
            defaults={"name": "Can add sample"},
        )
        change_perm, _ = Permission.objects.get_or_create(
            codename="change_sample",
            content_type=ContentType.objects.get_for_model(Sample),
            defaults={"name": "Can change sample"},
        )
        owner.user_permissions.add(add_perm, change_perm)
        self.client.force_login(owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "sdv2-actions-menu")
        self.assertContains(
            response, reverse("sample-duplicate", kwargs={"pk": sample.pk})
        )
        self.assertContains(response, "Edit sample metadata")
        self.assertContains(
            response,
            f'href="{reverse("sample-detail", kwargs={"pk": sample.pk})}?mode=edit"',
        )
        self.assertNotContains(
            response, reverse("sample-update", kwargs={"pk": sample.pk}) + "?next="
        )

    def test_v2_anonymous_gets_no_actions_dropdown(self):
        sample = Sample.objects.create(
            name="Anon Dropdown Sample",
            material=Material.objects.create(
                name="Anon Dropdown Material", type="material"
            ),
            owner=self.staff_user,
            publication_status="published",
        )
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "sdv2-actions-menu")

    def _create_sample_with_composition_and_property(self):
        sample = Sample.objects.create(
            name="Anchor Sample",
            material=Material.objects.create(name="Anchor Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        group = MaterialComponentGroup.objects.create(
            owner=self.staff_user,
            name="Wood chemistry",
            publication_status="published",
        )
        cellulose = MaterialComponent.objects.create(
            owner=self.staff_user,
            name="Cellulose",
            publication_status="published",
        )
        lignin = MaterialComponent.objects.create(
            owner=self.staff_user,
            name="Lignin",
            publication_status="published",
        )
        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=cellulose,
            unit=unit_percent,
            average=Decimal("60.0"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=lignin,
            unit=unit_percent,
            average=Decimal("30.0"),
        )
        moisture = MaterialProperty.objects.create(
            owner=self.staff_user,
            name="Moisture",
            publication_status="published",
        )
        MaterialPropertyValue.objects.create(
            owner=self.staff_user,
            sample=sample,
            property=moisture,
            average=Decimal("12.0"),
            publication_status="published",
        )
        return sample, group

    def test_v2_properties_table_shows_property_value_comment(self):
        sample, _group = self._create_sample_with_composition_and_property()
        prop = sample.property_values.get()
        prop.comment = "Calculated from dry-matter measurements"
        prop.save()

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        properties_section = content[content.index('id="properties"') :]
        properties_section = properties_section[: properties_section.index("</table>")]
        self.assertIn('<th scope="col">Comments</th>', properties_section)
        self.assertIn(
            '<td class="sdv2-comment-cell">Calculated from dry-matter measurements</td>',
            properties_section,
        )

    def test_v2_properties_table_shows_dash_for_empty_property_comment(self):
        sample, _group = self._create_sample_with_composition_and_property()

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        content = response.content.decode()
        row = content[content.index('id="property-') :]
        row = row[: row.index("</tr>")]
        self.assertEqual(row.count("<td"), 6)
        self.assertIn("<td>—</td>", row)

    def test_v2_anchor_nav_links_sections_for_all_users(self):
        sample, group = self._create_sample_with_composition_and_property()
        url = reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        anonymous_response = self.client.get(url)
        self.assertEqual(anonymous_response.status_code, 200)
        self.assertContains(anonymous_response, "sdv2-anchor-nav")
        self.assertContains(anonymous_response, f"#group-{group.pk}")
        self.assertContains(anonymous_response, "#properties")
        self.assertNotContains(anonymous_response, "sdv2-anchor-share")
        self.assertContains(anonymous_response, 'data-has-action-rail="0"')
        self.assertContains(anonymous_response, "sdv2-anchor-target", count=2)
        self.assertEqual(
            anonymous_response.context["group_anchors"],
            [{"group_id": group.pk, "name": "Wood chemistry"}],
        )

        self.client.force_login(self.staff_user)
        authenticated_response = self.client.get(url)
        self.assertEqual(authenticated_response.status_code, 200)
        self.assertContains(authenticated_response, 'data-has-action-rail="1"')

    def test_v2_anchor_nav_omitted_when_single_section(self):
        sample = Sample.objects.create(
            name="Single Section Sample",
            material=Material.objects.create(
                name="Single Section Material", type="material"
            ),
            owner=self.staff_user,
            publication_status="published",
        )
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "sdv2-anchor-nav")

    def test_v2_hides_total_material_composition_without_removing_data(self):
        sample = Sample.objects.create(
            name="Hierarchy Sample",
            material=Material.objects.create(
                name="Hierarchy Material", type="material"
            ),
            owner=self.staff_user,
            publication_status="published",
        )
        default_group = MaterialComponentGroup.objects.default()
        default_component = MaterialComponent.objects.default()
        visible_group = MaterialComponentGroup.objects.create(
            owner=self.staff_user,
            name="Wood chemistry",
            publication_status="published",
        )
        cellulose = MaterialComponent.objects.create(
            owner=self.staff_user,
            name="Cellulose for hierarchy test",
            publication_status="published",
        )
        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=default_group,
            component=default_component,
            unit=unit_percent,
            average=Decimal("100.0"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=visible_group,
            component=cellulose,
            unit=unit_percent,
            average=Decimal("100.0"),
        )

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        all_compositions = response.context["data"]["compositions"]
        self.assertEqual(
            {composition["group"] for composition in all_compositions},
            {default_group.pk, visible_group.pk},
        )
        self.assertEqual(
            [
                composition["group"]
                for composition in response.context["display_compositions"]
            ],
            [visible_group.pk],
        )
        self.assertNotContains(response, f'id="group-{default_group.pk}"')
        self.assertNotContains(response, f'href="#group-{default_group.pk}"')
        self.assertContains(response, f'id="group-{visible_group.pk}"')
        self.assertNotIn(
            f"composition-chart-derived-{sample.pk}-{default_group.pk}",
            response.context["charts"],
        )

    def test_v2_omits_composition_section_when_only_total_material_exists(self):
        sample = Sample.objects.create(
            name="Root-only Sample",
            material=Material.objects.create(
                name="Root-only Material", type="material"
            ),
            owner=self.staff_user,
            publication_status="published",
        )
        default_group = MaterialComponentGroup.objects.default()
        unit_percent, _ = Unit.objects.get_or_create(
            owner=self.staff_user, name="%", defaults={"symbol": "percent"}
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=default_group,
            component=MaterialComponent.objects.default(),
            unit=unit_percent,
            average=Decimal("100.0"),
        )

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["data"]["compositions"])
        self.assertEqual(response.context["display_compositions"], [])
        self.assertNotContains(response, 'aria-label="Composition groups"')
        self.assertNotContains(response, "No composition data yet")

    def test_sample_detail_shows_sample_sources_as_badge_links(self):
        sample = Sample.objects.create(
            name="Sourced Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        source = Source.objects.create(
            abbreviation="SRC-1",
            title="Sample Source",
            owner=self.staff_user,
            publication_status="published",
        )
        sample.sources.add(source)

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse("source-detail-modal", kwargs={"pk": source.pk}),
        )
        self.assertContains(response, "SRC-1")
        self.assertContains(response, "sdv2-source-chip")

    def test_sample_detail_private_owner_sees_workspace_panels(self):
        sample = Sample.objects.create(
            name="Workspace Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.regular_user,
            publication_status="private",
        )
        self.regular_user.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )

        self.client.force_login(self.regular_user)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": sample.pk}) + "?mode=edit"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Editing")
        self.assertContains(response, "sdv2-completeness")
        self.assertContains(response, "sdv2-timeline")
        self.assertContains(response, "Submit for review")
        self.assertContains(response, "Manage access")
        self.assertContains(response, "Description present")


class SampleDetailCompositionDisplayTestCase(SampleDetailPresentationMixin, TestCase):
    """How the sample detail page derives and displays composition values."""

    def test_sample_detail_shows_default_composition(self):
        sample = Sample.objects.create(
            name="Test Sample",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "No compositions available")

    def test_sample_detail_derives_composition_from_measurements_when_absent(self):
        sample = Sample.objects.create(
            name="Sample Without Persisted Composition",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()
        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        elif not unit_percent.symbol:
            unit_percent.symbol = "percent"
            unit_percent.save(update_fields=["symbol"])

        group = MaterialComponentGroup.objects.create(
            name="Chemical Elements",
            owner=self.staff_user,
            publication_status="published",
        )
        carbon = MaterialComponent.objects.create(
            name="Carbon",
            owner=self.staff_user,
            publication_status="published",
        )
        nitrogen = MaterialComponent.objects.create(
            name="Nitrogen",
            owner=self.staff_user,
            publication_status="published",
        )

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=carbon,
            unit=unit_percent,
            average=Decimal("30"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=nitrogen,
            unit=unit_percent,
            average=Decimal("70"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Chemical Elements")
        compositions = response.context["data"]["compositions"]
        self.assertEqual(len(compositions), 1)
        composition = compositions[0]
        self.assertTrue(composition["is_derived"])
        self.assertEqual(composition["group_name"], "Chemical Elements")
        self.assertEqual(
            {share["component_name"] for share in composition["shares"]},
            {"Carbon", "Nitrogen"},
        )
        self.assertEqual(
            {share["as_percentage"] for share in composition["shares"]},
            {"30.0%", "70.0%"},
        )
        self.assertContains(response, "Normalized share")
        self.assertContains(response, "composition-methodology")
        self.assertNotContains(response, "30.0 ± 0.0%")
        self.assertNotContains(response, "No compositions available")

    def test_sample_detail_uses_settings_only_composition_order_for_derived_display(
        self,
    ):
        sample = Sample.objects.create(
            name="Sample With Ordering Settings",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()

        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        elif not unit_percent.symbol:
            unit_percent.symbol = "percent"
            unit_percent.save(update_fields=["symbol"])

        chemical_group = MaterialComponentGroup.objects.create(
            name="Chemical Elements",
            owner=self.staff_user,
            publication_status="published",
        )
        organic_group = MaterialComponentGroup.objects.create(
            name="Organic/Inorganic",
            owner=self.staff_user,
            publication_status="published",
        )
        carbon = MaterialComponent.objects.create(
            name="Carbon",
            owner=self.staff_user,
            publication_status="published",
        )
        organic = MaterialComponent.objects.create(
            name="Organic matter",
            owner=self.staff_user,
            publication_status="published",
        )

        Composition.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=organic_group,
            fractions_of=MaterialComponent.objects.default(),
            order=100,
        )
        Composition.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=chemical_group,
            fractions_of=MaterialComponent.objects.default(),
            order=110,
        )

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=chemical_group,
            component=carbon,
            unit=unit_percent,
            average=Decimal("100"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=organic_group,
            component=organic,
            unit=unit_percent,
            average=Decimal("100"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Organic/Inorganic")
        self.assertContains(response, "Chemical Elements")
        self.assertContains(response, "100.0%")
        self.assertNotContains(response, "100.0 ± 0.0%")

        content = response.content.decode()
        self.assertLess(
            content.index(f'href="#group-{organic_group.pk}"'),
            content.index(f'href="#group-{chemical_group.pk}"'),
        )
        self.assertLess(
            content.index(f'id="group-{organic_group.pk}"'),
            content.index(f'id="group-{chemical_group.pk}"'),
        )

    def test_sample_detail_scales_over_100_raw_totals_to_100(self):
        sample = Sample.objects.create(
            name="Sample Over 100",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()
        unit_percent = Unit.objects.filter(name="%").first() or Unit.objects.create(
            name="%", symbol="percent", owner=self.staff_user
        )
        group = MaterialComponentGroup.objects.create(
            name="Chemical Elements",
            owner=self.staff_user,
            publication_status="published",
        )
        for name, average in (("Carbon", "60"), ("Nitrogen", "45")):
            ComponentMeasurement.objects.create(
                owner=self.staff_user,
                sample=sample,
                group=group,
                component=MaterialComponent.objects.create(
                    name=name, owner=self.staff_user, publication_status="published"
                ),
                unit=unit_percent,
                average=Decimal(average),
            )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Σ ")
        self.assertContains(response, "57.1%")
        self.assertContains(response, "42.9%")
        self.assertNotContains(response, "alert-warning")

        composition = response.context["display_compositions"][0]
        self.assertEqual(composition["share_total_percent"], 100.0)
        chart = response.context["charts"][f"composition-chart-{composition['id']}"]
        self.assertEqual(chart["data"]["datasets"][0]["data"], [57.1, 42.9])
        self.assertEqual(
            chart["data"]["tooltip_labels"], ["Carbon: 57.1 %", "Nitrogen: 42.9 %"]
        )

    def test_sample_detail_v2_places_normalized_view_before_raw_drilldown(self):
        sample = Sample.objects.create(
            name="Sample Layout Order",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()

        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        elif not unit_percent.symbol:
            unit_percent.symbol = "percent"
            unit_percent.save(update_fields=["symbol"])

        group = MaterialComponentGroup.objects.create(
            name="Test Group",
            owner=self.staff_user,
            publication_status="published",
        )
        component = MaterialComponent.objects.create(
            name="Test Component",
            owner=self.staff_user,
            publication_status="published",
        )

        Composition.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            fractions_of=MaterialComponent.objects.default(),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=component,
            unit=unit_percent,
            average=Decimal("100"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertLess(
            content.index("sdv2-group-body"),
            content.index("Raw measurements"),
        )

    def test_sample_detail_keeps_dm_percent_values_for_dm_measurements(self):
        sample = Sample.objects.create(
            name="Sample DM Basis",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()

        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        elif not unit_percent.symbol:
            unit_percent.symbol = "percent"
            unit_percent.save(update_fields=["symbol"])

        group = MaterialComponentGroup.objects.create(
            name="DM Group",
            owner=self.staff_user,
            publication_status="published",
        )
        dry_matter = MaterialComponent.objects.create(
            name="DM",
            owner=self.staff_user,
            publication_status="published",
        )
        lignin = MaterialComponent.objects.create(
            name="Lignin",
            owner=self.staff_user,
            publication_status="published",
        )
        cellulose = MaterialComponent.objects.create(
            name="Cellulose",
            owner=self.staff_user,
            publication_status="published",
        )

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=lignin,
            basis_component=dry_matter,
            unit=unit_percent,
            average=Decimal("35"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=cellulose,
            basis_component=dry_matter,
            unit=unit_percent,
            average=Decimal("25"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "% of DM")
        self.assertContains(response, "35.0%")
        self.assertContains(response, "25.0%")
        self.assertContains(response, "40.0%")
        self.assertNotContains(response, "35.0 ± 0.0%")

    def test_sample_detail_fills_other_for_incomplete_weight_percent_measurements(self):
        sample = Sample.objects.create(
            name="Sample Incomplete Weight Percent",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()

        unit_g_per_kg = Unit.objects.filter(name="g/kg").first()
        if unit_g_per_kg is None:
            unit_g_per_kg = Unit.objects.create(
                name="g/kg", symbol="g/kg", owner=self.staff_user
            )
        elif not unit_g_per_kg.symbol:
            unit_g_per_kg.symbol = "g/kg"
            unit_g_per_kg.save(update_fields=["symbol"])

        group = MaterialComponentGroup.objects.create(
            name="Weight Percent Group",
            owner=self.staff_user,
            publication_status="published",
        )
        protein = MaterialComponent.objects.create(
            name="Protein",
            owner=self.staff_user,
            publication_status="published",
        )
        fat = MaterialComponent.objects.create(
            name="Fat",
            owner=self.staff_user,
            publication_status="published",
        )

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=protein,
            unit=unit_g_per_kg,
            average=Decimal("150"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=fat,
            unit=unit_g_per_kg,
            average=Decimal("250"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "15.0%")
        self.assertContains(response, "25.0%")
        self.assertContains(response, "60.0%")
        self.assertNotContains(response, "60.0 ± 0.0%")

        content = response.content.decode()
        self.assertLess(content.index("Fat"), content.index("Protein"))
        self.assertLess(content.index(">Fat</a>"), content.index(">Protein</a>"))
        self.assertLess(content.index(">Protein</a>"), content.index(">Other</a>"))

    def test_sample_detail_uses_basis_component_as_reference_for_derived_composition(
        self,
    ):
        sample = Sample.objects.create(
            name="Sample Basis Component Reference",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        sample.compositions.all().delete()

        unit_g_per_kg = Unit.objects.filter(name="g/kg").first()
        if unit_g_per_kg is None:
            unit_g_per_kg = Unit.objects.create(
                name="g/kg", symbol="g/kg", owner=self.staff_user
            )
        elif not unit_g_per_kg.symbol:
            unit_g_per_kg.symbol = "g/kg"
            unit_g_per_kg.save(update_fields=["symbol"])

        group = MaterialComponentGroup.objects.create(
            name="Reference Group",
            owner=self.staff_user,
            publication_status="published",
        )
        volatile_solids = MaterialComponent.objects.create(
            name="VS",
            owner=self.staff_user,
            publication_status="published",
        )
        protein = MaterialComponent.objects.create(
            name="Protein",
            owner=self.staff_user,
            publication_status="published",
        )
        fat = MaterialComponent.objects.create(
            name="Fat",
            owner=self.staff_user,
            publication_status="published",
        )

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=protein,
            basis_component=volatile_solids,
            unit=unit_g_per_kg,
            average=Decimal("100"),
        )
        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=fat,
            basis_component=volatile_solids,
            unit=unit_g_per_kg,
            average=Decimal("200"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "% of VS")

    def test_sample_detail_shows_canonical_component_mapping_for_raw_measurements(self):
        sample = Sample.objects.create(
            name="Sample With Equivalent Raw Parameter",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        group = MaterialComponentGroup.objects.create(
            name="Organic fraction",
            owner=self.staff_user,
            publication_status="published",
        )
        organic_matter = MaterialComponent.objects.create(
            name="Organic matter",
            owner=self.staff_user,
            publication_status="published",
        )
        volatile_solids = MaterialComponent.objects.create(
            name="Volatile solids",
            owner=self.staff_user,
            publication_status="published",
            comparable_component=organic_matter,
        )
        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        elif not unit_percent.symbol:
            unit_percent.symbol = "percent"
            unit_percent.save(update_fields=["symbol"])

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=volatile_solids,
            unit=unit_percent,
            average=Decimal("62"),
        )

        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Volatile solids")
        self.assertContains(response, "Canonical: Organic matter")
        self.assertContains(response, "↔ Organic matter")

    def test_sample_detail_prepares_compositions_charts_and_properties_once(self):
        """A populated detail request performs one normalization and chart pass."""
        sample = Sample.objects.create(
            name="Sample Prepared Once",
            material=Material.objects.create(name="Test Material", type="material"),
            owner=self.staff_user,
            publication_status="published",
        )
        group = MaterialComponentGroup.objects.create(
            name="Chemical Elements",
            owner=self.staff_user,
            publication_status="published",
        )
        carbon = MaterialComponent.objects.create(
            name="Carbon",
            owner=self.staff_user,
            publication_status="published",
        )
        unit_percent = Unit.objects.filter(name="%").first()
        if unit_percent is None:
            unit_percent = Unit.objects.create(
                name="%", symbol="percent", owner=self.staff_user
            )
        elif not unit_percent.symbol:
            unit_percent.symbol = "percent"
            unit_percent.save(update_fields=["symbol"])

        ComponentMeasurement.objects.create(
            owner=self.staff_user,
            sample=sample,
            group=group,
            component=carbon,
            unit=unit_percent,
            average=Decimal("100"),
        )
        property_obj = MaterialProperty.objects.create(
            name="Dry Matter",
            owner=self.staff_user,
            publication_status="published",
        )
        MaterialPropertyValue.objects.create(
            sample=sample,
            property=property_obj,
            unit=unit_percent,
            average=Decimal("42"),
            owner=self.staff_user,
        )

        with (
            patch(
                "materials.views.get_sample_normalized_compositions",
                wraps=get_sample_normalized_compositions,
            ) as view_normalize,
            patch(
                "materials.serializers.get_sample_normalized_compositions",
                wraps=get_sample_normalized_compositions,
            ) as serializer_normalize,
            patch.object(
                SampleDetailView,
                "_build_composition_charts",
                autospec=True,
                side_effect=SampleDetailView._build_composition_charts,
            ) as build_charts,
            patch.object(
                Sample,
                "get_property_values_queryset",
                autospec=True,
                side_effect=Sample.get_property_values_queryset,
            ) as property_values_query,
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(
                reverse("sample-detail", kwargs={"pk": sample.pk})
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(view_normalize.call_count, 1)
        self.assertEqual(serializer_normalize.call_count, 0)
        self.assertEqual(build_charts.call_count, 1)
        self.assertEqual(property_values_query.call_count, 1)
        property_value_table = MaterialPropertyValue._meta.db_table
        property_value_queries = [
            query["sql"]
            for query in queries.captured_queries
            if f'FROM "{property_value_table}"' in query["sql"]
        ]
        self.assertEqual(len(property_value_queries), 1, property_value_queries)

        compositions = response.context["data"]["compositions"]
        self.assertEqual(len(compositions), 1)
        self.assertEqual(compositions[0]["group_name"], "Chemical Elements")
        self.assertEqual(
            {share["component_name"] for share in compositions[0]["shares"]},
            {"Carbon"},
        )
        self.assertEqual(
            list(response.context["charts"]),
            [f"composition-chart-{compositions[0]['id']}"],
        )
        self.assertEqual(len(response.context["data"]["properties"]), 1)


class MaterialsReviewWorkflowTests(TestCase):
    """Test the full review workflow (submit → approve/reject → withdraw) for Sample."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.moderator = User.objects.create_user(
            username="moderator",
        )
        cls.regular_user = User.objects.create_user(
            username="regular",
        )

        # Add moderator permission for Sample
        sample_ct = ContentType.objects.get_for_model(Sample)
        perm, _ = Permission.objects.get_or_create(
            codename="can_moderate_sample",
            content_type=sample_ct,
            defaults={"name": "Can moderate samples"},
        )
        cls.moderator.user_permissions.add(perm)

        with mute_signals(post_save, pre_save):
            cls.material = Material.objects.create(
                name="Test Material",
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            cls.private_sample = Sample.objects.create(
                name="Private Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PRIVATE,
            )
            cls.review_sample = Sample.objects.create(
                name="Review Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
            )

    def setUp(self):
        self.sample_ct_id = ContentType.objects.get_for_model(Sample).id

    # --- Submit for Review ---

    def test_owner_can_submit_private_sample_for_review(self):
        self.client.force_login(self.owner)
        url = reverse(
            "object_management:submit_for_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.private_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.private_sample.refresh_from_db()
        self.assertEqual(
            self.private_sample.publication_status, UserCreatedObject.STATUS_REVIEW
        )

    def test_non_owner_cannot_submit_sample_for_review(self):
        self.client.force_login(self.regular_user)
        url = reverse(
            "object_management:submit_for_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.private_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        self.private_sample.refresh_from_db()
        self.assertEqual(
            self.private_sample.publication_status, UserCreatedObject.STATUS_PRIVATE
        )

    def test_anonymous_cannot_submit_sample_for_review(self):
        url = reverse(
            "object_management:submit_for_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.private_sample.id,
            },
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/users/login/", response.url)

    # --- Withdraw from Review ---

    def test_owner_can_withdraw_sample_from_review(self):
        self.client.force_login(self.owner)
        url = reverse(
            "object_management:withdraw_from_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_PRIVATE
        )

    def test_non_owner_cannot_withdraw_sample_from_review(self):
        self.client.force_login(self.regular_user)
        url = reverse(
            "object_management:withdraw_from_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_REVIEW
        )

    # --- Approve ---

    def test_moderator_can_approve_sample(self):
        self.client.force_login(self.moderator)
        url = reverse(
            "object_management:approve_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(
                url,
                {"expected_revision": self.review_sample.content_revision},
            )
        self.assertEqual(response.status_code, 302)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_PUBLISHED
        )
        self.assertEqual(self.review_sample.approved_by, self.moderator)

    def test_regular_user_cannot_approve_sample(self):
        self.client.force_login(self.regular_user)
        url = reverse(
            "object_management:approve_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_REVIEW
        )

    def test_owner_cannot_approve_own_sample(self):
        self.client.force_login(self.owner)
        url = reverse(
            "object_management:approve_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_REVIEW
        )

    def test_approve_blocked_when_composition_has_no_measurements(self):
        """Approving a sample with an empty composition group is blocked."""
        with mute_signals(post_save, pre_save):
            sample = Sample.objects.create(
                name="Empty Composition Sample",
                material=self.material,
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
                standalone=True,
            )
            group = MaterialComponentGroup.objects.create(
                name="Placeholder Group",
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            Composition.objects.create(
                owner=self.owner,
                group=group,
                sample=sample,
            )
            # No ComponentMeasurement created for this group

        self.client.force_login(self.moderator)
        url = reverse(
            "object_management:approve_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        sample.refresh_from_db()
        self.assertEqual(sample.publication_status, UserCreatedObject.STATUS_REVIEW)

    def test_approve_succeeds_when_all_compositions_have_measurements(self):
        """Approving a sample where every composition group has measurements succeeds."""
        with mute_signals(post_save, pre_save):
            sample = Sample.objects.create(
                name="Full Composition Sample",
                material=self.material,
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
                standalone=True,
            )
            group = MaterialComponentGroup.objects.create(
                name="Filled Group",
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            component = MaterialComponent.objects.create(
                name="Test Component",
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            Composition.objects.create(
                owner=self.owner,
                group=group,
                sample=sample,
            )
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=sample,
                group=group,
                component=component,
                average=50.0,
                standard_deviation=0.0,
            )

        self.client.force_login(self.moderator)
        url = reverse(
            "object_management:approve_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(
                url, {"expected_revision": sample.content_revision}
            )
        self.assertEqual(response.status_code, 302)
        sample.refresh_from_db()
        self.assertEqual(sample.publication_status, UserCreatedObject.STATUS_PUBLISHED)

    # --- Reject ---

    def test_moderator_can_reject_sample(self):
        self.client.force_login(self.moderator)
        url = reverse(
            "object_management:reject_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_DECLINED
        )

    def test_regular_user_cannot_reject_sample(self):
        self.client.force_login(self.regular_user)
        url = reverse(
            "object_management:reject_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.review_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 403)
        self.review_sample.refresh_from_db()
        self.assertEqual(
            self.review_sample.publication_status, UserCreatedObject.STATUS_REVIEW
        )

    # --- Re-submit after rejection ---

    def test_owner_can_resubmit_declined_sample(self):
        with mute_signals(post_save, pre_save):
            self.private_sample.publication_status = UserCreatedObject.STATUS_DECLINED
            self.private_sample.save()

        self.client.force_login(self.owner)
        url = reverse(
            "object_management:submit_for_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.private_sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            response = self.client.post(url)
        self.assertEqual(response.status_code, 302)
        self.private_sample.refresh_from_db()
        self.assertEqual(
            self.private_sample.publication_status, UserCreatedObject.STATUS_REVIEW
        )


class MaterialsReviewDetailAccessTests(TestCase):
    """Test access to the review detail view for materials models."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.moderator = User.objects.create_user(
            username="moderator",
        )
        cls.other_user = User.objects.create_user(
            username="other",
        )

        sample_ct = ContentType.objects.get_for_model(Sample)
        cls.sample_ct_id = sample_ct.id
        perm, _ = Permission.objects.get_or_create(
            codename="can_moderate_sample",
            content_type=sample_ct,
            defaults={"name": "Can moderate samples"},
        )
        cls.moderator.user_permissions.add(perm)

        with mute_signals(post_save, pre_save):
            cls.material = Material.objects.create(
                name="Test Material",
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            cls.review_sample = Sample.objects.create(
                name="Review Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
            )
            cls.declined_sample = Sample.objects.create(
                name="Declined Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_DECLINED,
            )

    def _review_detail_url(self, obj):
        return reverse(
            "object_management:review_item_detail",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": obj.id,
            },
        )

    def test_owner_can_access_review_detail_for_review_sample(self):
        self.client.force_login(self.owner)
        response = self.client.get(self._review_detail_url(self.review_sample))
        self.assertEqual(response.status_code, 200)

    def test_owner_can_access_review_detail_for_declined_sample(self):
        self.client.force_login(self.owner)
        response = self.client.get(self._review_detail_url(self.declined_sample))
        self.assertEqual(response.status_code, 200)

    def test_moderator_can_access_review_detail(self):
        self.client.force_login(self.moderator)
        response = self.client.get(self._review_detail_url(self.review_sample))
        self.assertEqual(response.status_code, 200)

    def test_sample_review_detail_uses_v2_with_full_sample_context(self):
        self.client.force_login(self.moderator)

        response = self.client.get(self._review_detail_url(self.review_sample))

        self.assertTemplateUsed(response, "materials/sample_detail_v2.html")
        self.assertContains(response, 'class="sdv2"')
        self.assertContains(response, 'id="review-panel"')
        self.assertContains(response, self.review_sample.name)
        self.assertIn("display_compositions", response.context)
        self.assertIn("property_values", response.context)

    def test_non_owner_non_moderator_cannot_access_review_detail(self):
        self.client.force_login(self.other_user)
        response = self.client.get(self._review_detail_url(self.review_sample))
        self.assertEqual(response.status_code, 403)

    def test_anonymous_is_redirected_to_login_for_review_detail(self):
        url = self._review_detail_url(self.review_sample)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"{settings.LOGIN_URL}?next={url}")


class SampleDetailTemplateReviewUITests(TestCase):
    """Test that the sample detail template shows review UI elements correctly."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.reviewer = User.objects.create_user(
            username="reviewer",
        )

        with mute_signals(post_save, pre_save):
            cls.material = Material.objects.create(
                name="Test Material",
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            cls.private_sample = Sample.objects.create(
                name="Private Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PRIVATE,
            )
            cls.review_sample = Sample.objects.create(
                name="Review Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
            )
            cls.published_sample = Sample.objects.create(
                name="Published Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )

    def test_private_sample_shows_submit_for_review_button_for_owner(self):
        self.client.force_login(self.owner)
        url = reverse("sample-detail", kwargs={"pk": self.private_sample.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Submit for review")

    def test_review_sample_shows_review_view_link_for_owner(self):
        self.client.force_login(self.owner)
        url = reverse("sample-detail", kwargs={"pk": self.review_sample.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review view")

    def test_review_sample_shows_review_activity_when_feedback_exists(self):
        ReviewAction.objects.create(
            content_type=ContentType.objects.get_for_model(Sample),
            object_id=self.review_sample.pk,
            action=ReviewAction.ACTION_SUBMITTED,
            user=self.owner,
        )
        ReviewAction.objects.create(
            content_type=ContentType.objects.get_for_model(Sample),
            object_id=self.review_sample.pk,
            action=ReviewAction.ACTION_COMMENT,
            comment="Please clarify the sampling date.",
            user=self.reviewer,
        )

        self.client.force_login(self.owner)
        url = reverse("sample-detail", kwargs={"pk": self.review_sample.pk})
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review activity")

    def test_owned_sample_list_shows_review_activity_badge_when_feedback_exists(self):
        ReviewAction.objects.create(
            content_type=ContentType.objects.get_for_model(Sample),
            object_id=self.review_sample.pk,
            action=ReviewAction.ACTION_SUBMITTED,
            user=self.owner,
        )
        ReviewAction.objects.create(
            content_type=ContentType.objects.get_for_model(Sample),
            object_id=self.review_sample.pk,
            action=ReviewAction.ACTION_COMMENT,
            comment="Needs one more source.",
            user=self.reviewer,
        )

        self.client.force_login(self.owner)
        response = self.client.get(reverse("sample-list-owned"), {"scope": "private"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review activity")

    def test_published_sample_does_not_show_submit_button(self):
        self.client.force_login(self.owner)
        url = reverse("sample-detail", kwargs={"pk": self.published_sample.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Submit for Review")

    def test_sample_detail_uses_retired_v2_surface_directly(self):
        self.client.force_login(self.owner)
        url = reverse("sample-detail", kwargs={"pk": self.private_sample.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        template_names = [t.name for t in response.templates]
        self.assertIn("materials/sample_detail_v2.html", template_names)
        self.assertNotIn("detail_with_options.html", template_names)

    def test_sample_detail_uses_series_image_when_sample_image_missing(self):
        with mute_signals(post_save, pre_save):
            series = SampleSeries.objects.create(
                name="Series With Image",
                material=self.material,
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
                image="materials_sampleseries/detail-series-image.jpg",
            )
            sample = Sample.objects.create(
                name="Sample Without Own Image",
                material=self.material,
                series=series,
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_PRIVATE,
            )

        self.client.force_login(self.owner)
        response = self.client.get(reverse("sample-detail", kwargs={"pk": sample.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "materials_sampleseries/detail-series-image.jpg")
        self.assertContains(response, "Showing the image from the linked sample series")


class SampleSeriesDetailTemplateReviewUITests(TestCase):
    """Test that the sample series detail template shows review UI elements."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )

        with mute_signals(post_save, pre_save):
            cls.material = Material.objects.create(
                name="Test Material",
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            cls.private_series = SampleSeries.objects.create(
                name="Private Series",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PRIVATE,
            )
            cls.review_series = SampleSeries.objects.create(
                name="Review Series",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
            )

    def test_private_series_shows_submit_button_for_owner(self):
        self.client.force_login(self.owner)
        url = reverse("sampleseries-detail", kwargs={"pk": self.private_series.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Submit for review")

    def test_review_series_shows_review_activity_link_for_owner(self):
        self.client.force_login(self.owner)
        url = reverse("sampleseries-detail", kwargs={"pk": self.review_series.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Review activity")

    def test_series_detail_extends_detail_v2(self):
        self.client.force_login(self.owner)
        url = reverse("sampleseries-detail", kwargs={"pk": self.private_series.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        template_names = [t.name for t in response.templates]
        self.assertIn("detail_v2.html", template_names)


class MaterialsReviewDashboardTests(TestCase):
    """Test that materials models appear correctly in the review dashboard."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.staff = User.objects.create_user(username="staff", is_staff=True)
        cls.moderator = User.objects.create_user(
            username="moderator",
        )

        sample_ct = ContentType.objects.get_for_model(Sample)
        perm, _ = Permission.objects.get_or_create(
            codename="can_moderate_sample",
            content_type=sample_ct,
            defaults={"name": "Can moderate samples"},
        )
        cls.moderator.user_permissions.add(perm)
        # The staff flag alone does not enter the review queue; this persona
        # needs the moderation capability like any other reviewer.
        cls.staff.user_permissions.add(perm)

        with mute_signals(post_save, pre_save):
            cls.material = Material.objects.create(
                name="Test Material",
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )
            cls.review_sample = Sample.objects.create(
                name="Dashboard Review Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_REVIEW,
            )
            cls.private_sample = Sample.objects.create(
                name="Dashboard Private Sample",
                material=cls.material,
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PRIVATE,
            )

    def test_review_sample_appears_in_dashboard_for_staff(self):
        self.client.force_login(self.staff)
        url = reverse("object_management:review_dashboard")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        review_items = list(response.context["review_items"])
        item_names = [item.name for item in review_items]
        self.assertIn("Dashboard Review Sample", item_names)

    def test_private_sample_not_in_dashboard(self):
        self.client.force_login(self.staff)
        url = reverse("object_management:review_dashboard")
        response = self.client.get(url)
        review_items = list(response.context["review_items"])
        item_names = [item.name for item in review_items]
        self.assertNotIn("Dashboard Private Sample", item_names)

    def test_moderator_sees_review_sample_in_dashboard(self):
        self.client.force_login(self.moderator)
        url = reverse("object_management:review_dashboard")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        review_items = list(response.context["review_items"])
        sample_items = [item for item in review_items if isinstance(item, Sample)]
        self.assertTrue(len(sample_items) > 0)

    def test_filter_dashboard_by_sample_model_type(self):
        self.client.force_login(self.staff)
        sample_ct = ContentType.objects.get_for_model(Sample)
        url = reverse("object_management:review_dashboard")
        response = self.client.get(url, {"model_type": sample_ct.id})
        self.assertEqual(response.status_code, 200)
        review_items = list(response.context["review_items"])
        for item in review_items:
            self.assertIsInstance(item, Sample)


class ReviewActionLoggingTests(TestCase):
    """Test that review actions create audit log entries."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="owner",
        )
        cls.moderator = User.objects.create_user(
            username="moderator",
        )

        sample_ct = ContentType.objects.get_for_model(Sample)
        perm, _ = Permission.objects.get_or_create(
            codename="can_moderate_sample",
            content_type=sample_ct,
            defaults={"name": "Can moderate samples"},
        )
        cls.moderator.user_permissions.add(perm)

        with mute_signals(post_save, pre_save):
            cls.material = Material.objects.create(
                name="Test Material",
                owner=cls.owner,
                publication_status=UserCreatedObject.STATUS_PUBLISHED,
            )

    def setUp(self):
        self.sample_ct_id = ContentType.objects.get_for_model(Sample).id
        with mute_signals(post_save, pre_save):
            self.sample = Sample.objects.create(
                name="Log Test Sample",
                material=self.material,
                owner=self.owner,
                publication_status=UserCreatedObject.STATUS_PRIVATE,
            )

    def test_submit_creates_review_action_log(self):
        self.client.force_login(self.owner)
        url = reverse(
            "object_management:submit_for_review",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            self.client.post(url)

        logs = ReviewAction.for_object(self.sample)
        self.assertTrue(logs.filter(action=ReviewAction.ACTION_SUBMITTED).exists())

    def test_approve_creates_review_action_log(self):
        with mute_signals(post_save, pre_save):
            self.sample.publication_status = UserCreatedObject.STATUS_REVIEW
            self.sample.save()

        self.client.force_login(self.moderator)
        url = reverse(
            "object_management:approve_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            self.client.post(url, {"expected_revision": self.sample.content_revision})

        logs = ReviewAction.for_object(self.sample)
        self.assertTrue(logs.filter(action=ReviewAction.ACTION_APPROVED).exists())

    def test_reject_creates_review_action_log(self):
        with mute_signals(post_save, pre_save):
            self.sample.publication_status = UserCreatedObject.STATUS_REVIEW
            self.sample.save()

        self.client.force_login(self.moderator)
        url = reverse(
            "object_management:reject_item",
            kwargs={
                "content_type_id": self.sample_ct_id,
                "object_id": self.sample.id,
            },
        )
        with mute_signals(post_save, pre_save):
            self.client.post(url)

        logs = ReviewAction.for_object(self.sample)
        self.assertTrue(logs.filter(action=ReviewAction.ACTION_REJECTED).exists())


# ----------- Detail view enrichment -----------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class MaterialsDetailViewEnrichmentTestCase(ViewWithPermissionsTestCase):
    """Content tests for the sectioned materials detail pages (all except Sample)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.category = MaterialCategory.objects.create(
            owner=cls.owner,
            name="Published Category",
            publication_status="published",
            description="Category description text.",
        )
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Published Material",
            abbreviation="PM",
            publication_status="published",
            description="Material description text.",
        )
        cls.material.categories.add(cls.category)
        cls.other_private_material = Material.objects.create(
            owner=cls.outsider,
            name="Outsider Private Material",
            publication_status="private",
        )
        cls.other_private_material.categories.add(cls.category)

        cls.series = SampleSeries.objects.create(
            owner=cls.owner,
            name="Published Series",
            material=cls.material,
            publication_status="published",
        )
        cls.distribution = TemporalDistribution.objects.create(
            owner=cls.owner, name="Seasonal", publication_status="published"
        )
        cls.timestep = Timestep.objects.create(
            owner=cls.owner, name="Spring", distribution=cls.distribution
        )
        cls.series.add_temporal_distribution(cls.distribution)
        cls.series.samples.update(publication_status="published")

        cls.standalone_sample = Sample.objects.create(
            owner=cls.owner,
            name="Published Standalone Sample",
            material=cls.material,
            publication_status="published",
            standalone=True,
        )
        cls.private_sample = Sample.objects.create(
            owner=cls.outsider,
            name="Outsider Private Sample",
            material=cls.material,
            publication_status="private",
        )

        cls.basis_component = MaterialComponent.objects.create(
            owner=cls.owner, name="Dry Matter", publication_status="published"
        )
        cls.canonical_component = MaterialComponent.objects.create(
            owner=cls.owner, name="Total Solids", publication_status="published"
        )
        cls.component = MaterialComponent.objects.create(
            owner=cls.owner,
            name="Published Component",
            abbreviation="PC",
            publication_status="published",
            description="Component description text.",
            basis_component=cls.basis_component,
            comparable_component=cls.canonical_component,
        )
        cls.component.categories.add(cls.category)

        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Published Group",
            publication_status="published",
            description="Group description text.",
        )
        cls.percent_unit = Unit.objects.filter(name="%").first()
        if cls.percent_unit is None:
            cls.percent_unit = Unit.objects.create(
                owner=cls.owner, name="%", symbol="percent"
            )
        cls.measurement = ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.standalone_sample,
            group=cls.group,
            component=cls.component,
            unit=cls.percent_unit,
            average=Decimal("42.5"),
            publication_status="published",
        )

        cls.property_group = MaterialPropertyGroup.objects.create(
            owner=cls.owner, name="Physical", publication_status="published"
        )
        cls.canonical_property = MaterialProperty.objects.create(
            owner=cls.owner, name="Canonical Property", publication_status="published"
        )
        cls.material_property = MaterialProperty.objects.create(
            owner=cls.owner,
            name="Published Property",
            abbreviation="PP",
            publication_status="published",
            group=cls.property_group,
            aggregation_kind="mass_related",
            default_basis_component=cls.basis_component,
            comparable_property=cls.canonical_property,
            description="Property description text.",
        )
        cls.material_property.allowed_units.add(cls.percent_unit)

        cls.method = AnalyticalMethod.objects.create(
            owner=cls.owner,
            name="Published Method",
            publication_status="published",
            technique="ICP-OES",
            standard="DIN EN 15936",
            instrument_type="Spectrometer",
            lower_detection_limit="0.5 mg/kg",
            ontology_uri="http://example.org/ontology/CHMO_0001234",
            description="Method description text.",
        )
        cls.property_value = MaterialPropertyValue.objects.create(
            owner=cls.owner,
            sample=cls.standalone_sample,
            property=cls.material_property,
            unit=cls.percent_unit,
            analytical_method=cls.method,
            average=Decimal("7.5"),
            publication_status="published",
        )

    def get_detail(self, url_name, obj):
        return self.client.get(reverse(url_name, kwargs={"pk": obj.pk}))

    # -- Shared sectioned layout ---------------------------------------------------------

    def test_detail_pages_use_sectioned_layout(self):
        cases = [
            ("materialcategory-detail", self.category),
            ("material-detail", self.material),
            ("materialcomponent-detail", self.component),
            ("materialcomponentgroup-detail", self.group),
            ("materialproperty-detail", self.material_property),
            ("analyticalmethod-detail", self.method),
            ("sampleseries-detail", self.series),
        ]
        for url_name, obj in cases:
            with self.subTest(url_name=url_name):
                response = self.get_detail(url_name, obj)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "sdv2-hero-title")

    # -- MaterialCategory ----------------------------------------------------------------

    def test_category_detail_lists_materials_and_components(self):
        response = self.get_detail("materialcategory-detail", self.category)
        self.assertContains(response, self.material.name)
        self.assertContains(
            response, reverse("material-detail", kwargs={"pk": self.material.pk})
        )
        self.assertContains(response, self.component.name)
        self.assertContains(
            response,
            reverse("materialcomponent-detail", kwargs={"pk": self.component.pk}),
        )

    def test_category_detail_links_components_to_filtered_list(self):
        response = self.get_detail("materialcategory-detail", self.category)
        list_url = f"{reverse('materialcomponent-list')}?category={self.category.pk}"

        self.assertEqual(response.context["related_components_list_url"], list_url)
        self.assertEqual(response.context["related_components_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, self.component.name)

    def test_category_detail_hides_private_materials_of_other_users(self):
        response = self.get_detail("materialcategory-detail", self.category)
        self.assertNotContains(response, self.other_private_material.name)

    def test_category_detail_empty_state(self):
        empty_category = MaterialCategory.objects.create(
            owner=self.owner, name="Empty Category", publication_status="published"
        )
        response = self.get_detail("materialcategory-detail", empty_category)
        self.assertContains(response, "sdv2-empty")

    # -- Material -------------------------------------------------------------------------

    def test_material_detail_shows_abbreviation_and_categories(self):
        response = self.get_detail("material-detail", self.material)
        self.assertContains(response, "PM")
        self.assertContains(response, self.category.name)
        self.assertContains(
            response,
            reverse("materialcategory-detail", kwargs={"pk": self.category.pk}),
        )

    def test_material_detail_shows_related_samples_and_series(self):
        response = self.get_detail("material-detail", self.material)
        self.assertContains(response, self.series.name)
        self.assertContains(
            response,
            reverse("sampleseries-detail", kwargs={"pk": self.series.pk}),
        )
        self.assertContains(response, self.standalone_sample.name)
        self.assertContains(
            response,
            reverse("sample-detail", kwargs={"pk": self.standalone_sample.pk}),
        )

    def test_material_detail_links_series_to_filtered_list(self):
        response = self.get_detail("material-detail", self.material)
        list_url = f"{reverse('sampleseries-list')}?material={self.material.pk}"

        self.assertEqual(response.context["related_series_list_url"], list_url)
        self.assertEqual(response.context["related_series_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, self.series.name)

    def test_material_detail_view_all_counts_only_published_samples(self):
        material = Material.objects.create(
            owner=self.owner,
            name="Material With Private Sample",
            publication_status="published",
        )
        published_sample = Sample.objects.create(
            owner=self.owner,
            name="Published Related Sample",
            material=material,
            publication_status="published",
        )
        private_sample = Sample.objects.create(
            owner=self.owner,
            name="Owner Private Sample",
            material=material,
            publication_status="private",
        )
        self.client.force_login(self.owner)

        response = self.get_detail("material-detail", material)

        self.assertContains(response, published_sample.name)
        self.assertContains(response, private_sample.name)
        self.assertContains(response, "View all 1 published")
        self.assertNotContains(response, "View all 2")

    def test_material_detail_hides_private_related_objects(self):
        response = self.get_detail("material-detail", self.material)
        self.assertNotContains(response, self.private_sample.name)

    def test_material_detail_empty_state(self):
        empty_material = Material.objects.create(
            owner=self.owner, name="Empty Material", publication_status="published"
        )
        response = self.get_detail("material-detail", empty_material)
        self.assertContains(response, "sdv2-empty")

    # -- MaterialComponent ----------------------------------------------------------------

    def test_component_detail_shows_classification_fields(self):
        response = self.get_detail("materialcomponent-detail", self.component)
        self.assertContains(response, "PC")
        self.assertContains(response, self.category.name)
        self.assertContains(response, self.basis_component.name)
        self.assertContains(
            response,
            reverse("materialcomponent-detail", kwargs={"pk": self.basis_component.pk}),
        )
        self.assertContains(response, self.canonical_component.name)
        self.assertContains(
            response,
            reverse(
                "materialcomponent-detail",
                kwargs={"pk": self.canonical_component.pk},
            ),
        )

    def test_component_detail_links_derived_components_to_filtered_list(self):
        derived = MaterialComponent.objects.create(
            owner=self.owner,
            name="Derived Component",
            publication_status="published",
            basis_component=self.component,
        )
        response = self.get_detail("materialcomponent-detail", self.component)
        list_url = (
            f"{reverse('materialcomponent-list')}?basis_component={self.component.pk}"
        )

        self.assertEqual(response.context["derived_components_list_url"], list_url)
        self.assertEqual(response.context["derived_components_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, derived.name)

    def test_component_detail_links_comparable_components_to_filtered_list(self):
        comparable = MaterialComponent.objects.create(
            owner=self.owner,
            name="Comparable Component",
            publication_status="published",
            comparable_component=self.component,
        )
        response = self.get_detail("materialcomponent-detail", self.component)
        list_url = (
            f"{reverse('materialcomponent-list')}?"
            f"comparable_component={self.component.pk}"
        )

        self.assertEqual(response.context["comparable_variants_list_url"], list_url)
        self.assertEqual(response.context["comparable_variants_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, comparable.name)

    def test_component_detail_links_groups_to_filtered_list(self):
        response = self.get_detail("materialcomponent-detail", self.component)
        list_url = (
            f"{reverse('materialcomponentgroup-list')}?component={self.component.pk}"
        )

        self.assertEqual(response.context["related_groups_list_url"], list_url)
        self.assertEqual(response.context["related_groups_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, self.group.name)

    def test_component_detail_hides_private_basis_and_canonical_components_for_anonymous(
        self,
    ):
        private_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Private Basis Component",
            publication_status="private",
        )
        private_canonical = MaterialComponent.objects.create(
            owner=self.owner,
            name="Private Canonical Component",
            publication_status="private",
        )
        component = MaterialComponent.objects.create(
            owner=self.owner,
            name="Published Component With Private References",
            publication_status="published",
            basis_component=private_basis,
            comparable_component=private_canonical,
        )

        response = self.get_detail("materialcomponent-detail", component)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, private_basis.name)
        self.assertNotContains(response, private_canonical.name)

    def test_component_detail_shows_private_basis_and_canonical_components_for_owner(
        self,
    ):
        private_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Owner Private Basis Component",
            publication_status="private",
        )
        private_canonical = MaterialComponent.objects.create(
            owner=self.owner,
            name="Owner Private Canonical Component",
            publication_status="private",
        )
        component = MaterialComponent.objects.create(
            owner=self.owner,
            name="Owner Published Component With Private References",
            publication_status="published",
            basis_component=private_basis,
            comparable_component=private_canonical,
        )
        self.client.force_login(self.owner)

        response = self.get_detail("materialcomponent-detail", component)

        self.assertContains(response, private_basis.name)
        self.assertContains(response, private_canonical.name)

    def test_component_moderator_does_not_see_private_classification_references(
        self,
    ):
        private_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Private Basis Component",
            publication_status="private",
        )
        private_canonical = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Private Canonical Component",
            publication_status="private",
        )
        component = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Published Component With Private References",
            publication_status="published",
            basis_component=private_basis,
            comparable_component=private_canonical,
        )
        permission = Permission.objects.get(codename="can_moderate_materialcomponent")
        self.member.user_permissions.add(permission)
        self.client.force_login(self.member)

        response = self.get_detail("materialcomponent-detail", component)

        self.assertIsNone(response.context["basis_component"])
        self.assertIsNone(response.context["canonical_component"])
        self.assertNotContains(response, private_basis.name)
        self.assertNotContains(response, private_canonical.name)

    def test_component_moderator_sees_review_classification_references(self):
        review_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Review Basis Component",
            publication_status="review",
        )
        review_canonical = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Review Canonical Component",
            publication_status="review",
        )
        component = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Published Component With Review References",
            publication_status="published",
            basis_component=review_basis,
            comparable_component=review_canonical,
        )
        permission = Permission.objects.get(codename="can_moderate_materialcomponent")
        self.member.user_permissions.add(permission)
        self.client.force_login(self.member)

        response = self.get_detail("materialcomponent-detail", component)

        self.assertEqual(response.context["basis_component"], review_basis)
        self.assertEqual(response.context["canonical_component"], review_canonical)

    def test_property_moderator_does_not_see_private_references(self):
        private_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Moderator Private Property Basis Component",
            publication_status="private",
        )
        private_canonical = MaterialProperty.objects.create(
            owner=self.owner,
            name="Moderator Private Canonical Property",
            publication_status="private",
        )
        prop = MaterialProperty.objects.create(
            owner=self.owner,
            name="Moderator Published Property With Private References",
            publication_status="published",
            default_basis_component=private_basis,
            comparable_property=private_canonical,
        )
        for codename in (
            "can_moderate_materialcomponent",
            "can_moderate_materialproperty",
        ):
            self.member.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(self.member)

        response = self.get_detail("materialproperty-detail", prop)

        self.assertIsNone(response.context["basis_component"])
        self.assertIsNone(response.context["canonical_property"])
        self.assertNotContains(response, private_basis.name)
        self.assertNotContains(response, private_canonical.name)

    def test_component_detail_hides_private_derived_and_comparable_components_for_anonymous(
        self,
    ):
        private_derived = MaterialComponent.objects.create(
            owner=self.outsider,
            name="Outsider Private Derived Component",
            publication_status="private",
            basis_component=self.component,
        )
        private_comparable = MaterialComponent.objects.create(
            owner=self.outsider,
            name="Outsider Private Comparable Component",
            publication_status="private",
            comparable_component=self.component,
        )

        response = self.get_detail("materialcomponent-detail", self.component)

        self.assertNotContains(response, private_derived.name)
        self.assertNotContains(response, private_comparable.name)

    def test_component_moderator_sees_review_derived_and_comparable_components(
        self,
    ):
        review_derived = MaterialComponent.objects.create(
            owner=self.outsider,
            name="Moderator Outsider Review Derived Component",
            publication_status="review",
            basis_component=self.component,
        )
        review_comparable = MaterialComponent.objects.create(
            owner=self.outsider,
            name="Moderator Outsider Review Comparable Component",
            publication_status="review",
            comparable_component=self.component,
        )
        permission = Permission.objects.get(codename="can_moderate_materialcomponent")
        self.member.user_permissions.add(permission)
        self.client.force_login(self.member)

        response = self.get_detail("materialcomponent-detail", self.component)

        self.assertContains(response, review_derived.name)
        self.assertContains(response, review_comparable.name)

    def test_material_review_detail_includes_related_samples(self):
        review_material = Material.objects.create(
            owner=self.owner,
            name="Material With Review Context",
            publication_status="review",
        )
        review_sample = Sample.objects.create(
            owner=self.owner,
            name="Published Sample In Review Material",
            material=review_material,
            publication_status="published",
        )
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse(
                "object_management:review_item_detail",
                kwargs={
                    "content_type_id": ContentType.objects.get_for_model(Material).pk,
                    "object_id": review_material.pk,
                },
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Material: {review_material.name}")
        self.assertContains(response, review_sample.name)

    def test_component_review_detail_includes_related_samples(self):
        review_component = MaterialComponent.objects.create(
            owner=self.owner,
            name="Component With Review Context",
            publication_status="review",
        )
        ComponentMeasurement.objects.create(
            owner=self.owner,
            sample=self.standalone_sample,
            group=self.group,
            component=review_component,
            unit=self.percent_unit,
            average=Decimal("12.5"),
            publication_status="published",
        )
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse(
                "object_management:review_item_detail",
                kwargs={
                    "content_type_id": ContentType.objects.get_for_model(
                        MaterialComponent
                    ).pk,
                    "object_id": review_component.pk,
                },
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Component: {review_component.name}")
        self.assertContains(response, self.standalone_sample.name)

    def test_component_group_review_detail_includes_related_samples(self):
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse(
                "object_management:review_item_detail",
                kwargs={
                    "content_type_id": ContentType.objects.get_for_model(
                        MaterialComponentGroup
                    ).pk,
                    "object_id": self.group.pk,
                },
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.standalone_sample.name)

    def test_component_detail_shows_groups_measured_in(self):
        response = self.get_detail("materialcomponent-detail", self.component)
        self.assertContains(response, self.group.name)
        self.assertContains(
            response,
            reverse("materialcomponentgroup-detail", kwargs={"pk": self.group.pk}),
        )

    # -- MaterialComponentGroup -----------------------------------------------------------

    def test_componentgroup_detail_shows_components_and_samples(self):
        response = self.get_detail("materialcomponentgroup-detail", self.group)
        self.assertContains(response, self.component.name)
        self.assertContains(
            response,
            reverse("materialcomponent-detail", kwargs={"pk": self.component.pk}),
        )
        self.assertContains(response, self.standalone_sample.name)

    def test_componentgroup_detail_links_components_to_filtered_list(self):
        response = self.get_detail("materialcomponentgroup-detail", self.group)
        list_url = (
            f"{reverse('materialcomponent-list')}?component_group={self.group.pk}"
        )

        self.assertEqual(response.context["related_components_list_url"], list_url)
        self.assertEqual(response.context["related_components_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, self.component.name)

    def test_component_group_detail_links_to_filtered_sample_list(self):
        response = self.get_detail("materialcomponentgroup-detail", self.group)

        self.assertContains(response, f"?component_group={self.group.pk}")

    def test_componentgroup_detail_empty_state(self):
        empty_group = MaterialComponentGroup.objects.create(
            owner=self.owner, name="Empty Group", publication_status="published"
        )
        response = self.get_detail("materialcomponentgroup-detail", empty_group)
        self.assertContains(response, "sdv2-empty")

    # -- MaterialProperty -----------------------------------------------------------------

    def test_property_detail_shows_classification_fields(self):
        response = self.get_detail("materialproperty-detail", self.material_property)
        self.assertContains(response, "PP")
        self.assertContains(response, self.property_group.name)
        self.assertContains(response, "Mass-related")
        self.assertContains(response, self.basis_component.name)
        self.assertContains(
            response,
            reverse(
                "materialcomponent-detail",
                kwargs={"pk": self.basis_component.pk},
            ),
        )
        self.assertContains(response, self.canonical_property.name)
        self.assertContains(
            response,
            reverse(
                "materialproperty-detail",
                kwargs={"pk": self.canonical_property.pk},
            ),
        )
        self.assertContains(response, self.percent_unit.name)

    def test_property_detail_links_comparable_properties_to_filtered_list(self):
        comparable = MaterialProperty.objects.create(
            owner=self.owner,
            name="Comparable Property",
            publication_status="published",
            comparable_property=self.material_property,
        )
        response = self.get_detail("materialproperty-detail", self.material_property)
        list_url = (
            f"{reverse('materialproperty-list')}?"
            f"comparable_property={self.material_property.pk}"
        )

        self.assertEqual(response.context["comparable_variants_list_url"], list_url)
        self.assertEqual(response.context["comparable_variants_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, comparable.name)

    def test_property_detail_hides_private_basis_and_canonical_property_for_anonymous(
        self,
    ):
        private_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Private Property Basis Component",
            publication_status="private",
        )
        private_canonical = MaterialProperty.objects.create(
            owner=self.owner,
            name="Private Canonical Property",
            publication_status="private",
        )
        material_property = MaterialProperty.objects.create(
            owner=self.owner,
            name="Published Property With Private References",
            publication_status="published",
            default_basis_component=private_basis,
            comparable_property=private_canonical,
        )

        response = self.get_detail("materialproperty-detail", material_property)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, private_basis.name)
        self.assertNotContains(response, private_canonical.name)

    def test_property_detail_shows_private_basis_and_canonical_property_for_owner(
        self,
    ):
        private_basis = MaterialComponent.objects.create(
            owner=self.owner,
            name="Owner Private Property Basis Component",
            publication_status="private",
        )
        private_canonical = MaterialProperty.objects.create(
            owner=self.owner,
            name="Owner Private Canonical Property",
            publication_status="private",
        )
        material_property = MaterialProperty.objects.create(
            owner=self.owner,
            name="Owner Published Property With Private References",
            publication_status="published",
            default_basis_component=private_basis,
            comparable_property=private_canonical,
        )
        self.client.force_login(self.owner)

        response = self.get_detail("materialproperty-detail", material_property)

        self.assertContains(response, private_basis.name)
        self.assertContains(response, private_canonical.name)

    # -- AnalyticalMethod -----------------------------------------------------------------

    def test_method_detail_shows_all_fields(self):
        response = self.get_detail("analyticalmethod-detail", self.method)
        self.assertContains(response, "ICP-OES")
        self.assertContains(response, "DIN EN 15936")
        self.assertContains(response, "Spectrometer")
        self.assertContains(response, "0.5 mg/kg")
        self.assertContains(response, self.method.ontology_uri)

    def test_method_detail_shows_related_samples(self):
        response = self.get_detail("analyticalmethod-detail", self.method)
        self.assertContains(response, self.standalone_sample.name)
        self.assertContains(
            response,
            reverse("sample-detail", kwargs={"pk": self.standalone_sample.pk}),
        )

    def test_method_detail_links_samples_to_filtered_list(self):
        response = self.get_detail("analyticalmethod-detail", self.method)
        list_url = f"{reverse('sample-list')}?analytical_method={self.method.pk}"

        self.assertEqual(response.context["related_samples_list_url"], list_url)
        self.assertEqual(response.context["related_samples_published_total"], 1)
        filtered_response = self.client.get(list_url)

        self.assertEqual(filtered_response.status_code, 200)
        self.assertContains(filtered_response, self.standalone_sample.name)

    # -- SampleSeries ---------------------------------------------------------------------

    def test_sampleseries_detail_shows_material_and_distributions(self):
        response = self.get_detail("sampleseries-detail", self.series)
        self.assertContains(response, self.material.name)
        self.assertContains(
            response, reverse("material-detail", kwargs={"pk": self.material.pk})
        )
        self.assertContains(response, self.distribution.name)
        series_sample = self.series.samples.first()
        self.assertContains(
            response,
            reverse("sample-detail", kwargs={"pk": series_sample.pk}),
        )

    # -- Large related collections --------------------------------------------------------
    # Detail pages must cap related-record lists at DETAIL_RELATED_LIMIT so that
    # objects with thousands of related records do not blow up rendering.

    def test_category_detail_caps_related_materials(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            material = Material.objects.create(
                owner=self.owner,
                name=f"Bulk Material {i:02d}",
                publication_status="published",
            )
            material.categories.add(self.category)
        response = self.get_detail("materialcategory-detail", self.category)
        expected_total = DETAIL_RELATED_LIMIT + 6  # bulk materials + cls.material
        self.assertEqual(response.context["related_materials_total"], expected_total)
        self.assertEqual(
            len(response.context["related_materials"]), DETAIL_RELATED_LIMIT
        )
        self.assertContains(response, f"View all {expected_total}")
        self.assertContains(response, f"category={self.category.pk}")

    def test_category_detail_caps_related_components(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            component = MaterialComponent.objects.create(
                owner=self.owner,
                name=f"Bulk Component {i:02d}",
                publication_status="published",
            )
            component.categories.add(self.category)
        response = self.get_detail("materialcategory-detail", self.category)
        expected_total = DETAIL_RELATED_LIMIT + 6  # bulk components + cls.component
        self.assertEqual(response.context["related_components_total"], expected_total)
        self.assertEqual(
            len(response.context["related_components"]), DETAIL_RELATED_LIMIT
        )
        self.assertContains(response, "more not shown")

    def test_material_detail_caps_related_series(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            SampleSeries.objects.create(
                owner=self.owner,
                name=f"Bulk Series {i:02d}",
                material=self.material,
                publication_status="published",
            )
        response = self.get_detail("material-detail", self.material)
        expected_total = DETAIL_RELATED_LIMIT + 6  # bulk series + cls.series
        self.assertEqual(response.context["related_series_total"], expected_total)
        self.assertEqual(len(response.context["related_series"]), DETAIL_RELATED_LIMIT)
        self.assertContains(response, "more not shown")

    def test_component_detail_caps_related_groups(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            group = MaterialComponentGroup.objects.create(
                owner=self.owner,
                name=f"Bulk Group {i:02d}",
                publication_status="published",
            )
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=self.standalone_sample,
                group=group,
                component=self.component,
                unit=self.percent_unit,
                average=Decimal("1.0"),
                publication_status="published",
            )
        response = self.get_detail("materialcomponent-detail", self.component)
        expected_total = DETAIL_RELATED_LIMIT + 6  # bulk groups + cls.group
        self.assertEqual(response.context["related_groups_total"], expected_total)
        self.assertEqual(len(response.context["related_groups"]), DETAIL_RELATED_LIMIT)
        self.assertContains(response, "more not shown")

    def test_component_detail_caps_comparable_variants(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            MaterialComponent.objects.create(
                owner=self.owner,
                name=f"Variant {i:02d}",
                publication_status="published",
                comparable_component=self.component,
            )
        response = self.get_detail("materialcomponent-detail", self.component)
        self.assertEqual(
            response.context["comparable_variants_total"], DETAIL_RELATED_LIMIT + 5
        )
        self.assertEqual(
            len(response.context["comparable_variants"]), DETAIL_RELATED_LIMIT
        )
        self.assertContains(response, "and 5 more")

    def test_componentgroup_detail_caps_related_components(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            component = MaterialComponent.objects.create(
                owner=self.owner,
                name=f"Bulk Component {i:02d}",
                publication_status="published",
            )
            ComponentMeasurement.objects.create(
                owner=self.owner,
                sample=self.standalone_sample,
                group=self.group,
                component=component,
                unit=self.percent_unit,
                average=Decimal("1.0"),
                publication_status="published",
            )
        response = self.get_detail("materialcomponentgroup-detail", self.group)
        expected_total = DETAIL_RELATED_LIMIT + 6  # bulk components + cls.component
        self.assertEqual(response.context["related_components_total"], expected_total)
        self.assertEqual(
            len(response.context["related_components"]), DETAIL_RELATED_LIMIT
        )
        self.assertContains(response, "more not shown")

    def test_property_detail_caps_comparable_variants(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            MaterialProperty.objects.create(
                owner=self.owner,
                name=f"Variant {i:02d}",
                publication_status="published",
                comparable_property=self.material_property,
            )
        response = self.get_detail("materialproperty-detail", self.material_property)
        self.assertEqual(
            response.context["comparable_variants_total"], DETAIL_RELATED_LIMIT + 5
        )
        self.assertEqual(
            len(response.context["comparable_variants"]), DETAIL_RELATED_LIMIT
        )
        self.assertContains(response, "and 5 more")

    def test_method_detail_caps_related_samples(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            sample = Sample.objects.create(
                owner=self.owner,
                name=f"Method Sample {i:02d}",
                material=self.material,
                publication_status="published",
            )
            MaterialPropertyValue.objects.create(
                owner=self.owner,
                sample=sample,
                property=self.material_property,
                unit=self.percent_unit,
                analytical_method=self.method,
                average=Decimal("1.0"),
                publication_status="published",
            )
        response = self.get_detail("analyticalmethod-detail", self.method)
        expected_total = (
            DETAIL_RELATED_LIMIT + 6
        )  # bulk samples + cls.standalone_sample
        self.assertEqual(response.context["related_samples_total"], expected_total)
        self.assertEqual(len(response.context["related_samples"]), DETAIL_RELATED_LIMIT)
        self.assertContains(response, "more not shown")

    def test_series_detail_caps_samples_per_distribution(self):
        for i in range(DETAIL_RELATED_LIMIT + 5):
            Sample.objects.create(
                owner=self.owner,
                name=f"Seasonal Sample {i:02d}",
                material=self.material,
                series=self.series,
                timestep=self.timestep,
                publication_status="published",
            )
        Sample.objects.create(
            owner=self.outsider,
            name="Hidden Private Sample",
            material=self.material,
            series=self.series,
            timestep=self.timestep,
            publication_status="private",
        )
        response = self.get_detail("sampleseries-detail", self.series)
        entry = next(
            d
            for d in response.context["distributions"]
            if d["name"] == self.distribution.name
        )
        # +1 for the sample auto-created by add_temporal_distribution
        self.assertEqual(entry["total"], DETAIL_RELATED_LIMIT + 6)
        self.assertEqual(len(entry["samples"]), DETAIL_RELATED_LIMIT)
        self.assertEqual(entry["more"], 6)
        self.assertNotContains(response, "Hidden Private Sample")
        self.assertEqual(entry["published_total"], DETAIL_RELATED_LIMIT + 6)
        self.assertEqual(
            entry["list_url"],
            f"{reverse('sample-list')}?series={self.series.pk}",
        )
        self.assertContains(response, "6 more not shown")
        self.assertContains(response, "view all 31 published")


class MaterialsListEnhancementsTestCase(ViewWithPermissionsTestCase):
    """Active filter chips and whitelisted sortable columns on list views."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.category = MaterialCategory.objects.create(
            owner=cls.owner,
            name="Published Category",
            publication_status="published",
        )
        cls.alpha = Material.objects.create(
            owner=cls.owner, name="Alpha Material", publication_status="published"
        )
        cls.alpha.categories.add(cls.category)
        cls.beta = Material.objects.create(
            owner=cls.owner, name="Beta Material", publication_status="published"
        )
        cls.gamma = Material.objects.create(
            owner=cls.owner, name="Gamma Material", publication_status="published"
        )
        cls.old_sample = Sample.objects.create(
            owner=cls.owner,
            name="Old Sample",
            material=cls.alpha,
            publication_status="published",
            datetime=timezone.make_aware(datetime(2023, 1, 15)),
        )
        cls.new_sample = Sample.objects.create(
            owner=cls.owner,
            name="New Sample",
            material=cls.alpha,
            publication_status="published",
            datetime=timezone.make_aware(datetime(2024, 6, 15)),
        )

    def material_list(self, params=""):
        return self.client.get(f"{reverse('material-list')}?scope=published{params}")

    def sample_list(self, params=""):
        return self.client.get(f"{reverse('sample-list')}?scope=published{params}")

    # --- Active filter chips -------------------------------------------------

    def test_active_filter_chip_shown(self):
        response = self.material_list(f"&category={self.category.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "active-filters")
        self.assertContains(response, "filter-chip")
        self.assertContains(response, "Category")
        self.assertContains(response, self.category.name)

    def test_no_chips_without_active_filters(self):
        response = self.material_list()
        self.assertNotContains(response, "active-filters")

    def test_scope_is_not_rendered_as_chip(self):
        response = self.material_list()
        self.assertNotContains(response, "filter-chip")

    def test_chip_remove_url_drops_filter_but_keeps_scope(self):
        response = self.material_list(f"&category={self.category.pk}")
        expected = f'href="{reverse("material-list")}?scope=published"'
        self.assertContains(response, expected)

    def test_chip_remove_url_preserves_other_filters(self):
        response = self.material_list(
            f"&category={self.category.pk}&name={self.alpha.pk}"
        )
        # The name chip's remove URL must keep the category filter.
        self.assertContains(response, f"category={self.category.pk}")
        # And the category chip's remove URL must keep the name filter.
        self.assertContains(response, f"name={self.alpha.pk}")

    def test_model_choice_chip_shows_object_name(self):
        response = self.material_list(f"&name={self.alpha.pk}")
        self.assertContains(response, "Alpha Material")

    def test_search_chip_shows_query(self):
        response = self.sample_list("&q=Old")
        self.assertContains(response, "filter-chip")
        self.assertContains(response, "Old")

    def test_date_range_renders_single_chip(self):
        response = self.sample_list(
            "&sample_date_after=2023-01-01&sample_date_before=2023-12-31"
        )
        self.assertContains(response, "filter-chip")
        self.assertContains(response, "Sample date")

    def test_date_range_chip_removes_both_bounds(self):
        response = self.sample_list(
            "&sample_date_after=2023-01-01&sample_date_before=2023-12-31&page=1"
        )
        body = response.content.decode()
        chip_start = body.index("filter-chip")
        chip_end = body.index("</a>", chip_start)
        chip_html = body[chip_start:chip_end]
        self.assertNotIn("sample_date_after", chip_html)
        self.assertNotIn("sample_date_before", chip_html)
        self.assertIn("scope=published", chip_html)

    # --- Sortable columns ----------------------------------------------------

    def material_names(self, response):
        return [obj.name for obj in response.context["object_list"]]

    def test_material_list_sorts_descending(self):
        response = self.material_list("&ordering=-name")
        self.assertEqual(
            self.material_names(response),
            ["Gamma Material", "Beta Material", "Alpha Material"],
        )

    def test_material_list_sorts_ascending(self):
        response = self.material_list("&ordering=name")
        self.assertEqual(
            self.material_names(response),
            ["Alpha Material", "Beta Material", "Gamma Material"],
        )

    def test_invalid_ordering_is_ignored(self):
        response = self.material_list("&ordering=bogus;DROP")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.material_names(response),
            ["Alpha Material", "Beta Material", "Gamma Material"],
        )

    def test_sortable_header_renders_toggle_link(self):
        response = self.material_list()
        self.assertContains(response, "ordering=name")

    def test_sort_link_preserves_active_filters(self):
        response = self.material_list(f"&category={self.category.pk}&ordering=name")
        body = response.content.decode()
        self.assertIn(f"category={self.category.pk}", body)
        self.assertIn("ordering=-name", body)

    def test_sort_direction_indicator(self):
        response = self.material_list("&ordering=name")
        self.assertContains(response, 'aria-sort="ascending"')
        response = self.material_list("&ordering=-name")
        self.assertContains(response, 'aria-sort="descending"')

    def test_sample_list_sorts_by_date(self):
        response = self.sample_list("&ordering=-datetime")
        names = [obj.name for obj in response.context["object_list"]]
        self.assertLess(names.index("New Sample"), names.index("Old Sample"))
        response = self.sample_list("&ordering=datetime")
        names = [obj.name for obj in response.context["object_list"]]
        self.assertLess(names.index("Old Sample"), names.index("New Sample"))

    def test_non_sortable_column_has_no_ordering_link(self):
        response = self.sample_list()
        self.assertNotContains(response, "ordering=data")

    def test_private_list_also_sorts(self):
        self.client.force_login(self.owner)
        Material.objects.create(
            owner=self.owner, name="Aardvark Private", publication_status="private"
        )
        response = self.client.get(
            f"{reverse('material-list-owned')}?scope=private&ordering=-name"
        )
        names = [obj.name for obj in response.context["object_list"]]
        self.assertIn("Aardvark Private", names)
        self.assertEqual(names, sorted(names, reverse=True))


class SampleMeasurementQualifierViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="qualifier-view-owner",
        )
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Qualifier material",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Qualifier sample",
            material=cls.material,
            publication_status="published",
        )
        cls.group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Qualifier group",
            publication_status="published",
        )
        cls.unit = Unit.objects.filter(name="%").first() or Unit.objects.create(
            name="%", owner=cls.owner
        )
        cls.unit.symbol = "percent"
        cls.unit.save(update_fields=["symbol"])
        cls.prop = MaterialProperty.objects.create(
            owner=cls.owner,
            name="Qualifier property",
            publication_status="published",
        )
        cls.hostile_raw = '<img src=x onerror="alert(31337)">'
        for name, kwargs in (
            (
                "Censored less",
                {
                    "average": Decimal("0.1"),
                    "raw_value": "0.1",
                    "value_qualifier": MeasurementValueQualifier.LESS_THAN,
                },
            ),
            (
                "Censored greater",
                {
                    "average": Decimal("1450"),
                    "raw_value": ">1450",
                    "value_qualifier": MeasurementValueQualifier.GREATER_THAN,
                },
            ),
            (
                "Below limit",
                {
                    "average": Decimal("0"),
                    "value_qualifier": MeasurementValueQualifier.BELOW_DETECTION_LIMIT,
                    "detection_limit": Decimal("6.57"),
                },
            ),
            (
                "Below reporting limit",
                {
                    "average": Decimal("0.8"),
                    "raw_value": "<0.8",
                    "value_qualifier": MeasurementValueQualifier.LESS_THAN,
                    "limit_type": MeasurementLimitType.RL,
                    "detection_limit": Decimal("0.8"),
                },
            ),
            ("Exact zero", {"average": Decimal("0")}),
            (
                "Hostile raw",
                {
                    "average": Decimal("1"),
                    "raw_value": cls.hostile_raw,
                    "value_qualifier": MeasurementValueQualifier.LESS_THAN,
                },
            ),
        ):
            ComponentMeasurement.objects.create(
                owner=cls.owner,
                sample=cls.sample,
                group=cls.group,
                component=MaterialComponent.objects.create(
                    owner=cls.owner,
                    name=name,
                    publication_status="published",
                ),
                unit=cls.unit,
                publication_status="private",
                **kwargs,
            )
        cls.property_value = MaterialPropertyValue.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            property=cls.prop,
            unit=cls.unit,
            average=Decimal("0.25"),
            raw_value="0.25",
            value_qualifier=MeasurementValueQualifier.LESS_THAN,
            detection_limit=Decimal("6.57"),
            publication_status="private",
        )

    def setUp(self):
        self.client.force_login(self.owner)

    def test_detail_view_labels_and_escapes_censored_values(self):
        url = reverse("sample-detail", kwargs={"pk": self.sample.pk})
        for params in ({}, {"experience": "v2"}):
            with self.subTest(params=params):
                response = self.client.get(url, params)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "<strong>&lt;0.1</strong>")
                self.assertContains(response, "<strong>&gt;1450</strong>")
                self.assertContains(response, "Below detection limit")
                self.assertContains(response, "Limit of detection (LOD): 6.57 %")
                self.assertContains(response, "Reporting limit (RL): 0.8 %")
                self.assertContains(response, "Limit (type not specified): 6.57 %")
                self.assertNotContains(response, "Detection limit: 6.57")
                self.assertContains(
                    response,
                    '<details class="sdv2-limit">'
                    '<summary title="Reporting limit (RL): 0.8 %">RL</summary>'
                    '<span class="sdv2-limit-detail">Reporting limit (RL): 0.8 %</span>'
                    "</details>",
                    html=True,
                )
                self.assertNotContains(
                    response, '<span class="sdv2-sd">Reporting limit (RL)'
                )
                self.assertContains(response, "<strong>0</strong>")
                self.assertContains(response, "<strong>&lt;0.25</strong>")
                self.assertNotContains(response, '<img src=x onerror="alert(31337)">')
                self.assertContains(response, escape(self.hostile_raw))

    def test_section_summary_include_labels_and_escapes_censored_values(self):
        html = render_to_string(
            "materials/includes/sample_section_summary.html",
            {"object": self.sample, "section": {"key": "measurements"}},
        )
        self.assertIn("&lt;0.1", html)
        self.assertIn("&gt;1450", html)
        self.assertIn("Below detection limit", html)
        self.assertIn(
            '<span class="visually-hidden">Limit of detection (LOD)</span>: 6.57',
            html,
        )
        self.assertInHTML(
            '<span class="text-muted small">'
            '<span aria-hidden="true">RL</span>'
            '<span class="visually-hidden">Reporting limit (RL)</span>'
            ": 0.8 percent</span>",
            html,
        )
        self.assertIn(escape(self.hostile_raw), html)
        self.assertNotIn('<img src=x onerror="alert(31337)">', html)

        html = render_to_string(
            "materials/includes/sample_section_summary.html",
            {"object": self.sample, "section": {"key": "properties"}},
        )
        self.assertIn("&lt;0.25", html)
        self.assertIn(
            '<span class="visually-hidden">Limit (type not specified)</span>: 6.57',
            html,
        )


class SampleCompositionSafetyViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            username="composition-safety-owner",
        )
        cls.material = Material.objects.create(
            owner=cls.owner,
            name="Safety material",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            owner=cls.owner,
            name="Safety sample",
            material=cls.material,
            publication_status="published",
        )
        cls.sample.compositions.all().delete()
        cls.unit = Unit.objects.filter(name="%").first() or Unit.objects.create(
            name="%", owner=cls.owner
        )
        cls.blocked_group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Safety blocked group",
            is_compositional=False,
            publication_status="published",
        )
        cls.mixed_group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Safety mixed group",
            publication_status="published",
        )
        cls.valid_group = MaterialComponentGroup.objects.create(
            owner=cls.owner,
            name="Safety valid group",
            publication_status="published",
        )
        dm = MaterialComponent.objects.create(
            owner=cls.owner, name="Dry matter", publication_status="published"
        )
        fm = MaterialComponent.objects.create(
            owner=cls.owner, name="Fresh matter", publication_status="published"
        )
        ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            group=cls.blocked_group,
            component=MaterialComponent.objects.create(
                owner=cls.owner,
                name="Safety blocked component",
                publication_status="published",
            ),
            unit=cls.unit,
            average=Decimal("40"),
            publication_status="private",
        )
        ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            group=cls.mixed_group,
            component=MaterialComponent.objects.create(
                owner=cls.owner,
                name="Safety mixed carbon",
                publication_status="published",
            ),
            basis_component=dm,
            unit=cls.unit,
            average=Decimal("40"),
            publication_status="private",
        )
        ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            group=cls.mixed_group,
            component=MaterialComponent.objects.create(
                owner=cls.owner,
                name="Safety mixed nitrogen",
                publication_status="published",
            ),
            basis_component=fm,
            unit=cls.unit,
            average=Decimal("10"),
            publication_status="private",
        )
        ComponentMeasurement.objects.create(
            owner=cls.owner,
            sample=cls.sample,
            group=cls.valid_group,
            component=MaterialComponent.objects.create(
                owner=cls.owner,
                name="Safety valid component",
                publication_status="published",
            ),
            unit=cls.unit,
            average=Decimal("40"),
            publication_status="private",
        )

    def setUp(self):
        self.client.force_login(self.owner)

    def test_detail_view_shows_blocked_groups_without_charts(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Safety blocked component")
        self.assertContains(response, "non-compositional")
        self.assertContains(response, "Raw measurements only")
        self.assertNotContains(
            response,
            'aria-label="Safety blocked group composition chart"',
        )
        self.assertContains(response, "Safety mixed carbon")
        self.assertContains(response, "different or missing bases")
        self.assertNotContains(
            response,
            'aria-label="Safety mixed group composition chart"',
        )
        self.assertContains(
            response,
            'aria-label="Safety valid group composition chart"',
        )
        self.assertContains(response, "contribute zero to aggregation")

    def test_api_serializers_report_blocked_groups_with_empty_shares(self):
        request = RequestFactory().get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )
        for serializer_class in (SampleModelSerializer, SampleAPISerializer):
            with self.subTest(serializer=serializer_class.__name__):
                data = serializer_class(self.sample, context={"request": request}).data
                compositions = {
                    composition["group"]: composition
                    for composition in data["compositions"]
                }
                blocked = compositions[self.blocked_group.pk]
                self.assertEqual(blocked["shares"], [])
                self.assertEqual(blocked["warning_codes"], ["non_compositional_group"])
                self.assertEqual(blocked["normalization_status"], "unavailable")
                mixed = compositions[self.mixed_group.pk]
                self.assertEqual(mixed["shares"], [])
                self.assertEqual(mixed["warning_codes"], ["multiple_basis_components"])
                valid = compositions[self.valid_group.pk]
                self.assertNotEqual(valid["shares"], [])
                self.assertEqual(valid["normalization_status"], "normalized")


# ----------- Sample Group CRUD --------------------------------------------------------------------------------------
# ----------------------------------------------------------------------------------------------------------------------


class SampleGroupCRUDViewsTestCase(AbstractTestCases.UserCreatedObjectCRUDViewTestCase):
    modal_detail_view = True
    modal_create_view = True
    modal_update_view = True
    add_scope_query_param_to_list_urls = True

    model = SampleGroup

    view_explorer_name = "materials-explorer"
    view_create_name = "samplegroup-create"
    view_modal_create_name = "samplegroup-create-modal"
    view_published_list_name = "samplegroup-list"
    view_private_list_name = "samplegroup-list-owned"
    view_detail_name = "samplegroup-detail"
    view_modal_detail_name = "samplegroup-detail-modal"
    view_update_name = "samplegroup-update"
    view_modal_update_name = "samplegroup-update-modal"
    view_delete_name = "samplegroup-delete-modal"

    create_object_data = {"name": "Test Group", "kind": "study"}
    update_object_data = {"name": "Updated Test Group", "kind": "experiment"}


class SampleGroupDetailViewTestCase(ViewWithPermissionsTestCase):
    member_permissions = (
        "view_samplegroup",
        "change_samplegroup",
        "change_sample",
    )

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.material = Material.objects.create(
            name="Group Detail Material",
            owner=cls.owner,
            publication_status="published",
        )
        cls.group = SampleGroup.objects.create(
            name="Visible Group",
            kind="experiment",
            owner=cls.owner,
            publication_status="published",
        )
        cls.published_sample = Sample.objects.create(
            name="Published member sample",
            material=cls.material,
            owner=cls.owner,
            publication_status="published",
        )
        cls.private_sample = Sample.objects.create(
            name="Private member sample",
            material=cls.material,
            owner=cls.owner,
            publication_status="private",
        )
        cls.published_sample.sample_groups.add(cls.group)
        cls.private_sample.sample_groups.add(cls.group)
        with mute_signals(post_save):
            cls.published_source = Source.objects.create(
                title="Visible group source",
                citation_key="VisibleGroupSource",
                owner=cls.owner,
                publication_status="published",
            )
            cls.private_source = Source.objects.create(
                title="Hidden group source",
                citation_key="HiddenGroupSource",
                owner=cls.owner,
                publication_status="private",
            )
        cls.group.sources.add(cls.published_source, cls.private_source)

    def test_group_detail_lists_visible_members_for_owner(self):
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Published member sample")
        self.assertContains(response, "Private member sample")

    def test_group_detail_view_all_counts_published_members_only(self):
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.context["group_samples_total"], 2)
        self.assertEqual(response.context["group_samples_published_total"], 1)
        self.assertContains(response, "View all 1 published")

    def test_group_detail_omits_public_link_without_published_members(self):
        self.published_sample.sample_groups.remove(self.group)
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.context["group_samples_total"], 1)
        self.assertIsNone(response.context["group_samples_list_url"])
        self.assertNotContains(response, "published</a>")

    def test_group_detail_hides_private_members_for_outsider(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Published member sample")
        self.assertNotContains(response, "Private member sample")

    def test_anonymous_published_group_detail_hides_private_sample(self):
        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Published member sample")
        self.assertNotContains(response, "Private member sample")
        self.assertNotContains(
            response,
            reverse("sample-detail", kwargs={"pk": self.private_sample.pk}),
        )

    def test_private_group_detail_forbidden_for_outsider(self):
        private_group = SampleGroup.objects.create(
            name="Hidden Group", owner=self.owner, publication_status="private"
        )
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": private_group.pk})
        )

        self.assertEqual(response.status_code, 403)

    def test_group_detail_shows_all_sources_for_owner(self):
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "VisibleGroupSource")
        self.assertContains(response, "HiddenGroupSource")

    def test_group_detail_hides_private_sources_for_outsider(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "VisibleGroupSource")
        self.assertNotContains(response, "HiddenGroupSource")

    def test_anonymous_group_detail_hides_private_sources(self):
        response = self.client.get(
            reverse("samplegroup-detail", kwargs={"pk": self.group.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "VisibleGroupSource")
        self.assertNotContains(response, "HiddenGroupSource")

    def test_published_list_counts_only_published_members(self):
        self.client.force_login(self.member)

        response = self.client.get(reverse("samplegroup-list"), follow=True)

        self.assertEqual(response.status_code, 200)
        group = next(
            obj for obj in response.context["object_list"] if obj.pk == self.group.pk
        )
        self.assertEqual(group.member_count, 1)

    def test_group_update_manages_members(self):
        group = SampleGroup.objects.create(
            name="Editable Group",
            owner=self.member,
            publication_status="private",
        )
        own_sample = Sample.objects.create(
            name="Member owned sample",
            material=self.material,
            owner=self.member,
            publication_status="private",
        )
        self.client.force_login(self.member)

        response = self.client.post(
            reverse("samplegroup-update", kwargs={"pk": group.pk}),
            data={
                "name": "Editable Group",
                "kind": "experiment",
                "samples": [str(own_sample.pk)],
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertCountEqual(group.samples.all(), [own_sample])

    def test_editable_sample_autocomplete_excludes_other_users_published_sample(
        self,
    ):
        own_sample = Sample.objects.create(
            name="Member owned sample",
            material=self.material,
            owner=self.member,
            publication_status="private",
        )
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("sample-autocomplete-editable"), {"q": "sample"}
        )

        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(own_sample.pk, ids)
        self.assertNotIn(self.published_sample.pk, ids)

    def test_editable_sample_autocomplete_denies_bypass_for_staff(self):
        """The staff flag alone widens nothing: a staff user with neither
        capability nor grants gets an empty editable autocomplete, while an
        owner with the change capability sees own private editable rows."""
        staff = User.objects.create_user(username="autocomplete-staff", is_staff=True)
        self.client.force_login(staff)

        response = self.client.get(
            reverse("sample-autocomplete-editable"), {"q": "sample"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.json()["results"]], [])

        self.owner.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-autocomplete-editable"), {"q": "sample"}
        )
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(self.private_sample.pk, ids)
        self.assertNotIn(self.published_sample.pk, ids)

    def test_editable_group_autocomplete_excludes_other_users_published_group(
        self,
    ):
        own_group = SampleGroup.objects.create(
            name="Member owned group",
            owner=self.member,
            publication_status="private",
        )
        self.client.force_login(self.member)

        response = self.client.get(
            reverse("samplegroup-autocomplete-editable"), {"q": "group"}
        )

        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(own_group.pk, ids)
        self.assertNotIn(self.group.pk, ids)

    def test_group_update_rejects_other_users_published_sample(self):
        group = SampleGroup.objects.create(
            name="Editable Group",
            owner=self.member,
            publication_status="private",
        )
        self.client.force_login(self.member)

        response = self.client.post(
            reverse("samplegroup-update", kwargs={"pk": group.pk}),
            data={
                "name": "Editable Group",
                "kind": "experiment",
                "samples": [str(self.published_sample.pk)],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(group.samples.exists())


class SampleDetailSampleGroupsTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.material = Material.objects.create(
            name="Sample Groups Material",
            owner=cls.owner,
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            name="Grouped detail sample",
            material=cls.material,
            owner=cls.owner,
            publication_status="published",
        )
        cls.visible_group = SampleGroup.objects.create(
            name="Visible group",
            owner=cls.owner,
            publication_status="published",
        )
        cls.hidden_group = SampleGroup.objects.create(
            name="Hidden private group",
            owner=cls.owner,
            publication_status="private",
        )
        cls.sample.sample_groups.add(cls.visible_group, cls.hidden_group)

    def test_sample_detail_shows_visible_groups_for_outsider(self):
        self.client.force_login(self.outsider)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Visible group")
        self.assertContains(
            response,
            reverse("samplegroup-detail", kwargs={"pk": self.visible_group.pk}),
        )
        self.assertNotContains(response, "Hidden private group")

    def test_sample_detail_shows_own_groups_for_owner(self):
        self.client.force_login(self.owner)

        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Visible group")
        self.assertContains(response, "Hidden private group")

    def test_sample_detail_hides_private_groups_for_anonymous(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Visible group")
        self.assertNotContains(response, "Hidden private group")


class SampleListFilterByGroupTestCase(ViewWithPermissionsTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.material = Material.objects.create(
            name="List Filter Material",
            owner=cls.owner,
            publication_status="published",
        )
        cls.group = SampleGroup.objects.create(
            name="List filter group",
            owner=cls.owner,
            publication_status="published",
        )
        cls.member_sample = Sample.objects.create(
            name="List member sample",
            material=cls.material,
            owner=cls.owner,
            publication_status="published",
        )
        cls.other_sample = Sample.objects.create(
            name="List other sample",
            material=cls.material,
            owner=cls.owner,
            publication_status="published",
        )
        cls.member_sample.sample_groups.add(cls.group)

    def test_sample_list_filters_by_group(self):
        response = self.client.get(
            reverse("sample-list"), {"sample_group": str(self.group.pk)}
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "List member sample")
        self.assertNotContains(response, "List other sample")


class MaterialDetailUsedInProcessesTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        from processes.models import Process, ProcessMaterial

        user_model = get_user_model()
        cls.owner = user_model.objects.create_user(username="material-owner")
        cls.drafter = user_model.objects.create_user(username="process-drafter")
        cls.material = Material.objects.create(
            name="Shared straw", owner=cls.owner, publication_status="published"
        )
        cls.unused_material = Material.objects.create(
            name="Unused straw", owner=cls.owner, publication_status="published"
        )
        cls.published_process = Process.objects.create(
            name="Published pulping", owner=cls.owner, publication_status="published"
        )
        cls.private_process = Process.objects.create(
            name="Private pelleting", owner=cls.drafter, publication_status="private"
        )
        ProcessMaterial.objects.create(
            process=cls.published_process, material=cls.material, role="input"
        )
        ProcessMaterial.objects.create(
            process=cls.published_process, material=cls.material, role="output"
        )
        ProcessMaterial.objects.create(
            process=cls.private_process, material=cls.material, role="output"
        )

    def get_detail(self, material=None):
        return self.client.get(
            reverse("material-detail", kwargs={"pk": (material or self.material).pk})
        )

    def test_anonymous_visitor_sees_only_published_processes(self):
        response = self.get_detail()

        self.assertContains(response, "Used in processes")
        self.assertContains(
            response,
            reverse(
                "processes:process-detail", kwargs={"pk": self.published_process.pk}
            ),
        )
        self.assertNotContains(response, "Private pelleting")
        self.assertEqual(
            list(response.context["related_processes"]), [self.published_process]
        )
        self.assertEqual(response.context["related_processes_total"], 1)

    def test_section_links_to_published_processes_list_filtered_by_material(self):
        response = self.get_detail()

        list_url = f"{reverse('processes:process-list')}?material={self.material.pk}"
        self.assertEqual(response.context["related_processes_list_url"], list_url)
        self.assertEqual(response.context["related_processes_published_total"], 1)
        self.assertContains(response, f'href="{list_url}"')

    def test_process_owner_also_sees_own_private_process(self):
        self.client.force_login(self.drafter)

        response = self.get_detail()

        self.assertContains(response, "Private pelleting")
        self.assertEqual(response.context["related_processes_total"], 2)

    def test_unused_material_shows_empty_state(self):
        response = self.get_detail(self.unused_material)

        self.assertContains(response, "Used in processes")
        self.assertContains(response, "No process uses this material yet.")
