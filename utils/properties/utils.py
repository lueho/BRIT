from django.conf import settings

from utils.object_management.models import get_default_owner

INITIALIZATION_DEPENDENCIES = ["object_management"]


def _ensure_dimensionless_unit(owner, name):
    from .models import Unit

    unit, created = Unit.objects.get_or_create(
        owner=owner, name=name, defaults={"dimensionless": True}
    )
    if not created and not unit.dimensionless:
        unit.dimensionless = True
        unit.save(update_fields=["dimensionless"])
    return unit


def ensure_initial_data(stdout=None):
    """
    Ensures all required initial data for the utils.properties app exists.
    Idempotent: safe to run multiple times.
    Creates "No unit" and the configured default unit for the default owner.
    """
    owner = get_default_owner()
    no_unit = _ensure_dimensionless_unit(owner, "No unit")
    default_unit_name = getattr(settings, "DEFAULT_NO_UNIT_NAME", "No unit")
    if default_unit_name != no_unit.name:
        _ensure_dimensionless_unit(owner, default_unit_name)
    if stdout:
        print(
            f"Ensured unit 'No unit' for owner '{owner.username}' exists.", file=stdout
        )
    return {"no_unit": no_unit}
