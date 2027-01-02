"""Citations included in the review context of objects that reference sources."""

from django.core.exceptions import FieldDoesNotExist

from utils.object_management.review_hooks import register_review_context_enricher


def register_source_review_hooks(apps):
    source = apps.get_model("bibliography.Source")
    # Include reverse relations (Author) and inherited fields on proxy models.
    for model in apps.get_models():
        try:
            field = model._meta.get_field("sources")
        except FieldDoesNotExist:
            continue
        if field.many_to_many and field.related_model is source:
            register_review_context_enricher(model._meta.label_lower, source_context)


def source_context(obj):
    return {"sources": serialize_review_sources(obj)}


def serialize_review_sources(obj):
    return [
        {
            "id": source.pk,
            "type": source.type,
            "title": source.title,
            "abbreviation": source.abbreviation,
            "url": source.url,
            "url_valid": source.url_valid,
            "url_checked": source.url_checked.isoformat()
            if source.url_checked
            else None,
            "url_valid_is_advisory": True,
            "doi": source.doi,
            "abstract": source.abstract,
            "year": source.year,
        }
        for source in obj.sources.order_by("pk")
    ]
