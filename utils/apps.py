from django.apps import AppConfig, apps


def app_contributions(attribute):
    """Collect a sequence declared on each app config in installation order."""
    return tuple(
        item
        for config in apps.get_app_configs()
        for item in getattr(config, attribute, ())
    )


class UtilsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "utils"

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items
        from utils.object_management.review_hooks import register_breadcrumb_module
        from utils.sitemap import SITEMAP_ITEMS
        from utils.widgets import patch_tomselect_selected_options

        register_breadcrumb_module(
            self.label,
            label="Utilities",
            url_name="utils-explorer",
        )

        register_sitemap_items(SITEMAP_ITEMS)
        patch_tomselect_selected_options()
