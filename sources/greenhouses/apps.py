from importlib import import_module

from django.apps import AppConfig

from inventories.providers import InventoryProvider
from utils.object_management.registry import PUBLIC_CATALOGUE, owned, reviewable


class GreenhousesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sources.greenhouses"
    inventory_provider = InventoryProvider(
        "sources.greenhouses.inventory.algorithms",
        moved_functions={"nantes_greenhouse_yield": ("inventories.algorithms",)},
    )
    navigation_section = "sources"
    object_policies = {
        "culture": reviewable(),
        "greenhouse": reviewable(),
        "greenhousegrowthcycle": owned("greenhouse"),
        "growthshare": owned("timestepset__growth_cycle__greenhouse"),
        "growthtimestepset": owned("growth_cycle__greenhouse"),
        "nantesgreenhouses": PUBLIC_CATALOGUE,
    }
    verbose_name = "Sources / Greenhouses"

    def ready(self):
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Greenhouses",
            url_name=None,
            parent_label="Sources",
            parent_url_name="sources-explorer",
        )
        exports = import_module("sources.greenhouses.exports")
        exports.register_exports()
