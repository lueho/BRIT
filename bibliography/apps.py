from dataclasses import dataclass

from django.apps import AppConfig

from brit.navigation import ModuleLink
from utils.apps import app_contributions
from utils.object_management.registry import owned, reviewable


@dataclass(frozen=True)
class UrlSourceType:
    """A domain-specific URL reference displayed after bibliographic entries."""

    value: str
    label: str
    check_task: str


def get_url_source_types():
    return {item.value: item for item in app_contributions("url_source_types")}


class BibliographyConfig(AppConfig):
    name = "bibliography"
    module_link = ModuleLink(
        label="Bibliography",
        url_name="source-list",
        icon="fa-book",
        order=60,
        app_labels=("bibliography",),
        image_path="img/bibliography_cover_card.png",
        image_alt="Bibliography Module Cover Image",
        description=(
            "This is a library of sources that contain valuable information about "
            "bioresources. The sources can be explored and managed here. Any "
            "source from the library can be referred to in the respective models "
            "in the other modules."
        ),
    )
    brit_url_mounts = (("bibliography/", "bibliography.urls"),)
    role_crud_models = {"librarians": ("author", "licence", "source")}
    object_policies = {
        "author": reviewable(),
        "licence": reviewable(),
        "source": reviewable(check_url=True),
        "sourceauthor": owned("source"),
    }

    def ready(self):
        from bibliography.review_hooks import register_source_review_hooks
        from bibliography.sitemap import SITEMAP_ITEMS
        from brit.sitemap_registry import register_sitemap_items
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Bibliography",
            url_name="bibliography-explorer",
        )

        register_source_review_hooks(self.apps)
        register_sitemap_items(SITEMAP_ITEMS)
