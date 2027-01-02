from dataclasses import dataclass

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db.models import ForeignKey

KIND_REVIEWABLE = "reviewable"
KIND_OWNED = "owned"
KIND_PUBLIC_CATALOGUE = "public_catalogue"
KIND_GENERATED = "generated"


@dataclass(frozen=True)
class ModelPolicy:
    kind: str
    parent_path: str | None = None
    contributor: bool = False
    published_attachment: str | None = None
    administrator_managed: bool = False
    generated: tuple[str, str] | None = None  # marker field, source pointer
    check_url: bool = False
    property_model: str | None = None


PUBLIC_CATALOGUE = ModelPolicy(KIND_PUBLIC_CATALOGUE)


def reviewable(
    *,
    contributor=True,
    parent_path=None,
    published_attachment=None,
    generated=None,
    check_url=False,
    property_model=None,
):
    return ModelPolicy(
        KIND_REVIEWABLE,
        contributor=contributor,
        parent_path=parent_path,
        published_attachment=published_attachment,
        generated=generated,
        check_url=check_url,
        property_model=property_model,
    )


def owned(parent_path, *, administrator_managed=False):
    return ModelPolicy(
        KIND_OWNED,
        parent_path=parent_path,
        administrator_managed=administrator_managed,
    )


def collect_model_policies(app_configs):
    """Qualify each installed app's declarations with its own Django label."""
    policies = {}
    for config in app_configs:
        for name, policy in getattr(config, "object_policies", {}).items():
            if not name.isidentifier() or name != name.lower():
                raise ImproperlyConfigured(
                    f"{config.label}.object_policies requires local lowercase model "
                    f"names, got {name!r}."
                )
            policies[f"{config.label}.{name}"] = policy
    return policies


# Celery imports this module before Django populates the application registry.
# Keep references held by early imports valid when ready() loads the policies.
MODEL_POLICIES: dict[str, ModelPolicy] = {}
OWNED_CHILDREN: dict[str, str] = {}


def load_model_policies(app_configs):
    policies = collect_model_policies(app_configs)
    MODEL_POLICIES.clear()
    MODEL_POLICIES.update(policies)
    OWNED_CHILDREN.clear()
    OWNED_CHILDREN.update(
        (label, policy.parent_path)
        for label, policy in policies.items()
        if policy.kind == KIND_OWNED
    )


def model_policy(model):
    meta = getattr(model, "_meta", None)
    if meta is None:
        return None
    label = getattr(meta, "label_lower", None)
    if not isinstance(label, str):
        return None
    return MODEL_POLICIES.get(label)


def administrator_managed(model):
    """Whether writes to ``model`` additionally require ``actor.admin``.

    Parent authority, lifecycle state, and capability checks still apply; the
    administrator requirement is strictly additive.
    """
    policy = model_policy(model)
    return policy is not None and policy.administrator_managed


def generated_profile(model):
    """Return the declared ``(marker, pointer)`` generated profile or None."""
    policy = model_policy(model)
    return policy.generated if policy else None


def record_policy(obj):
    """Return the effective policy for one persisted or in-memory record.

    Rows whose configured generated-projection marker is true resolve to a
    ``KIND_GENERATED`` record policy pointing at their declared source
    relation; every other object keeps its class-level classification.
    """
    policy = model_policy(type(obj))
    if policy is None:
        return None
    profile = generated_profile(type(obj))
    if profile is not None and getattr(obj, profile[0], None) is True:
        return ModelPolicy(kind=KIND_GENERATED, parent_path=profile[1])
    return policy


def generated_source(obj):
    """Resolve the declared raw source of a generated row, or None.

    A valid source is persisted, distinct from the projection, and keeps a
    ``KIND_REVIEWABLE`` record policy — never another generated row, an
    owned child, or a missing link.
    """
    policy = record_policy(obj)
    if policy is None or policy.kind != KIND_GENERATED:
        return None
    source = resolve_parent(obj, policy.parent_path)
    if source is None or source.pk is None or source.pk == obj.pk:
        return None
    source_policy = record_policy(source)
    if source_policy is None or source_policy.kind != KIND_REVIEWABLE:
        return None
    return source


def review_target(obj):
    """Return the record whose review lifecycle governs ``obj``.

    A generated projection resolves to its validated raw source; every
    other record is its own review target. ``None`` marks a generated
    row whose source is missing or invalid — it has no review surface.
    """
    policy = record_policy(obj)
    if policy is not None and policy.kind == KIND_GENERATED:
        return generated_source(obj)
    return obj


def allows_unattached_create(model):
    """Whether a registered model may be created without a resolved parent.

    True only for ``KIND_REVIEWABLE`` policies whose ``parent_path`` is a
    single direct nullable ``ForeignKey``. Owned children, M2M/``__`` paths,
    required FKs and unresolved fields all fail closed.
    """
    policy = model_policy(model)
    if policy is None or policy.kind != KIND_REVIEWABLE:
        return False
    parent_path = policy.parent_path
    if not parent_path or "__" in parent_path:
        return False
    try:
        field = model._meta.get_field(parent_path)
    except FieldDoesNotExist:
        return False
    return isinstance(field, ForeignKey) and bool(field.null)


def root_model(model, parent_path):
    current = model
    for part in parent_path.split("__"):
        try:
            field = current._meta.get_field(part)
        except Exception:
            return None
        current = getattr(field, "related_model", None)
        if current is None:
            return None
    return current


def resolve_parent(instance, parent_path):
    current = instance
    for part in parent_path.split("__"):
        current = getattr(current, part, None)
        if current is None or getattr(current, "pk", None) is None:
            return None
    return current


def declared_parent_changed(instance, parent_path, new_parent):
    """Whether ``new_parent`` re-targets ``instance`` away from its stored parent.

    The stored row is re-read because form validation already copies the
    posted parent onto the in-memory instance.
    """
    if instance.pk is not None:
        stored = type(instance)._base_manager.filter(pk=instance.pk).first()
        if stored is not None:
            instance = stored
    if isinstance(new_parent, (list, tuple)):
        new_keys = sorted(getattr(p, "pk", None) for p in new_parent)
        old_keys = sorted(p.pk for p in resolve_parents(instance, parent_path))
        return new_keys != old_keys
    old_parent = resolve_parent(instance, parent_path)
    if old_parent is None:
        return True
    return getattr(new_parent, "pk", None) != old_parent.pk


def resolve_parents(instance, parent_path):
    """Resolve every persisted parent row for a declared ``parent_path``.

    Single-valued paths return a one-element list; many-valued paths return
    all related rows. Empty result means the stored parent cannot be
    resolved.
    """
    from django.db.models.manager import BaseManager

    first = getattr(instance, parent_path.split("__")[0], None)
    if first is None:
        return []
    if isinstance(first, BaseManager):
        return list(first.all())
    parent = resolve_parent(instance, parent_path)
    return [parent] if parent is not None else []


def resolve_create_parent(policy, instance=None, validated_data=None):
    """Resolve the declared parent for a create decision.

    Reads the configured ``parent_path`` from the (possibly unsaved) instance
    first, then from validated form/serializer data. Returns a parent
    instance, a list/tuple of parents, or ``None`` when the context cannot be
    resolved.
    """
    if policy is None or policy.parent_path is None:
        return None
    if instance is not None:
        try:
            parent = resolve_parent(instance, policy.parent_path)
        except (AttributeError, ValueError):
            parent = None
        if parent is not None:
            return parent
    if validated_data:
        parts = policy.parent_path.split("__")
        related = validated_data.get(parts[0])
        if isinstance(related, (list, tuple)):
            return related
        for part in parts[1:]:
            related = getattr(related, part, None) if related is not None else None
        return related
    return None


def registered_models(kind=None):
    for label, policy in MODEL_POLICIES.items():
        if kind is None or policy.kind == kind:
            yield apps.get_model(label)
