from django.apps import AppConfig

from inventories.providers import InventoryProvider


class SotasenConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sources.sotasen"
    inventory_provider = InventoryProvider("sources.sotasen.inventory.algorithms")
    navigation_section = "sources"
    verbose_name = "Sources / Sötåsen"
