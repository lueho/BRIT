from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from cookie_consent.models import Cookie, CookieGroup
from django.apps import apps
from django.conf import settings
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import Resolver404, resolve, reverse

from brit.sitemap_registry import get_sitemap_items


class ListEmptyStateTemplateTests(SimpleTestCase):
    """``includes/list_empty_state.html`` must distinguish an empty list caused
    by applied filters from a genuinely empty scope (issue #150)."""

    def _render(self, query=None, **context):
        request = RequestFactory().get("/processes/list/", query or {})
        return render_to_string(
            "includes/list_empty_state.html",
            {"request": request, "colspan": 2, **context},
        )

    def test_scope_only_renders_creation_hint_without_filter_message(self):
        html = self._render(
            {"scope": "published"},
            hint="Create your first process to get started.",
        )

        self.assertNotIn("No items match your current filters.", html)
        self.assertNotIn("Reset filters", html)
        self.assertIn("Create your first process to get started.", html)

    def test_applied_filter_renders_filter_message_with_reset(self):
        html = self._render(
            {"scope": "published", "name": "compost"},
            hint="Create your first process to get started.",
        )

        self.assertIn("No items match your current filters.", html)
        self.assertIn("Reset filters", html)
        self.assertIn("Create your first process to get started.", html)

    def test_internal_and_empty_params_do_not_count_as_filters(self):
        html = self._render(
            {
                "scope": "published",
                "page": "2",
                "csrfmiddlewaretoken": "abc123",
                "name": "",
            },
            hint="Create your first process to get started.",
        )

        self.assertNotIn("No items match your current filters.", html)
        self.assertIn("Create your first process to get started.", html)


class DeleteConfirmationTemplateTests(SimpleTestCase):
    def test_confirmation_uses_object_display_without_requiring_name_field(self):
        html = render_to_string(
            "modal_delete.html",
            {
                "object": "Winter count option <2>",
                "form_title": "Delete count option",
                "submit_button_text": "Delete",
            },
        )

        self.assertIn("Delete “Winter count option &lt;2&gt;”?", html)
        self.assertNotIn("<2>", html)


class SharedUiUtilsScriptTests(SimpleTestCase):
    """``js/ui_utils.min.js`` provides fetchJson/pollTaskProgress/showInlineAlert
    to export polling, TomSelect inline-create and map error handling, so both
    base layouts must load it before any page-specific script uses it."""

    def test_base_template_includes_ui_utils(self):
        html = render_to_string("base.html")
        self.assertIn("js/ui_utils.min.js", html)

    def test_base_iframe_template_includes_ui_utils(self):
        html = render_to_string("base_iframe.html")
        self.assertIn("js/ui_utils.min.js", html)


class TomSelectRequiredFeedbackScriptTests(SimpleTestCase):
    """TomSelect hides the real field, so required-field errors need this
    script to be shown on the visible control."""

    def test_base_template_includes_required_feedback_script(self):
        html = render_to_string("base.html")
        self.assertIn("js/tomselect-required-feedback.min.js", html)


class SitemapItemsTestCase(SimpleTestCase):
    def test_sources_explorer_is_canonical_sitemap_entry(self):
        self.assertIn("/sources/explorer/", get_sitemap_items())
        self.assertNotIn("/sources/list/", get_sitemap_items())

    def test_source_plugin_sitemap_entries_are_composed_dynamically(self):
        self.assertIn("/maps/nantes/greenhouses/map/", get_sitemap_items())
        self.assertIn("/waste_collection/collections/", get_sitemap_items())

    def test_stale_nantes_roadside_tree_sitemap_entries_are_absent(self):
        self.assertNotIn("/maps/nantes/roadside_trees/export/", get_sitemap_items())
        self.assertNotIn(
            "/case_studies/nantes/roadside_trees/export/", get_sitemap_items()
        )


class SitemapIntegrityTests(TestCase):
    """Every sitemap entry must stay a live, publicly indexable page (#144)."""

    def test_all_sitemap_entries_resolve(self):
        unresolved = []
        for item in get_sitemap_items():
            try:
                resolve(item)
            except Resolver404:
                unresolved.append(item)
        self.assertEqual(
            unresolved,
            [],
            f"Sitemap entries pointing at removed routes: {unresolved}",
        )

    def test_sitemap_entries_are_unique(self):
        items = get_sitemap_items()
        self.assertEqual(len(items), len(set(items)))

    def test_all_sitemap_entries_serve_public_pages(self):
        failures = {}
        for item in get_sitemap_items():
            response = self.client.get(item, follow=True)
            if response.status_code != 200:
                failures[item] = f"status {response.status_code}"
                continue
            if response.redirect_chain:
                final_url = response.redirect_chain[-1][0]
                if urlparse(final_url).path != urlparse(item).path:
                    failures[item] = f"redirects to {final_url}"
                    continue
            if "text/html" not in response.headers.get("Content-Type", ""):
                failures[item] = "non-HTML response"
        self.assertEqual(
            failures,
            {},
            "Sitemap entries not serving a public page to anonymous "
            f"requests: {failures}",
        )


class CookieConsentTemplateHardeningTests(TestCase):
    """Regression tests for cookie-consent template compatibility and behavior."""

    @classmethod
    def setUpTestData(cls):
        cls.factory = RequestFactory()
        cls.cookie_group = CookieGroup.objects.create(
            varname="analytics",
            name="Analytics",
            description="Analytics cookies",
            is_required=False,
        )
        Cookie.objects.create(
            cookiegroup=cls.cookie_group,
            name="_ga",
            description="Google Analytics",
            domain="example.org",
        )

    def _render_cookie_group_partial(self):
        request = self.factory.get("/cookies/")
        return render_to_string(
            "cookie_consent/_cookie_group.html",
            {"request": request, "cookie_group": self.cookie_group},
        )

    @override_settings(ROOT_URLCONF="brit.tests.urls_cookie_consent_witharg")
    def test_cookie_group_actions_use_varname_urls_when_available(self):
        """Template uses varname route when that signature exists."""
        html = self._render_cookie_group_partial()

        self.assertIn('action="/accept/analytics/"', html)
        self.assertIn('action="/decline/analytics/"', html)

    @override_settings(ROOT_URLCONF="brit.tests.urls_cookie_consent_noarg")
    def test_cookie_group_actions_fallback_to_noarg_urls(self):
        """Template falls back to no-arg routes when varname route is unavailable."""
        html = self._render_cookie_group_partial()

        self.assertIn('action="/accept/"', html)
        self.assertIn('action="/decline/"', html)
        self.assertIn('name="cookie_groups" value="analytics"', html)

    def test_cookie_group_list_view_renders_successfully(self):
        """The /cookies/ page renders without reverse errors."""
        response = self.client.get(reverse("cookie_consent_cookie_group_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'action="/cookies/accept/"', html=False)
        self.assertContains(response, 'action="/cookies/decline/"', html=False)
        self.assertContains(
            response, 'name="cookie_groups" value="analytics"', html=False
        )

    @override_settings(COOKIE_CONSENT_ENABLED=True)
    def test_cookie_bar_uses_module_api_not_legacy_script(self):
        """Cookie bar template renders module-based API usage."""
        request = self.factory.get("/")

        html = render_to_string("partials/_cookie_bar.html", {"request": request})

        self.assertIn("cookiebar.module.js", html)
        self.assertIn("startCookieBar(showCookieBar, {", html)
        self.assertIn("js/cookie_bar.min.js", html)
        self.assertNotIn("legacyShowCookieBar", html)
        self.assertNotIn("cookiebar.js", html)


class BreadcrumbModuleLandingTests(TestCase):
    def test_bibliography_explorer_uses_module_label_in_title_and_breadcrumb(self):
        response = self.client.get(reverse("bibliography-explorer"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | Bibliography")
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Bibliography</li>',
            html=True,
        )
        self.assertNotContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Bibliography Explorer</li>',
            html=True,
        )

    def test_waste_collection_explorer_uses_sources_module_parent(self):
        response = self.client.get(reverse("wastecollection-explorer"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | Waste Collection")
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Waste Collection</li>',
            html=True,
        )
        self.assertNotContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources Explorer</a>',
            html=True,
        )

    def test_utils_explorer_uses_utilities_label(self):
        response = self.client.get(reverse("utils-explorer"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | Utilities")
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Utilities</li>',
            html=True,
        )
        self.assertContains(
            response, '<h2 class="mb-2">Utilities Explorer</h2>', html=True
        )
        self.assertContains(response, "explorer-card")


class BreadcrumbStaticPageTests(TestCase):
    def test_home_page_renders_default_title_without_extra_breadcrumb(self):
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | Bioresource Information Tool")

    def test_home_page_suppresses_breadcrumb_rail(self):
        """Home page deliberately suppresses the sticky breadcrumb rail."""
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "page-breadcrumb-rail")

    def test_home_page_displays_full_name_in_intro_card(self):
        """Introduction card header shows full name, not just 'Introduction'."""
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            '<h1 class="sdv2-hero-title">Bioresource Information Tool</h1>',
            html=True,
        )
        self.assertNotContains(
            response,
            '<h5 class="mb-0">Introduction</h5>',
            html=True,
        )

    def test_about_page_uses_breadcrumb_contract(self):
        response = self.client.get(reverse("about"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | About")
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">About</li>',
            html=True,
        )

    def test_learning_page_uses_breadcrumb_contract(self):
        response = self.client.get(reverse("learning"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | Learning")
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Learning</li>',
            html=True,
        )

    def test_learning_page_only_offers_contributed_course_links(self):
        url = reverse("learning")
        link = f'href="{reverse("collection-list")}"'
        self.assertContains(self.client.get(url), link)
        config = apps.get_app_config("waste_collection")
        with patch.object(config, "biocycle_links", (), create=True):
            self.assertNotContains(self.client.get(url), link)

    def test_privacy_policy_uses_human_breadcrumb_label(self):
        response = self.client.get(reverse("privacypolicy"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "BRIT | Privacy Policy")
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Privacy Policy</li>',
            html=True,
        )
        self.assertNotContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Privacypolicy</li>',
            html=True,
        )


class BreadcrumbNestedSourcesDomainTests(TestCase):
    """Regression tests for the nested Sources > Waste Collection breadcrumb path.

    Ensures source-domain plugins surface ``BRIT > Sources > Waste Collection > ...``
    instead of the flat ``BRIT > Waste Collection > ...``, so the nested hierarchy
    stays consistent across landing, list, and detail pages.
    """

    @classmethod
    def setUpTestData(cls):
        from sources.waste_collection.models import Collection, CollectionCatchment

        cls.collection = Collection.objects.create(
            name="Phase 3 Test Collection",
            catchment=CollectionCatchment.objects.create(name="Phase 3 Test Catchment"),
            publication_status="published",
        )

    def test_collection_list_renders_nested_sources_crumb(self):
        response = self.client.get(reverse("collection-list"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("wastecollection-explorer")}">Waste Collection</a>',
            html=True,
        )
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Collections</li>',
            html=True,
        )

    def test_collection_detail_renders_full_nested_path(self):
        response = self.client.get(
            reverse("collection-detail", kwargs={"pk": self.collection.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("wastecollection-explorer")}">Waste Collection</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<li aria-current="page" class="breadcrumb-item active">'
            f"{self.collection.get_breadcrumb_object_label()}</li>",
            html=True,
        )

    def test_greenhouses_plugin_list_renders_sources_parent_crumb(self):
        """Plugin-mounted source-domain lists also nest under Sources."""
        response = self.client.get(reverse("culture-list"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        # No dashboard exists for the greenhouses plugin yet, so the module
        # crumb is rendered as plain text (not linked) but still visible.
        self.assertContains(response, "Greenhouses")

    def test_greenhouses_plugin_second_entity_list_renders_parent_crumb(self):
        """A second entity type in the same plugin surfaces the same parent."""
        response = self.client.get(reverse("greenhouse-list"), follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(response, "Greenhouses")

    def test_greenhouses_plugin_detail_renders_full_nested_path(self):
        """Plugin-mounted detail pages surface the full Sources > <Plugin> path."""
        from sources.greenhouses.models import Culture

        culture = Culture.objects.create(
            name="Phase5 Test Culture",
            publication_status="published",
        )
        response = self.client.get(reverse("culture-detail", kwargs={"pk": culture.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(response, "Greenhouses")
        self.assertContains(
            response,
            f'<li aria-current="page" class="breadcrumb-item active">'
            f"{culture.get_breadcrumb_object_label()}</li>",
            html=True,
        )

    def test_collection_create_form_renders_nested_parent_crumb(self):
        """Create forms under a nested source-domain parent expose the full path."""
        from django.contrib.auth.models import Permission

        from utils.object_management.models import User

        staff = User.objects.create(username="phase5_staff", is_staff=True)
        # The create view requires the model's add capability; the staff
        # flag alone grants nothing.
        staff.user_permissions.add(Permission.objects.get(codename="add_collection"))
        self.client.force_login(staff)

        response = self.client.get(reverse("collection-create"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("wastecollection-explorer")}">Waste Collection</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("collection-list")}">Collections</a>',
            html=True,
        )
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Create</li>',
            html=True,
        )

    def test_collection_update_form_renders_nested_parent_crumb(self):
        """Update forms expose the full nested path down to the current object."""
        from django.contrib.auth.models import Permission

        from sources.waste_collection.models import Collection
        from utils.object_management.models import User

        staff = User.objects.create(username="phase5_staff_update", is_staff=True)
        # Published collections are frozen; the update form is only
        # reachable on an editable private record with the change capability.
        staff.user_permissions.add(Permission.objects.get(codename="change_collection"))
        private_collection = Collection.objects.create(
            name="Phase 5 Private Collection",
            owner=staff,
            catchment=self.collection.catchment,
            publication_status="private",
        )
        self.client.force_login(staff)

        response = self.client.get(
            reverse("collection-update", kwargs={"pk": private_collection.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'<a href="{reverse("sources-explorer")}">Sources</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("wastecollection-explorer")}">Waste Collection</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("collection-list")}">Collections</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{private_collection.detail_url}">'
            f"{private_collection.get_breadcrumb_object_label()}</a>",
            html=True,
        )
        self.assertContains(
            response,
            '<li aria-current="page" class="breadcrumb-item active">Update</li>',
            html=True,
        )


class SampleDetailV2BreadcrumbHarmonizationTests(TestCase):
    """Regression tests for the Phase 3 closeout of ``sample_detail_v2.html``.

    The custom sample-detail v2 experience used to suppress the shared
    sticky breadcrumb rail and render its own ``sdv2-crumbs`` breadcrumb
    trail. Phase 3 harmonizes it so the template now participates in the
    shared breadcrumb contract: ``BRIT > Materials > Samples > <Sample>``
    is rendered by the shared rail, and the custom rail keeps only the
    sample-specific action controls.
    """

    @classmethod
    def setUpTestData(cls):
        from materials.models import Material, Sample
        from utils.object_management.models import User

        cls.owner = User.objects.create(username="phase3_owner", is_staff=True)
        cls.material = Material.objects.create(
            name="Phase 3 Close Out Material",
            publication_status="published",
        )
        cls.sample = Sample.objects.create(
            name="Phase 3 Close Out Sample",
            material=cls.material,
            owner=cls.owner,
            publication_status="published",
        )

    def test_v2_renders_shared_breadcrumb_rail(self):
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        # Shared sticky rail is now present.
        self.assertContains(response, 'class="page-breadcrumb-rail"')
        # Module and section crumbs are linked through the contract.
        self.assertContains(
            response,
            f'<a href="{reverse("materials-explorer")}">Materials</a>',
            html=True,
        )
        self.assertContains(
            response,
            f'<a href="{reverse("sample-list")}">Samples</a>',
            html=True,
        )
        # The sample itself is the active crumb.
        self.assertContains(
            response,
            f'<li aria-current="page" class="breadcrumb-item active">'
            f"{self.sample.get_breadcrumb_object_label()}</li>",
            html=True,
        )

    def test_v2_drops_duplicate_sdv2_crumbs_block(self):
        """The legacy custom breadcrumb trail must no longer render."""
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": self.sample.pk}) + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'class="sdv2-crumbs"')
        self.assertNotContains(response, "sdv2-crumb-current")

    def test_v2_preserves_sample_action_rail(self):
        """The sample-specific action rail (status pill, edit mode action,
        context navigation, actions menu) must remain intact."""
        from django.contrib.auth.models import Permission

        from materials.models import Sample

        # The edit-mode affordance only renders on an editable sample: a
        # private record whose owner holds the change capability.
        self.owner.user_permissions.add(
            Permission.objects.get(codename="change_sample")
        )
        private_sample = Sample.objects.create(
            name="Phase 3 Private Sample",
            material=self.material,
            owner=self.owner,
            publication_status="private",
        )
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("sample-detail", kwargs={"pk": private_sample.pk})
            + "?experience=v2"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="sdv2-rail"')
        self.assertContains(response, "sdv2-rail-actions")
        self.assertContains(response, "sdv2-status-pill")
        self.assertContains(response, "sdv2-mode-action")
        self.assertContains(response, "sdv2-rail-nav")
        self.assertContains(response, "sdv2-actions-menu")


class BreadcrumbContractFallbackPrecedenceTests(SimpleTestCase):
    """Regression tests for the precedence between contract slots and
    the legacy ``object``/``header``/``title``/``breadcrumb_page_title``
    fallback chain in ``base.html``.

    The fallback chain is retained as a safety net for pages that do not
    yet adopt the shared contract. Once any contract slot is populated,
    the fallback chain must be skipped entirely so weak labels such as a
    route-name-derived ``title`` cannot leak into the rail.
    """

    def _render_base_breadcrumbs(self, context):
        from django.template import Context, Template

        template = Template(
            '{% extends "base.html" %}{% block content %}{% endblock %}'
        )
        return template.render(Context(context))

    def _extract_breadcrumb_rail(self, html):
        """Slice out the breadcrumb rail so negative assertions don't
        accidentally catch the browser ``<title>`` or navbar labels."""
        start_marker = '<ol class="breadcrumb page-breadcrumbs mb-0">'
        end_marker = "</ol>"
        start = html.index(start_marker)
        end = html.index(end_marker, start) + len(end_marker)
        return html[start:end]

    def test_contract_module_label_wins_over_legacy_title_fallback(self):
        rail = self._extract_breadcrumb_rail(
            self._render_base_breadcrumbs(
                {
                    "breadcrumb_module_label": "Bibliography",
                    "breadcrumb_module_url": "/bibliography/",
                    "title": "Should Not Appear In Breadcrumb",
                }
            )
        )

        self.assertInHTML(
            '<li class="breadcrumb-item active" aria-current="page">Bibliography</li>',
            rail,
        )
        self.assertNotIn("Should Not Appear In Breadcrumb", rail)

    def test_contract_action_label_wins_over_legacy_header_fallback(self):
        rail = self._extract_breadcrumb_rail(
            self._render_base_breadcrumbs(
                {
                    "breadcrumb_module_label": "Bibliography",
                    "breadcrumb_section_label": "Authors",
                    "breadcrumb_action_label": "Create",
                    "header": "Legacy Header Should Not Leak",
                    "title": "Legacy Title Should Not Leak",
                }
            )
        )

        self.assertInHTML(
            '<li class="breadcrumb-item active" aria-current="page">Create</li>',
            rail,
        )
        self.assertNotIn("Legacy Header Should Not Leak", rail)
        self.assertNotIn("Legacy Title Should Not Leak", rail)

    def test_legacy_title_fallback_still_works_without_contract(self):
        """The safety-net fallback is intentionally preserved for pages
        that have not yet adopted the shared contract."""
        rail = self._extract_breadcrumb_rail(
            self._render_base_breadcrumbs({"title": "Legacy Page"})
        )

        self.assertInHTML(
            '<li class="breadcrumb-item active" aria-current="page">Legacy Page</li>',
            rail,
        )


class BreadcrumbNonNameDetailObjectTests(TestCase):
    """Regression tests for detail breadcrumbs on models without a `name` field.

    Shared detail pages must render the current-item crumb via
    ``object.get_breadcrumb_object_label()`` (which defaults to ``str(self)``
    on ``CRUDUrlsMixin``) rather than assuming ``object.name`` exists. The
    previous implementation coerced ``None`` into the breadcrumb for models
    like ``Author`` and ``Source`` whose display field is not ``name``.
    """

    @classmethod
    def setUpTestData(cls):
        from bibliography.models import Author

        cls.author = Author.objects.create(
            first_names="Ada",
            last_names="Lovelace",
            publication_status="published",
        )

    def test_author_detail_uses_str_based_breadcrumb_label(self):
        response = self.client.get(
            reverse("author-detail", kwargs={"pk": self.author.pk})
        )

        self.assertEqual(response.status_code, 200)
        expected_label = str(self.author)
        self.assertContains(
            response,
            f'<li aria-current="page" class="breadcrumb-item active">'
            f"{expected_label}</li>",
            html=True,
        )
        # And the module crumb (Bibliography) is present and linked.
        self.assertContains(
            response,
            f'<a href="{reverse("bibliography-explorer")}">Bibliography</a>',
            html=True,
        )
        # The detail rail must not leak the raw class name or an empty crumb.
        self.assertNotContains(response, "None</li>")


class ErrorPageBreadcrumbTests(SimpleTestCase):
    """Error pages should deliberately suppress the sticky breadcrumb rail.

    403/404/500 have their own centered error treatment and an in-content
    "← Back to Home" link, so the shared sticky rail adds no UX value and
    steals vertical space. Rendering any breadcrumb crumb on these pages
    must be intentional; by default the rail is suppressed.
    """

    def _render_error_template(self, template_name):
        return render_to_string(template_name)

    def test_403_template_suppresses_breadcrumb_rail(self):
        html = self._render_error_template("403.html")

        self.assertIn("BRIT | 403 - Forbidden", html)
        self.assertNotIn("page-breadcrumb-rail", html)

    def test_404_template_suppresses_breadcrumb_rail(self):
        html = self._render_error_template("404.html")

        self.assertIn("BRIT | 404 - Page Not Found", html)
        self.assertNotIn("page-breadcrumb-rail", html)

    def test_500_template_suppresses_breadcrumb_rail(self):
        html = self._render_error_template("500.html")

        self.assertIn("BRIT | 500 - Server Error", html)
        self.assertNotIn("page-breadcrumb-rail", html)

    def test_production_settings_do_not_propagate_500_exceptions(self):
        settings_path = Path(settings.BASE_DIR) / "brit" / "settings" / "heroku.py"

        self.assertNotIn(
            "DEBUG_PROPAGATE_EXCEPTIONS = True",
            settings_path.read_text(encoding="utf-8"),
        )


class StickyFilterOffsetAssetTests(SimpleTestCase):
    """Asset-level regression tests for the sticky sidebar/breadcrumb rail offset.

    Filter sidebars share the viewport with the sticky breadcrumb rail
    (`.page-breadcrumb-rail`, top: 56px, min-height: 3rem). Their sticky
    offset must account for both the topbar and the rail so they don't
    slide underneath the rail when scrolling.

    The shared custom properties (``--brit-topnav-height``,
    ``--brit-breadcrumb-rail-height``, ``--brit-sticky-offset``) are declared
    globally in ``brit-theme.css`` (see
    ``BreadcrumbRailGlobalStylingAssetTests``); ``filtered-list.css`` only
    consumes them.
    """

    def _read_asset(self, relative_path):
        base_dir = Path(settings.BASE_DIR) if hasattr(settings, "BASE_DIR") else None
        if base_dir is None:
            self.skipTest("settings.BASE_DIR is not configured")
        asset_path = base_dir / "brit" / "static" / relative_path
        self.assertTrue(
            asset_path.exists(),
            f"Expected static asset {asset_path} to exist",
        )
        return asset_path.read_text(encoding="utf-8")

    def test_filter_sticky_uses_shared_offset_and_not_topnav_alone(self):
        css = self._read_asset("css/filtered-list.css")

        self.assertIn("top: var(--brit-sticky-offset);", css)
        self.assertNotIn("top: calc(56px + 1rem);", css)


class LetterIndexThemeAssetTests(SimpleTestCase):
    """The A-Z letter bar must not fall back to stock-Bootstrap blue states.

    Bootstrap's ``.page-link:focus`` reads ``--bs-pagination-focus-color`` and
    ``--bs-pagination-focus-box-shadow``, separate from the hover/active
    properties, so those must be recolored to the BRIT primary too.
    """

    def test_letter_index_overrides_pagination_focus_state(self):
        css = (Path(settings.BASE_DIR) / "brit/static/css/filtered-list.css").read_text(
            encoding="utf-8"
        )
        block = css.split(".letter-index .pagination {", 1)[1].split("}", 1)[0]

        self.assertIn("--bs-pagination-focus-color: var(--bs-primary);", block)
        self.assertIn(
            "--bs-pagination-focus-box-shadow: 0 0 0 .15rem rgba(var(--bs-primary-rgb), .25);",
            block,
        )


class BreadcrumbRailGlobalStylingAssetTests(SimpleTestCase):
    """Asset-level regression tests for the global .page-breadcrumb-rail styling.

    The breadcrumb rail is rendered by base.html on every page that does not
    override ``{% block page_chrome %}``. Its styling must live in the global
    theme (``brit-theme.css``) — not in a component stylesheet — so the rail
    has a consistent height, sticky position, background, and bottom margin on
    every page without per-page spacing hacks.
    """

    def _read_asset(self, relative_path):
        base_dir = Path(settings.BASE_DIR) if hasattr(settings, "BASE_DIR") else None
        if base_dir is None:
            self.skipTest("settings.BASE_DIR is not configured")
        asset_path = base_dir / "brit" / "static" / relative_path
        self.assertTrue(
            asset_path.exists(),
            f"Expected static asset {asset_path} to exist",
        )
        return asset_path.read_text(encoding="utf-8")

    def test_brit_theme_css_defines_page_breadcrumb_rail(self):
        """The rail must be styled globally in brit-theme.css."""
        css = self._read_asset("css/brit-theme.css")

        self.assertIn(".page-breadcrumb-rail", css)

    def test_brit_theme_css_makes_rail_sticky_below_topnav(self):
        css = self._read_asset("css/brit-theme.css")

        # The rail must stick below the fixed topnav.
        self.assertRegex(
            css,
            r"\.page-breadcrumb-rail\s*\{[^}]*position:\s*sticky",
        )
        self.assertRegex(
            css,
            r"\.page-breadcrumb-rail\s*\{[^}]*top:\s*var\(--brit-topnav-height\)",
        )

    def test_brit_theme_css_gives_rail_consistent_min_height(self):
        css = self._read_asset("css/brit-theme.css")

        self.assertRegex(
            css,
            r"\.page-breadcrumb-rail\s*\{[^}]*min-height:\s*var\(--brit-breadcrumb-rail-height\)",
        )

    def test_brit_theme_css_gives_rail_opaque_background(self):
        """The rail needs an opaque background so scrolling content does not show through."""
        css = self._read_asset("css/brit-theme.css")

        self.assertRegex(
            css,
            r"\.page-breadcrumb-rail\s*\{[^}]*background",
        )

    def test_brit_theme_css_gives_rail_bottom_margin(self):
        """A consistent margin-bottom replaces per-page spacing hacks."""
        css = self._read_asset("css/brit-theme.css")

        self.assertRegex(
            css,
            r"\.page-breadcrumb-rail\s*\{[^}]*margin-bottom",
        )

    def test_brit_theme_css_aligns_rail_content_with_page_gutter(self):
        css = self._read_asset("css/brit-theme.css")

        self.assertRegex(
            css,
            r"\.page-breadcrumb-rail\s*\{[^}]*padding:\s*0\.5rem "
            r"var\(--bs-gutter-x, 1\.5rem\)",
        )

    def test_brit_theme_css_defines_shared_sticky_offset_variables(self):
        """The shared custom properties must move to the global theme."""
        css = self._read_asset("css/brit-theme.css")

        self.assertIn("--brit-topnav-height: 56px", css)
        self.assertIn("--brit-breadcrumb-rail-height: 3rem", css)
        self.assertIn(
            "--brit-sticky-offset: calc(var(--brit-topnav-height)"
            " + var(--brit-breadcrumb-rail-height) + 1rem)",
            css,
        )

    def test_filtered_list_css_no_longer_redefines_shared_variables(self):
        """filtered-list.css must not re-declare the shared custom properties.

        They now live in the global theme; re-declaring them in a component
        stylesheet would create a maintenance hazard and shadow the global
        values on pages that load filtered-list.css.
        """
        css = self._read_asset("css/filtered-list.css")

        self.assertNotIn("--brit-topnav-height: 56px", css)
        self.assertNotIn("--brit-breadcrumb-rail-height: 3rem", css)
        # The sticky-offset variable must also not be re-declared here.
        self.assertNotIn("--brit-sticky-offset: calc(", css)

    def test_filtered_list_css_still_consumes_shared_offset(self):
        """filtered-list.css must still use the shared offset variable."""
        css = self._read_asset("css/filtered-list.css")

        self.assertIn("top: var(--brit-sticky-offset);", css)

    def test_waste_atlas_css_drops_per_page_margin_top_hack(self):
        """The atlas shell must not carry a per-page margin-top hack.

        The global breadcrumb rail margin-bottom now provides the spacing.
        """
        base_dir = Path(settings.BASE_DIR) if hasattr(settings, "BASE_DIR") else None
        if base_dir is None:
            self.skipTest("settings.BASE_DIR is not configured")
        asset_path = (
            base_dir
            / "sources"
            / "waste_collection"
            / "waste_atlas"
            / "static"
            / "css"
            / "waste_atlas.css"
        )
        self.assertTrue(
            asset_path.exists(),
            f"Expected static asset {asset_path} to exist",
        )
        css = asset_path.read_text(encoding="utf-8")

        # The .atlas-shell rule must not set margin-top.
        import re

        match = re.search(r"\.atlas-shell\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match, ".atlas-shell rule not found in waste_atlas.css")
        self.assertNotIn("margin-top", match.group(1))


class MapCardAssetTests(SimpleTestCase):
    def test_narrow_map_cards_reserve_space_for_basemap_attribution(self):
        css = (Path(settings.BASE_DIR) / "brit/static/css/brit-theme.css").read_text(
            encoding="utf-8"
        )
        narrow_map = css.partition("@container card-map (max-width: 360px)")[2]
        self.assertRegex(
            narrow_map.partition("}")[0],
            r"\.leaflet-control-scale\s*\{[^}]*margin-bottom: 2\.5rem",
        )


class ReviewPanelAssetTests(SimpleTestCase):
    def test_review_panel_spacing_and_action_colors(self):
        import re

        css = (
            Path(settings.BASE_DIR) / "brit/static/css/sample_detail_v2.css"
        ).read_text(encoding="utf-8")
        panel = re.search(r"\.sdv2-review-panel\s*\{([^}]*)\}", css)
        self.assertIsNotNone(panel)
        self.assertIn("margin-bottom: 1rem;", panel.group(1))
        self.assertRegex(
            css,
            r"\.sdv2 #review-panel a\.btn-(?:success|danger)[^{]*\{[^}]*color: #fff;",
        )


class NarrativeSpacingAssetTests(SimpleTestCase):
    def test_about_body_spacing_rules(self):
        import re

        css = (
            Path(settings.BASE_DIR) / "brit/static/css/sample_detail_v2.css"
        ).read_text(encoding="utf-8")
        match = re.search(r"\.sdv2-about-body\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match)
        self.assertIn("white-space: normal;", match.group(1))
        self.assertNotIn("pre-wrap", match.group(1))
        match = re.search(r"\.sdv2-about-body\s*>\s*p:last-child\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match)
        self.assertIn("margin-bottom: 0;", match.group(1))


class PropertiesTableAssetTests(SimpleTestCase):
    def test_only_edit_cell_disables_wrapping(self):
        import re

        css = (
            Path(settings.BASE_DIR) / "brit/static/css/sample_detail_v2.css"
        ).read_text(encoding="utf-8")
        self.assertNotRegex(css, r"\.sdv2-properties-table td:last-child\s*\{")
        edit = re.search(
            r"\.sdv2-properties-table td\.sdv2-edit-cell\s*\{([^}]*)\}", css
        )
        self.assertIsNotNone(edit)
        self.assertIn("white-space: nowrap;", edit.group(1))
        comment = re.search(
            r"\.sdv2-properties-table td\.sdv2-comment-cell\s*\{([^}]*)\}", css
        )
        self.assertIsNotNone(comment)
        self.assertIn("overflow-wrap: anywhere;", comment.group(1))

    def test_scenario_parameters_source_cell_keeps_nowrap(self):
        import re

        css = (
            Path(settings.BASE_DIR) / "inventories/static/css/scenario_detail.css"
        ).read_text(encoding="utf-8")
        match = re.search(r"\.sri-parameters td:last-child\s*\{([^}]*)\}", css)
        self.assertIsNotNone(match)
        self.assertIn("white-space: nowrap;", match.group(1))


class ExplorerUrlNameTests(TestCase):
    """Explorer pages use canonical ``*-explorer`` URL names (issue #89)."""

    def test_explorer_url_names_resolve(self):
        self.assertEqual(reverse("maps-explorer"), "/maps/explorer/")
        self.assertEqual(reverse("utils-explorer"), "/utils/explorer/")
        self.assertEqual(reverse("properties-explorer"), "/utils/properties/explorer/")
        self.assertEqual(reverse("processes:explorer"), "/processes/explorer/")

    def test_legacy_dashboard_url_names_are_removed(self):
        from django.urls import NoReverseMatch

        for name in (
            "maps-dashboard",
            "utils-dashboard",
            "properties-dashboard",
            "processes:dashboard",
            "processes:processes-explorer",
        ):
            with self.subTest(url_name=name):
                with self.assertRaises(NoReverseMatch):
                    reverse(name)


class MapsExplorerTests(TestCase):
    """The Maps explorer uses the shared explorer-card pattern and links to all
    entity lists (issue #89)."""

    def test_explorer_links_to_all_entity_lists(self):
        response = self.client.get(reverse("maps-explorer"))

        self.assertEqual(response.status_code, 200)
        for url_name in (
            "maps_list",
            "region-list",
            "catchment-list",
            "location-list",
        ):
            with self.subTest(url_name=url_name):
                self.assertContains(response, reverse(url_name))

    def test_explorer_uses_shared_card_pattern(self):
        response = self.client.get(reverse("maps-explorer"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "explorer-card")

    def test_source_map_cards_require_a_contribution(self):
        url = reverse("maps-explorer")
        link = f'href="{reverse("roadside-tree-map")}"'
        self.assertContains(self.client.get(url), link)
        config = apps.get_app_config("roadside_trees")
        with patch.object(config, "map_explorer_cards", (), create=True):
            self.assertNotContains(self.client.get(url), link)

    def test_nuts_count_covers_only_the_current_vintage(self):
        from maps.models import NutsRegion, NutsVintage

        other_vintage = NutsVintage.objects.create(year=2024)
        for vintage in (NutsVintage.default(), other_vintage):
            NutsRegion.objects.create(
                name="Deutschland",
                nuts_id="DE",
                levl_code=0,
                cntr_code="DE",
                version=vintage,
                publication_status=NutsRegion.STATUS_PUBLISHED,
            )

        response = self.client.get(reverse("maps-explorer"))

        self.assertEqual(response.context["nuts_count"], 1)


class SidebarNavigationTests(TestCase):
    """Sidebar module entries point at primary lists and mark the active
    section from the resolved route, not the raw path (issue #89)."""

    @staticmethod
    def _active_link(url):
        return f'<a class="nav-link active" href="{url}"'

    def test_home_page_marks_home_nav_active(self):
        response = self.client.get(reverse("home"))

        self.assertContains(response, self._active_link(reverse("home")), html=False)

    def test_bibliography_sidebar_links_to_source_list(self):
        response = self.client.get(reverse("home"))

        self.assertContains(
            response,
            f'<a class="nav-link" href="{reverse("source-list")}">',
            html=False,
        )

    def test_maps_page_marks_maps_nav_active(self):
        response = self.client.get(reverse("maps_list"), follow=True)

        self.assertContains(
            response, self._active_link(reverse("maps_list")), html=False
        )

    def test_materials_page_marks_only_materials_nav_active(self):
        response = self.client.get(reverse("sample-list"), follow=True)

        self.assertContains(
            response, self._active_link(reverse("sample-list")), html=False
        )
        self.assertNotContains(
            response, self._active_link(reverse("maps_list")), html=False
        )

    def test_collection_list_marks_sources_nav_active(self):
        """Waste Collection stays under Sources, so its pages highlight Sources."""
        response = self.client.get(reverse("collection-list"), follow=True)

        self.assertContains(
            response, self._active_link(reverse("sources-explorer")), html=False
        )

    def test_waste_atlas_marks_waste_atlas_nav_active(self):
        response = self.client.get(reverse("waste-atlas-overview"), follow=True)

        self.assertContains(
            response, self._active_link(reverse("waste-atlas-overview")), html=False
        )
        self.assertNotContains(
            response, self._active_link(reverse("sources-explorer")), html=False
        )

    def test_about_page_marks_about_nav_active(self):
        response = self.client.get(reverse("about"))

        self.assertContains(response, self._active_link(reverse("about")), html=False)


class AppShellDesignSystemTests(SimpleTestCase):
    """The shell (top bar, footer, theme) is shared by every module, so the
    design system must be declared there once instead of per page."""

    def _theme_css(self):
        return (Path(settings.BASE_DIR) / "brit/static/css/brit-theme.css").read_text(
            encoding="utf-8"
        )

    def test_theme_declares_shared_design_tokens(self):
        css = self._theme_css()

        for token in (
            "--brit-canvas:",
            "--brit-surface:",
            "--brit-border:",
            "--brit-text:",
            "--brit-accent:",
            "--brit-radius:",
            "--brit-shadow-sm:",
        ):
            with self.subTest(token=token):
                self.assertIn(token, css)

    def test_topbar_renders_product_name(self):
        html = render_to_string("partials/_topbar.html")

        self.assertIn("<span>BRIT</span>", html)
        self.assertIn("Bioresource Information Tool", html)

    def test_footer_uses_compact_site_footer(self):
        html = render_to_string("partials/_footer.html")

        self.assertIn('class="site-footer mt-auto"', html)
        self.assertIn(reverse("privacypolicy"), html)
        self.assertIn(reverse("about"), html)
        self.assertIn("https://github.com/lueho/BRIT", html)
        self.assertNotIn("bg-light", html)

    def test_base_layouts_do_not_load_unused_google_font(self):
        for template in ("base.html", "base_iframe.html"):
            with self.subTest(template=template):
                self.assertNotIn("fonts.googleapis.com", render_to_string(template))

    def test_empty_card_footers_are_hidden_even_with_flex_utilities(self):
        css = self._theme_css()

        self.assertRegex(
            css, r"\.card-footer:not\(:has\(\*\)\)\s*\{\s*display:\s*none\s*!important"
        )

    def test_scroll_to_top_is_a_floating_control_with_a_target(self):
        css = self._theme_css()
        base = (Path(settings.BASE_DIR) / "brit/templates/base.html").read_text(
            encoding="utf-8"
        )

        self.assertRegex(css, r"\.scroll-to-top\s*\{[^}]*position:\s*fixed")
        self.assertIn('id="page-top"', base)
        self.assertIn('href="#page-top"', base)
