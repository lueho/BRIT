from django.utils.html import format_html, format_html_join
from django.utils.translation import ngettext

from .models import UserCreatedObject
from .policy import visible_queryset


def visible_private_objects(user, objects):
    """Return visible private objects in input order, without duplicates."""
    unique_objects = []
    seen_ids = set()
    for obj in objects:
        if obj is None or obj.pk is None or obj.pk in seen_ids:
            continue
        seen_ids.add(obj.pk)
        unique_objects.append(obj)
    if not unique_objects:
        return []

    model = type(unique_objects[0])
    visible_private_ids = set(
        visible_queryset(user, model._base_manager.filter(pk__in=seen_ids))
        .filter(publication_status=UserCreatedObject.STATUS_PRIVATE)
        .values_list("pk", flat=True)
    )
    return [obj for obj in unique_objects if obj.pk in visible_private_ids]


def format_private_linked_objects_warning(groups):
    """Format a safe warning for grouped private linked objects.

    ``groups`` contains ``(objects, singular_label, plural_label)`` triples.
    Objects must already be visibility-filtered and ordered by the caller.
    """
    sentences = []
    total_count = 0
    for objects, singular_label, plural_label in groups:
        objects = list(objects)
        if not objects:
            continue
        count = len(objects)
        total_count += count
        links = format_html_join(
            ", ",
            '<a href="{}">{}</a>',
            ((obj.get_absolute_url(), str(obj)) for obj in objects),
        )
        sentences.append(
            format_html(
                ngettext(
                    "{count} linked {label} is private and was not submitted for "
                    "review automatically: {links}.",
                    "{count} linked {label} are private and were not submitted "
                    "for review automatically: {links}.",
                    count,
                ),
                count=count,
                label=singular_label if count == 1 else plural_label,
                links=links,
            )
        )
    if not sentences:
        return None

    return format_html(
        "{} {}",
        format_html_join(" ", "{}", ((sentence,) for sentence in sentences)),
        ngettext(
            "Submit it separately if it should be reviewed.",
            "Submit them separately if they should be reviewed.",
            total_count,
        ),
    )
