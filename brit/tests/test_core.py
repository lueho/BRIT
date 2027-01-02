"""Check installations in fresh Django processes without preloaded domain apps."""

import os
import subprocess
import sys
from unittest.mock import patch

from django.test import SimpleTestCase

SOURCE_MODELS = {
    "roadside_trees": "HamburgRoadsideTrees",
    "urban_green_spaces": "HamburgGreenAreas",
    "greenhouses": "NantesGreenhouses",
    "waste_collection": "WasteCollection",
    "sotasen": None,
}


class CoreInstallationTests(SimpleTestCase):
    def test_core_bootstraps_and_serves_pages_without_domain_packages(self):
        self.check_installation(BRIT_CORE_ONLY="1")

    def test_each_source_domain_can_run_without_the_others(self):
        for domain in ("", *SOURCE_MODELS):
            with self.subTest(domain=domain):
                self.check_installation(BRIT_CORE_ONLY="0", BRIT_SOURCE_DOMAINS=domain)

    def test_waste_collection_can_run_without_waste_atlas(self):
        self.check_installation(
            BRIT_CORE_ONLY="0",
            BRIT_SOURCE_DOMAINS="waste_collection",
            BRIT_PRODUCTS="closecycle,simucf",
        )

    def test_inventories_can_run_without_products(self):
        self.check_installation(
            BRIT_CORE_ONLY="0", BRIT_SOURCE_DOMAINS="", BRIT_PRODUCTS=""
        )

    def check_installation(self, **settings):
        env = os.environ.copy()
        env.pop("BRIT_PRODUCTS", None)
        result = subprocess.run(
            [sys.executable, "-m", __name__],
            env={
                **env,
                **settings,
                "DJANGO_SETTINGS_MODULE": "brit.tests.core_settings",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


def check_installation():
    import django
    from django.core.management import call_command

    core_only = os.environ["BRIT_CORE_ONLY"] == "1"
    domain = "" if core_only else os.environ["BRIT_SOURCE_DOMAINS"]
    products = os.environ.get("BRIT_PRODUCTS", "waste_atlas,closecycle,simucf").split(
        ","
    )
    has_atlas = domain == "waste_collection" and "waste_atlas" in products

    # Make imports in middleware, templates, URLconfs and ready() fail just
    # as they would if the disabled packages were absent from the distribution.
    if core_only:
        unavailable = (
            "bibliography",
            "case_studies",
            "distributions",
            "interfaces",
            "inventories",
            "layer_manager",
            "maps",
            "materials",
            "processes",
            "sources",
        )
    else:
        unavailable = [f"sources.{name}" for name in SOURCE_MODELS if name != domain]
        if not has_atlas:
            unavailable.append("sources.waste_collection.waste_atlas")
        if "closecycle" not in products:
            unavailable.append("case_studies")
        if "simucf" not in products:
            unavailable.append("interfaces")
    for package in unavailable:
        assert package not in sys.modules, package
        sys.modules[package] = None

    django.setup()
    call_command("check")
    check_waste_collection_integrations(domain == "waste_collection", has_atlas)
    if core_only:
        check_core()
    else:
        check_domain(domain, has_atlas, products)


def check_waste_collection_integrations(installed, has_atlas):
    from django.conf import settings
    from django.http import HttpResponse
    from django.test import RequestFactory, override_settings
    from django.urls import Resolver404, resolve

    from brit.middleware import AnonymousRateLimitMiddleware
    from brit.sitemap_registry import get_sitemap_items
    from users.roles import MANAGED_ROLES
    from utils.object_management.registry import MODEL_POLICIES
    from utils.object_management.review_queue import ReviewItemCollector

    assert ("analysis_api" in MANAGED_ROLES) == installed
    assert ("/projects/brit-eu/" in get_sitemap_items()) == has_atlas
    assert ("/r-analysis/" in get_sitemap_items()) == has_atlas
    assert ("/waste_collection/waste-atlas/map/" in get_sitemap_items()) == has_atlas
    for path in (
        "/waste_collection/waste-atlas/map/",
        "/waste_collection/api/waste-atlas/map/",
        "/r-analysis/",
        "/projects/brit-eu/",
    ):
        try:
            resolve(path)
        except Resolver404:
            assert not has_atlas, path
        else:
            assert has_atlas, path
    assert (
        "cleanup-orphaned-waste-flyers" in settings.CELERY_BEAT_SCHEDULE
    ) == installed
    assert ("waste_collection.collection" in MODEL_POLICIES) == installed
    assert bool(ReviewItemCollector._priority_models()) == installed
    with override_settings(ANONYMOUS_RATE_LIMIT_PER_MINUTE=1):
        middleware = AnonymousRateLimitMiddleware(lambda request: HttpResponse())
        request = RequestFactory().get(
            "/waste_collection/waste-atlas/api/collection-system/"
        )
        assert middleware(request).status_code == 200
        assert middleware(request).status_code == (200 if has_atlas else 429)


def check_domain(domain, has_atlas, products):
    from django.contrib import admin
    from django.db.migrations.loader import MigrationLoader
    from django.test import Client
    from django.urls import resolve, reverse

    from brit.sitemap_registry import get_sitemap_items
    from inventories.forms import ScenarioModelForm
    from inventories.models import InventoryAlgorithm, Scenario
    from maps.management.commands.warm_geojson_cache import Command
    from maps.models import GeoDataset
    from maps.signals import invalidate_region_boundary_cache
    from users.roles import MANAGED_ROLES
    from utils.object_management.registry import MODEL_POLICIES

    loader = MigrationLoader(None)
    loader.graph.validate_consistency()
    has_showcases = "closecycle" in products
    fields = loader.project_state().models["inventories", "scenario"].fields
    assert ("showcase" in fields) == has_showcases
    assert hasattr(Scenario, "showcase") == has_showcases
    assert ("showcase" in ScenarioModelForm.base_fields) == has_showcases
    scenario_admin = admin.site.get_model_admin(Scenario)
    assert ("showcase" in scenario_admin.autocomplete_fields) == has_showcases
    assert ("/closecycle/showcases/" in get_sitemap_items()) == has_showcases
    assert ("/interfaces/simucf/form/" in get_sitemap_items()) == ("simucf" in products)
    modules = ["inventories.algorithms"]
    if domain == "roadside_trees":
        modules.append("flexibi_hamburg")
    if domain and domain != "waste_collection":
        path = f"sources.{domain}.inventory.algorithms"
        modules.append(path)
        assert InventoryAlgorithm.available_functions(path)
    assert InventoryAlgorithm.available_modules() == modules

    assert "librarians" in MANAGED_ROLES
    if domain == "greenhouses":
        assert "greenhouses.greenhouse" in MODEL_POLICIES
        resolve(reverse("greenhouse-list"))
    home = Client().get(reverse("home")).content
    assert b"Browse the modules" in home
    assert (b"CLOSECYCLE showcases" in home) == has_showcases
    assert (b"Waste Atlas" in home) == has_atlas
    if domain == "waste_collection":
        resolve(reverse("collection-list"))

    names = {"NutsRegion"}
    if SOURCE_MODELS.get(domain):
        names.add(SOURCE_MODELS[domain])
    choices = dict(GeoDataset._meta.get_field("model_name").choices)
    assert set(choices) == names, choices
    flags = Command().create_parser("manage.py", "warm_geojson_cache").format_help()
    assert ("--trees" in flags) == (domain == "roadside_trees")
    assert ("--collections" in flags) == (domain == "waste_collection")
    with patch("maps.signals.clear_geojson_cache_pattern") as clear:
        invalidate_region_boundary_cache(sender=None, instance=None)
        patterns = [call.args[0] for call in clear.call_args_list]
        assert "region_geojson:*" in patterns
        assert ("waste_atlas_change_overlay:*" in patterns) == has_atlas


def check_core():
    from tempfile import TemporaryDirectory

    from django.conf import settings
    from django.core.management import call_command
    from django.template.loader import render_to_string
    from django.test import Client, override_settings
    from django.urls import resolve

    from brit.sitemap_registry import get_sitemap_items
    from users.roles import MANAGED_ROLES
    from utils.object_management.registry import MODEL_POLICIES
    from utils.object_management.review_hooks import get_breadcrumb_module
    from utils.properties.models import Property

    client = Client()
    call_command("bootstrap_database", verbosity=0)
    call_command("sync_roles", apply=True)
    call_command("sync_roles", check=True)
    assert not Property.objects.filter(name="number of collection points").exists()
    assert set(MODEL_POLICIES) == {"properties.property", "properties.unit"}
    assert "librarians" not in MANAGED_ROLES
    assert get_breadcrumb_module("maps") is None
    assert set(settings.CELERY_BEAT_SCHEDULE) == {
        "cleanup-expired-user-exports",
        "cleanup-expired-registrations",
    }
    # A plain staticfiles URL can silently refer to a disabled app's assets.
    storages = {
        **settings.STORAGES,
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.ManifestStaticFilesStorage",
        },
    }
    with (
        TemporaryDirectory() as root,
        override_settings(STATIC_ROOT=root, STORAGES=storages, DEBUG=False),
    ):
        call_command("collectstatic", interactive=False, verbosity=0)
        render_to_string("base_iframe.html")
        for path in ("/health/", "/users/login/", "/sitemap.xml", *get_sitemap_items()):
            resolve(path)
            response = client.get(path)
            assert response.status_code == 200, (path, response.status_code)
        home = client.get("/home/").content
    assert b"Browse the modules" not in home
    assert b"Waste Atlas" not in home
    assert b"Featured tools" not in home


if __name__ == "__main__":
    check_installation()
