from django.apps import AppConfig

from brit.navigation import ModuleLink
from inventories.providers import InventoryProvider
from utils.object_management.registry import owned, reviewable


class InventoriesConfig(AppConfig):
    name = "inventories"
    review_related_fields = ("catchment", "material")
    inventory_provider = InventoryProvider("inventories.algorithms")
    module_link = ModuleLink(
        label="Inventories",
        url_name="scenario-list",
        icon="fa-chart-bar",
        order=50,
        app_labels=("inventories",),
        image_path="img/cover_card_inventories.png",
        image_alt="Inventories Module Cover Image",
        description=(
            "Inventories are case studies about which bioresources are available "
            "in a given region. Explore ready case studies from our research "
            "projects or create your own scenarios."
        ),
        image_padding=True,
    )
    brit_url_mounts = (("inventories/", "inventories.urls"),)
    object_policies = {
        "factorlookupentry": owned("table"),
        "factorlookuptable": reviewable(),
        "inventoryfactor": reviewable(),
        "inventorystream": owned("scenario"),
        "scenario": reviewable(),
        "scenarioinventoryconfiguration": owned("scenario"),
        "streamfactor": owned("stream__scenario"),
        "streamfilter": owned("stream__scenario"),
        "streamtemplate": reviewable(),
        "streamtemplatefactor": owned("template"),
        "streamtemplatefilter": owned("template"),
        "temporalprofile": reviewable(),
        "temporalprofileshare": owned("profile"),
    }

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items
        from inventories.sitemap import SITEMAP_ITEMS
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Inventories",
            url_name="inventories-explorer",
        )

        register_sitemap_items(SITEMAP_ITEMS)
