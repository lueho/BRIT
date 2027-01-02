from django.apps import AppConfig

from utils.object_management.registry import reviewable


class SimucfConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "interfaces.simucf"
    brit_url_mounts = (("interfaces/simucf/", "interfaces.simucf.urls"),)
    object_policies = {
        "inputmaterial": reviewable(),
    }

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items
        from interfaces.simucf.sitemap import SITEMAP_ITEMS

        register_sitemap_items(SITEMAP_ITEMS)
