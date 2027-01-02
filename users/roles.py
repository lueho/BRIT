from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType

from utils.object_management.registry import (
    KIND_PUBLIC_CATALOGUE,
    KIND_REVIEWABLE,
    MODEL_POLICIES,
)

ROLE_REGISTERED = "registered"
ROLE_EDITORS = "editors"
ROLE_ADMINISTRATORS = "administrators"

MODERATORS_GROUP_NAME = getattr(settings, "REVIEW_MODERATORS_GROUP_NAME", "moderators")

ADMIN_PERMISSION_MODEL = "object_management.reviewaction"
ADMIN_PERMISSION_CODENAME = "administer_objects"

_CRUD_ACTIONS = ("add", "change", "delete", "view")


def _labels(kind, contributor=None):
    return frozenset(
        label
        for label, policy in MODEL_POLICIES.items()
        if policy.kind == kind
        and (contributor is None or policy.contributor == contributor)
    )


def _crud_permissions(labels):
    permissions = set()
    for label in labels:
        model_name = label.rsplit(".", 1)[1]
        for action in _CRUD_ACTIONS:
            permissions.add((label, f"{action}_{model_name}"))
    return permissions


def role_manifest():
    contributor = _labels(KIND_REVIEWABLE, contributor=True)
    curated = _labels(KIND_REVIEWABLE, contributor=False)
    reviewable = contributor | curated
    manifest = {
        ROLE_REGISTERED: _crud_permissions(contributor),
        ROLE_EDITORS: _crud_permissions(reviewable),
        MODERATORS_GROUP_NAME: {
            (label, f"can_moderate_{label.rsplit('.', 1)[1]}") for label in reviewable
        },
        ROLE_ADMINISTRATORS: {
            (ADMIN_PERMISSION_MODEL, ADMIN_PERMISSION_CODENAME),
        }
        | _crud_permissions(reviewable | _labels(KIND_PUBLIC_CATALOGUE)),
    }
    for config in apps.get_app_configs():
        for role, models in getattr(config, "role_crud_models", {}).items():
            labels = (f"{config.label}.{name}" for name in models)
            manifest.setdefault(role, set()).update(_crud_permissions(labels))
    for role, permission in _privileged_role_permissions():
        manifest.setdefault(role, set()).add(permission)
    return manifest


def _privileged_role_permissions():
    for config in apps.get_app_configs():
        for role, grants in getattr(config, "privileged_role_permissions", {}).items():
            for model, codename in grants:
                yield role, (f"{config.label}.{model}", codename)


MANAGED_ROLES = tuple(role_manifest())
_PRIVILEGED_PERMISSIONS = frozenset(
    {(ADMIN_PERMISSION_MODEL, ADMIN_PERMISSION_CODENAME)}
    | {permission for _, permission in _privileged_role_permissions()}
)


def is_privileged_permission(permission):
    """Moderation, administration, and service grants that only their
    manifest roles may hold; reconciliation revokes them from every other
    managed role."""
    codename = permission.codename
    if codename.startswith("can_moderate_"):
        return True
    label = f"{permission.content_type.app_label}.{permission.content_type.model}"
    return (label, codename) in _PRIVILEGED_PERMISSIONS


def resolve_permission(model_label, codename):
    model = apps.get_model(model_label)
    content_type = ContentType.objects.get_for_model(model, for_concrete_model=False)
    return Permission.objects.get(content_type=content_type, codename=codename)


def role_state():
    state = {}
    missing_rows = []
    # Disabled apps may still have grants on a shared database. Reconcile
    # these when the app and its permission declarations are installed again.
    installed = {config.label for config in apps.get_app_configs()}
    for role, required in role_manifest().items():
        required_permissions = set()
        for label, codename in sorted(required):
            try:
                required_permissions.add(resolve_permission(label, codename))
            except (Permission.DoesNotExist, LookupError):
                missing_rows.append((label, codename))
        group = Group.objects.filter(name=role).first()
        granted = set()
        if group:
            granted.update(
                group.permissions.filter(
                    content_type__app_label__in=installed
                ).select_related("content_type")
            )
        state[role] = {
            "required": required_permissions,
            "missing": required_permissions - granted,
            "extraneous": granted - required_permissions,
        }
    return state, missing_rows
