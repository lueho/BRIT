from importlib import import_module

from django.apps import AppConfig

from inventories.providers import InventoryProvider
from maps.contracts import MapExplorerCard
from utils.object_management.registry import PUBLIC_CATALOGUE


class RoadsideTreesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sources.roadside_trees"
    map_explorer_cards = (
        MapExplorerCard(
            title="Roadside trees",
            description="Explore published datasets together and zoom in to individual trees.",
            icon_class="fas fa-tree",
            url_name="roadside-tree-map",
        ),
    )
    inventory_provider = InventoryProvider(
        "sources.roadside_trees.inventory.algorithms",
        alias="flexibi_hamburg",
        legacy_paths=("case_studies.flexibi_hamburg.algorithms",),
    )
    navigation_section = "sources"
    object_policies = {
        "hamburgroadsidetrees": PUBLIC_CATALOGUE,
    }
    verbose_name = "Sources / Roadside Trees"

    def ready(self):
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Roadside Trees",
            url_name=None,
            parent_label="Sources",
            parent_url_name="sources-explorer",
        )
        exports = import_module("sources.roadside_trees.exports")
        exports.register_exports()
