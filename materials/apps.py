from django.apps import AppConfig

from brit.navigation import ModuleLink
from utils.object_management.registry import owned, reviewable


class MaterialsConfig(AppConfig):
    name = "materials"
    review_related_fields = ("material", "sample")
    module_link = ModuleLink(
        label="Materials",
        url_name="sample-list",
        icon="fa-leaf",
        order=20,
        app_labels=("materials",),
        image_path="img/materials_cover_card.png",
        image_alt="Materials Module Cover Image",
        description=(
            "This is a database of materials that are bioresources found in the "
            "implemented case studies. It characterizes the material composition "
            "and its seasonal change."
        ),
        image_container="card-img",
    )
    brit_url_mounts = (("materials/", "materials.urls"),)
    object_policies = {
        "analyticalmethod": reviewable(),
        "basematerial": reviewable(),
        "componentmeasurement": reviewable(parent_path="sample"),
        "composition": owned("sample"),
        "material": reviewable(),
        "materialcategory": reviewable(),
        "materialcomponent": reviewable(),
        "materialcomponentgroup": reviewable(),
        "materialproperty": reviewable(),
        "materialpropertygroup": reviewable(),
        "materialpropertyvalue": reviewable(
            parent_path="sample", published_attachment="collaborator"
        ),
        "sample": reviewable(property_model="materialpropertyvalue"),
        "sampleauthor": owned("sample"),
        "sampleexternalrecord": owned("sample"),
        "samplegroup": reviewable(),
        "sampleseries": reviewable(),
    }

    def ready(self):
        import materials.exports  # noqa: F401
        from brit.sitemap_registry import register_sitemap_items
        from materials.sitemap import SITEMAP_ITEMS
        from utils.object_management.review_hooks import register_breadcrumb_module

        register_breadcrumb_module(
            self.label,
            label="Materials",
            url_name="materials-explorer",
        )

        register_sitemap_items(SITEMAP_ITEMS)
