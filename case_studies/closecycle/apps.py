from django.apps import AppConfig

from inventories.providers import ScenarioLink
from utils.object_management.registry import PUBLIC_CATALOGUE, owned, reviewable

from .featured import FEATURED_DESTINATIONS


class ClosecycleConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "case_studies.closecycle"
    throttled_api_prefixes = (
        "/closecycle/api/showcase/geojson/",
        "/closecycle/api/showcase/version/",
    )
    review_related_fields = ("material", "catchment")
    featured_destinations = FEATURED_DESTINATIONS
    brit_url_mounts = (("closecycle/", "case_studies.closecycle.urls"),)
    scenario_links = (
        ScenarioLink(
            name="showcase",
            model="closecycle.Showcase",
            label="CLOSECYCLE showcase",
            autocomplete_url="showcase-autocomplete",
            help_text="CLOSECYCLE showcase whose inventory this scenario "
            "evaluates within its TBN region.",
        ),
    )
    object_policies = {
        "biogasplantssweden": PUBLIC_CATALOGUE,
        "showcase": reviewable(),
        "showcasematerial": owned("showcase"),
        "showcaseprocess": owned("showcase"),
    }

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items
        from case_studies.closecycle.sitemap import SITEMAP_ITEMS

        register_sitemap_items(SITEMAP_ITEMS)
