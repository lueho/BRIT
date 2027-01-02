from django.apps import AppConfig

from brit.navigation import SiteLink


class BRITConfig(AppConfig):
    name = "brit"
    site_links = (
        SiteLink("Learning", "learning", "fa-graduation-cap", 20),
        SiteLink("About", "about", "fa-info-circle", 40),
        SiteLink("Privacy Policy", "privacypolicy", "fa-shield-alt", 50),
    )

    def ready(self):
        from brit.sitemap import SITEMAP_ITEMS
        from brit.sitemap_registry import register_sitemap_items

        register_sitemap_items(SITEMAP_ITEMS)
