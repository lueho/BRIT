from django.apps import AppConfig

from inventories.providers import InventoryProvider
from utils.object_management.registry import PUBLIC_CATALOGUE


class UrbanGreenSpacesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sources.urban_green_spaces"
    inventory_provider = InventoryProvider(
        "sources.urban_green_spaces.inventory.algorithms",
        moved_functions={
            "hamburg_park_production": (
                "flexibi_hamburg",
                "case_studies.flexibi_hamburg.algorithms",
                "sources.roadside_trees.inventory.algorithms",
            ),
        },
    )
    navigation_section = "sources"
    object_policies = {
        "hamburggreenareas": PUBLIC_CATALOGUE,
    }
    verbose_name = "Sources / Urban Green Spaces"
