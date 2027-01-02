from django.apps import AppConfig

from utils.object_management.registry import reviewable


class PropertiesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "utils.properties"
    object_policies = {
        "property": reviewable(),
        "unit": reviewable(),
    }

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items
        from utils.object_management.review_hooks import register_breadcrumb_module
        from utils.properties.sitemap import SITEMAP_ITEMS

        register_breadcrumb_module(
            self.label,
            label="Properties",
            url_name="properties-explorer",
        )

        register_sitemap_items(SITEMAP_ITEMS)
