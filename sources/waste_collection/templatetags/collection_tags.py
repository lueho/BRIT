from django import template

from sources.waste_collection.description_formatting import (
    normalize_collection_description,
)
from utils.object_management.templatetags.moderation_tags import markdown_to_html

register = template.Library()


@register.filter
def collection_description_to_html(value):
    return markdown_to_html(normalize_collection_description(value))
