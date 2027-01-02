from django.apps import AppConfig

from brit.navigation import ModuleLink


class SourcesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sources"
    module_link = ModuleLink(
        label="Sources",
        url_name="sources-explorer",
        icon="fa-diagram-project",
        order=30,
        app_labels=("sources",),
        image_path="img/sources_cover_card.png",
        image_alt="Sources Module Cover Image",
        description=(
            "Bioresources are generated in various ways. This module provides "
            "models for sources of bioresources."
        ),
        card_icon="fa-expand-arrows-alt",
        image_container="card-img",
        image_padding=True,
    )
    brit_url_mounts = (
        ("sources/", "sources.urls"),
        ("", "sources.public_urls"),
    )

    def ready(self):
        from brit.sitemap_registry import register_sitemap_items
        from sources.registry import initialize_source_domain_registry
        from sources.sitemap import SITEMAP_ITEMS
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Sources",
            url_name="sources-explorer",
        )

        register_sitemap_items(SITEMAP_ITEMS)
        initialize_source_domain_registry()
