import logging
from importlib import import_module

from django.apps import AppConfig

from bibliography.apps import UrlSourceType
from utils.object_management.registry import reviewable

logger = logging.getLogger(__name__)


class WasteCollectionConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sources.waste_collection"
    biocycle_links = (("collection-list", "Household Waste Collection"),)
    url_source_types = (
        UrlSourceType(
            value="waste_flyer",
            label="WasteFlyer",
            check_task="check_wasteflyer_url",
        ),
    )
    review_priority_models = (
        "collection",
        "collectionpropertyvalue",
        "aggregatedcollectionpropertyvalue",
    )
    review_related_fields = ("catchment", "waste_category", "collection_system")
    navigation_section = "sources"
    privileged_role_permissions = {
        "analysis_api": (("collection", "access_analysis_api"),),
    }
    object_policies = {
        "aggregatedcollectionpropertyvalue": reviewable(
            parent_path="collections",
            published_attachment="read",
            generated=("is_derived", "derived_from"),
        ),
        "binconfiguration": reviewable(),
        "collection": reviewable(property_model="collectionpropertyvalue"),
        "collectioncatchment": reviewable(),
        "collectioncountoptions": reviewable(),
        "collectionfrequency": reviewable(),
        "collectionpropertyvalue": reviewable(
            parent_path="collection",
            published_attachment="read",
            generated=("is_derived", "derived_from"),
        ),
        "collectionseason": reviewable(),
        "collectionsystem": reviewable(),
        "collector": reviewable(),
        "feesystem": reviewable(),
        "wastecategory": reviewable(),
        "wastecomponent": reviewable(),
        "wasteflyer": reviewable(check_url=True),
    }
    verbose_name = "Sources / Waste Collection"

    def ready(self):
        try:
            exports = import_module("sources.waste_collection.exports")
            exports.register_exports()
        except Exception:
            logger.exception("Failed to register waste_collection exports.")

        try:
            review_hooks = import_module("sources.waste_collection.review_hooks")
            review_hooks.register_review_hooks()
        except Exception:
            logger.exception("Failed to register waste_collection review hooks.")

        try:
            signal_module = import_module("sources.waste_collection.signals")
        except Exception:
            logger.exception("Failed to import waste_collection signal handlers.")
            return

        try:
            from django.db.models.signals import (
                m2m_changed,
                post_delete,
                post_save,
            )

            CollectionPropertyValue = self.get_model("CollectionPropertyValue")
            post_save.connect(
                signal_module.sync_derived_cpv_on_save,
                sender=CollectionPropertyValue,
                dispatch_uid="waste_collection.sync_derived_cpv_on_save",
            )
            post_delete.connect(
                signal_module.sync_derived_cpv_on_delete,
                sender=CollectionPropertyValue,
                dispatch_uid="waste_collection.sync_derived_cpv_on_delete",
            )
        except LookupError:
            logger.warning(
                "Waste collection signal registration skipped because CollectionPropertyValue could not be resolved."
            )

        try:
            AggregatedCollectionPropertyValue = self.get_model(
                "AggregatedCollectionPropertyValue"
            )
            post_save.connect(
                signal_module.sync_derived_acpv_on_save,
                sender=AggregatedCollectionPropertyValue,
                dispatch_uid="waste_collection.sync_derived_acpv_on_save",
            )
            post_delete.connect(
                signal_module.sync_derived_acpv_on_delete,
                sender=AggregatedCollectionPropertyValue,
                dispatch_uid="waste_collection.sync_derived_acpv_on_delete",
            )
            m2m_changed.connect(
                signal_module.sync_derived_acpv_on_collections_changed,
                sender=AggregatedCollectionPropertyValue.collections.through,
                dispatch_uid="waste_collection.sync_derived_acpv_on_collections_changed",
            )
        except LookupError:
            logger.warning(
                "Waste collection signal registration skipped because AggregatedCollectionPropertyValue could not be resolved."
            )
