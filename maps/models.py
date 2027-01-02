import hashlib
import re

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.gis.db.models import MultiPolygonField, PointField
from django.contrib.gis.geos import GEOSGeometry, MultiPolygon
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeOperators
from django.contrib.postgres.indexes import BTreeIndex
from django.core.exceptions import (
    ImproperlyConfigured,
    ObjectDoesNotExist,
    ValidationError,
)
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models, transaction
from django.db.models import (
    Case,
    Exists,
    F,
    Func,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_save
from django.dispatch import receiver
from django.templatetags.static import static
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from tree_queries.models import TreeNode
from tree_queries.query import TreeQuerySet

from bibliography.models import Source
from maps.registry import get_dataset_runtime_compatibility, get_legacy_dataset_choices
from utils.object_management.models import (
    NamedUserCreatedObject,
    UserCreatedObjectManager,
    UserCreatedObjectQuerySet,
)
from utils.properties.models import (
    NumericMeasurementMixin,
    PropertyBase,
    Unit,
)

TYPES = (
    ("administrative", "administrative"),
    ("custom", "custom"),
    ("nuts", "nuts"),
    ("lau", "lau"),
)

BACKEND_TYPE_CHOICES = (
    ("legacy_model", "Legacy model"),
    ("django_model", "Django model"),
    ("local_relation", "Local relation"),
)

LAYER_TYPE_CHOICES = [
    ("region", "Region"),
    ("catchment", "Catchment"),
    ("features", "Features"),
]

LINE_CAP_CHOICES = [
    ("butt", "Butt"),
    ("round", "Round"),
    ("square", "Square"),
]

LINE_JOIN_CHOICES = [
    ("miter", "Miter"),
    ("round", "Round"),
    ("bevel", "Bevel"),
]

FILL_RULE_CHOICES = [
    ("evenodd", "Even-Odd"),
    ("nonzero", "Non-Zero"),
]

HEX_COLOR_REGEX = RegexValidator(
    regex=r"^#(?:[0-9a-fA-F]{3}){1,2}$", message="Enter a valid hex color code."
)


class MapLayerStyle(NamedUserCreatedObject):
    stroke = models.BooleanField(
        default=True, help_text="If False, the layer will not have a stroke."
    )
    color = models.CharField(
        max_length=7,
        default="#3388ff",
        validators=[HEX_COLOR_REGEX],
        help_text="Stroke color for the layer in hexadecimal format.",
    )
    weight = models.PositiveIntegerField(default=3, help_text="Stroke width in pixels.")
    opacity = models.FloatField(
        default=1.0,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="Stroke opacity, between 0 and 1.",
    )
    fill = models.BooleanField(
        default=True, help_text="If False, the layer will not have a fill."
    )
    fill_color = models.CharField(
        max_length=7,
        blank=True,
        validators=[HEX_COLOR_REGEX],
        help_text="Fill color for the layer in hexadecimal format.",
    )
    fill_opacity = models.FloatField(
        default=0.2,
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)],
        help_text="Fill opacity, between 0 and 1.",
    )
    dash_array = models.CharField(
        max_length=50,
        blank=True,
        help_text="Define the stroke dash pattern, e.g., '5, 10'.",
    )
    dash_offset = models.CharField(
        max_length=50, blank=True, help_text="Define the stroke dash offset."
    )
    line_cap = models.CharField(
        max_length=10,
        choices=LINE_CAP_CHOICES,
        default="round",
        help_text="Shape to be used at the end of the stroke.",
    )
    line_join = models.CharField(
        max_length=10,
        choices=LINE_JOIN_CHOICES,
        default="round",
        help_text="Shape to be used at the joints between segments.",
    )
    fill_rule = models.CharField(
        max_length=10,
        choices=FILL_RULE_CHOICES,
        default="evenodd",
        help_text="Rule used to determine if a point is inside the path.",
    )
    class_name = models.CharField(
        max_length=50,
        blank=True,
        help_text="CSS class name(s) to add to the layer for additional styling.",
    )
    radius = models.FloatField(
        default=10.0, help_text="Radius of the circle marker in pixels."
    )
    bubbling_mouse_events = models.BooleanField(
        default=True,
        help_text="When true, a mouse event on this path will trigger the same event on the map.",
    )


def get_default_layer_style(layer_type):
    default_style_names = {
        "region": "Default Region Layer Style",
        "catchment": "Default Catchment Layer Style",
        "features": "Default Features Layer Style",
    }

    style_name = default_style_names.get(layer_type, "Default Style")

    style, created = MapLayerStyle.objects.get_or_create(
        name=style_name,
        defaults={
            "stroke": True,
            "color": "#000000",
            "weight": 3,
            "opacity": 1.0,
            "fill": True,
            "fill_color": "#FFFFFF",
            "fill_opacity": 0.2,
            "dash_array": "",
            "dash_offset": "",
            "line_cap": "round",
            "line_join": "round",
            "fill_rule": "evenodd",
            "class_name": "",
            "radius": 10.0,
            "bubbling_mouse_events": True,
        },
    )
    return style


class MapLayerConfiguration(NamedUserCreatedObject):
    layer_type = models.CharField(
        max_length=50,
        choices=LAYER_TYPE_CHOICES,
        help_text="Type of the layer (region, catchment, feature).",
    )
    load_layer = models.BooleanField(
        default=True,
        help_text="If False, the dataset will not be loaded initially to avoid long loading times.",
    )
    feature_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Unique identifier for the feature if fixed.",
    )
    style = models.ForeignKey(
        MapLayerStyle,
        on_delete=models.PROTECT,
        related_name="layer_configurations",
        help_text="Styling information for the layer.",
    )

    api_basename = models.CharField(
        max_length=255,
        blank=True,
        help_text="Base name for API used to derive endpoint urls for geometries, details and summaries",
    )

    def get_geometries_url(self):
        if self.api_basename:
            try:
                return reverse(f"{self.api_basename}-geojson").rstrip("/") + "/"
            except NoReverseMatch:
                return None
        return None

    def get_features_layer_details_url_template(self):
        if self.api_basename:
            try:
                template = (
                    reverse(f"{self.api_basename}-detail", kwargs={"pk": None})
                    .replace("None", "")
                    .rstrip("/")
                    + "/"
                )
                return template
            except NoReverseMatch:
                return None
        return None

    def get_layer_summary_url(self):
        if self.api_basename:
            try:
                return reverse(f"{self.api_basename}-summaries")
            except NoReverseMatch:
                return None
        return None


@receiver(pre_save, sender=MapLayerConfiguration)
def assign_default_layer_style(sender, instance, **kwargs):
    if not instance.style_id:
        with transaction.atomic():
            instance.style = get_default_layer_style(instance.layer_type)


class MapConfiguration(NamedUserCreatedObject):
    layers = models.ManyToManyField(
        MapLayerConfiguration,
        related_name="map_configurations",
        help_text="Layers associated with this map configuration.",
    )
    adjust_bounds_to_layer = models.CharField(
        max_length=50,
        choices=LAYER_TYPE_CHOICES,
        default="region",
        help_text="Layer to which the map bounds should be adjusted.",
    )
    apply_filter_to_features = models.BooleanField(default=False)
    load_features_layer_summary = models.BooleanField(default=False)


def get_model_choices():
    from django.apps import apps

    existing_models = apps.get_models()
    return [
        (model.__name__, f"{model._meta.app_label}.{model.__name__}")
        for model in existing_models
        if not model._meta.abstract
    ]


class ModelMapConfiguration(models.Model):
    model_name = models.CharField(
        max_length=100, unique=True, choices=get_model_choices
    )
    map_config = models.ForeignKey(
        "MapConfiguration",
        on_delete=models.CASCADE,
        related_name="model_map_configurations",
    )

    class Meta:
        ordering = ["model_name"]


class Location(NamedUserCreatedObject):
    geom = PointField(null=True)
    address = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        verbose_name = "Location"

    def __str__(self):
        return f"{self.name}{' at ' + self.address if self.address else ''}"


class GeoPolygon(models.Model):
    fid = models.BigAutoField(primary_key=True)
    geom = MultiPolygonField(blank=True, null=True)


class Region(NamedUserCreatedObject):
    country = models.CharField(max_length=56, null=False)
    type = models.CharField(max_length=14, choices=TYPES, default="custom")
    name_en = models.CharField(max_length=113, blank=True, null=True)
    borders = models.ForeignKey(GeoPolygon, on_delete=models.PROTECT, null=True)
    composed_of = models.ManyToManyField(
        "self", symmetrical=False, related_name="composing_regions", blank=True
    )

    class Meta(NamedUserCreatedObject.Meta):
        indexes = [
            BTreeIndex(
                fields=["publication_status", "name"],
                name="maps_region_pub_status_name_idx",
            )
        ]

    @property
    def display_name(self):
        """The name to present in the UI: English where known, else the source name."""
        return self.name_en or self.name

    @property
    def geom(self):
        """Gets the geometry from the associated GeoPolygon."""
        if self.borders:
            return self.borders.geom
        return None  # Return None if no borders are associated

    def geom_on(self, on_date):
        """Return the region geometry valid on ``on_date``.

        Regions with published/archived boundary rows resolve to the
        boundary valid on that date, or ``None`` when none is valid (e.g. a
        dissolved municipality after its dissolution). Regions without
        visible boundary rows fall back to their timeless ``borders``.
        """
        boundaries = self.boundaries.filter(
            publication_status__in=("published", "archived")
        )
        if boundaries.exists():
            boundary = (
                boundaries.valid_on(on_date)
                .order_by(F("valid_from").desc(nulls_last=True), "-pk")
                .first()
            )
            return boundary.geom if boundary else None
        return self.geom

    @geom.setter
    def geom(self, value):
        """
        Sets the geometry.

        If a GeoPolygon is already associated via 'borders', its geometry is updated.
        If no GeoPolygon is associated, a new one is created and linked.
        The associated GeoPolygon instance (new or existing) is saved.
        Note: Saving the Region instance itself might be required afterwards
              by the caller to persist the foreign key link if it was newly created.
        """
        if self.borders is None:
            # Create a new GeoPolygon if one doesn't exist for this Region
            new_geo_poly = GeoPolygon.objects.create(geom=value)
            self.borders = new_geo_poly
            # Important: The caller might need to call region_instance.save()
            # after setting the geom property if the region instance wasn't
            # already saved or if the 'borders' FK needs to be persisted.
        else:
            # Update the geometry of the existing GeoPolygon
            self.borders.geom = value
            self.borders.save()  # Save the changes to the GeoPolygon instance

    @property
    def country_code(self):
        try:
            return self.nutsregion.cntr_code
        except Region.nutsregion.RelatedObjectDoesNotExist:
            pass
        try:
            return self.lauregion.cntr_code
        except Region.lauregion.RelatedObjectDoesNotExist:
            return None

    @property
    def nuts_or_lau_id(self):
        try:
            return self.nutsregion.nuts_id
        except Region.nutsregion.RelatedObjectDoesNotExist:
            pass
        try:
            return self.lauregion.lau_id
        except Region.lauregion.RelatedObjectDoesNotExist:
            return None

    def __str__(self):
        try:
            return self.nutsregion.__str__()
        except Region.nutsregion.RelatedObjectDoesNotExist:
            pass
        try:
            return self.lauregion.__str__()
        except Region.lauregion.RelatedObjectDoesNotExist:
            return self.name

    @classmethod
    def private_map_url(cls):
        return reverse("region-map")

    @classmethod
    def public_map_url(cls):
        return reverse("region-map")


@receiver(post_save, sender=Region)
def set_country(sender, instance, created, **kwargs):
    if not created:
        return

    if instance.country_code:
        instance.country = instance.country_code
        instance.save(update_fields=["country"])
    elif instance.borders and instance.borders.geom:
        # Buffer the region’s geometry by the tolerance.
        buffered_geom = instance.borders.geom.buffer(-settings.GEO_BORDER_TOLERANCE)
        # Look for a candidate country (NutsRegion with levl_code=0) whose borders contain the buffered geometry.
        candidate = (
            NutsRegion.objects.in_vintage()
            .filter(levl_code=0, borders__geom__contains=buffered_geom)
            .first()
        )
        if candidate and candidate.cntr_code:
            instance.country = candidate.cntr_code
            instance.save(update_fields=["country"])


class GeoreferencedRegion(GeoPolygon, Region):
    pass


class NutsVintage(models.Model):
    """A NUTS classification vintage, e.g. NUTS 2021.

    Codes are only unique within a vintage: a revision may recode identical
    geography (DEG0B -> DEG0Q) or reuse a code for a different territory.
    Exactly one vintage is marked current; it is the default for user-facing
    queries and for imports that do not declare a version.
    """

    year = models.PositiveSmallIntegerField(unique=True)
    is_current = models.BooleanField(default=False)
    source_release = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ["-year"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_current"],
                condition=Q(is_current=True),
                name="unique_current_nuts_vintage",
            )
        ]

    def __str__(self):
        return f"NUTS {self.year}"

    @classmethod
    def current(cls):
        return cls.objects.filter(is_current=True).first()

    @classmethod
    def default(cls):
        """The vintage user-facing queries fall back to.

        Normally the current one; the newest held vintage if no vintage is
        flagged, so a mislabelled database shows one edition rather than all of
        them overlapping, or none at all.
        """
        return cls.current() or cls.objects.order_by("-year").first()

    @classmethod
    def resolve(cls, label):
        """Resolve a provider version label such as ``"NUTS2021"`` to a vintage."""
        if label is None:
            return None
        match = re.search(r"(\d{4})", str(label))
        if match is None:
            return None
        return cls.objects.filter(year=int(match.group(1))).first()

    @classmethod
    def from_request(cls, request):
        """The vintage a request asks for via ``?version=``, else the current one.

        Lenient by design: pickers and autocompletes fall back to the current
        vintage rather than erroring on a label BRIT does not hold.
        """
        label = getattr(request, "GET", {}).get("version") if request else None
        return (cls.resolve(label) if label else None) or cls.default()


class NutsRegionQuerySet(UserCreatedObjectQuerySet):
    def in_vintage(self, vintage=None):
        """Scope to a single vintage, the current one unless given.

        Codes repeat across vintages, so any user-facing query must pick one:
        otherwise pickers list a territory once per vintage and map layers draw
        duplicate overlapping features.
        """
        return self.filter(version=vintage or NutsVintage.default())


class NutsRegionManager(models.Manager.from_queryset(NutsRegionQuerySet)):
    pass


class NutsRegion(Region):
    nuts_id = models.CharField(max_length=5, blank=True, null=True)
    version = models.ForeignKey(
        NutsVintage,
        related_name="regions",
        on_delete=models.PROTECT,
        blank=True,
    )
    levl_code = models.IntegerField(blank=True, null=True)
    cntr_code = models.CharField(max_length=2, blank=True, null=True)
    name_latn = models.CharField(max_length=70, blank=True, null=True)
    nuts_name = models.CharField(max_length=106, blank=True, null=True)
    mount_type = models.IntegerField(blank=True, null=True)
    urbn_type = models.IntegerField(blank=True, null=True)
    coast_type = models.IntegerField(blank=True, null=True)
    parent = models.ForeignKey(
        "self", related_name="children", on_delete=models.PROTECT, null=True
    )

    objects = NutsRegionManager()

    @property
    def pedigree(self):
        pedigree = {}

        # add parents
        instance = self
        for lvl in range(self.levl_code, -1, -1):
            pedigree[f"qs_{lvl}"] = NutsRegion.objects.filter(id=instance.id)
            instance = instance.parent

        # add children
        for lvl in range(self.levl_code + 1, 4):
            pedigree[f"qs_{lvl}"] = NutsRegion.objects.filter(
                levl_code=lvl, nuts_id__startswith=self.nuts_id, version=self.version_id
            )
        if self.levl_code == 3:
            pedigree["qs_4"] = self.lau_children.all()

        return pedigree

    @property
    def display_name(self):
        """English where known, else the Latin transcription, else the source name."""
        return self.name_en or self.name_latn or self.nuts_name or self.name

    def save(self, *args, **kwargs):
        """Set type to 'nuts' and default the vintage to the current one."""
        self.type = "nuts"
        if self.version_id is None:
            self.version = NutsVintage.current()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.display_name} ({self.nuts_id})"

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["nuts_id", "version"],
                name="unique_nuts_id_per_version",
            )
        ]


class GeoreferencedNutsRegion(GeoPolygon, NutsRegion):
    pass


class LauRegionQuerySet(UserCreatedObjectQuerySet):
    def current(self, among=None):
        """Rows that are the newest-vintage row of their (cntr_code, lau_id).

        The winner per code is picked from ``among`` (default: all LAU
        regions), so callers can restrict it to rows a user may select.
        Years rank newest first with NULL (unversioned) last, ties go to the
        highest pk, and NULL ``cntr_code`` groups with NULL. Rows with NULL
        ``lau_id`` are kept only when present in ``among``.
        """
        candidates = LauRegion.objects.all() if among is None else among
        winner = (
            candidates.annotate(_cntr_key=Coalesce("cntr_code", Value("")))
            .filter(
                lau_id=OuterRef("lau_id"),
                _cntr_key=Coalesce(OuterRef("cntr_code"), Value("")),
            )
            .order_by(F("year").desc(nulls_last=True), "-pk")
            .values("pk")[:1]
        )
        null_lau_ids = Q(lau_id__isnull=True)
        if among is not None:
            null_lau_ids &= Q(pk__in=Subquery(candidates.values("pk")))
        return self.filter(null_lau_ids | Q(pk=Subquery(winner)))


class LauRegionManager(models.Manager.from_queryset(LauRegionQuerySet)):
    pass


class LauRegion(Region):
    objects = LauRegionManager()
    cntr_code = models.CharField(max_length=2, blank=True, null=True)
    lau_id = models.CharField(max_length=13, blank=True, null=True)
    lau_name = models.CharField(max_length=255, blank=True, null=True)
    year = models.IntegerField(blank=True, null=True)
    nuts_parent = models.ForeignKey(
        NutsRegion, related_name="lau_children", on_delete=models.PROTECT, null=True
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["cntr_code", "lau_id", "year"],
                name="unique_lau_region_per_vintage",
            )
        ]

    @property
    def display_name(self):
        """English where known, else the LAU source name."""
        return self.name_en or self.lau_name or self.name

    def save(self, *args, **kwargs):
        """Automatically set type to 'lau' for LAU regions."""
        self.type = "lau"
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.display_name} ({self.lau_id})"


class CatchmentQueryset(UserCreatedObjectQuerySet, TreeQuerySet):
    pass


class CatchmentManager(models.Manager):
    def get_queryset(self):
        return CatchmentQueryset(self.model, using=self._db)

    def descendants(self, *args, **kwargs):
        return self.get_queryset().descendants(*args, **kwargs)

    def ancestors(self, *args, **kwargs):
        return self.get_queryset().ancestors(*args, **kwargs)


class Catchment(NamedUserCreatedObject, TreeNode):
    parent_region = models.ForeignKey(
        Region, on_delete=models.CASCADE, related_name="child_catchments", null=True
    )
    region = models.ForeignKey(Region, on_delete=models.CASCADE, null=True)
    type = models.CharField(max_length=14, choices=TYPES, default="custom")

    objects = CatchmentManager()

    @property
    def geom(self) -> GEOSGeometry | None:
        if self.region:
            return self.region.geom
        return None

    @geom.setter
    def geom(self, value: GEOSGeometry | None):  # Added type hint
        """
        Sets the geometry on the associated Region.

        This acts as a shortcut to set the geometry of the Region instance
        linked via the 'region' field.

        Raises:
            AttributeError: If this Catchment instance is not associated
                            with a Region (self.region is None).
        """
        if self.region is None:
            raise AttributeError(
                "Cannot set geometry: Catchment must be associated with a Region first."
            )
        else:
            # Delegate to the Region's geom property setter.
            # The Region's setter handles creating/updating the GeoPolygon
            # and saving the GeoPolygon instance.
            self.region.geom = value
            # Note: Saving the Catchment instance itself is not necessary, as no fields from Catchment are changed.
            # However, if the Region's setter modified the Region instance
            # (e.g., setting 'borders' FK for the first time), the *Region*
            # instance might need saving by the caller if the setter doesn't do it.
            # (The current Region setter only saves the GeoPolygon, not the Region itself).

    @property
    def level(self):
        if hasattr(self.region, "nutsregion"):
            return self.region.nutsregion.levl_code
        if hasattr(self.region, "lauregion"):
            return 4

    def __str__(self):
        return self.name if self.name else self.region.__str__()

    def revision_for_date(self, on_date, statuses=("published", "archived")):
        """Return the immutable boundary snapshot effective on ``on_date``."""
        return (
            self.revisions.valid_on(on_date)
            .filter(publication_status__in=statuses)
            .order_by(F("effective_from").desc(nulls_last=True), "-pk")
            .first()
        )


class GeoreferencedCatchment(GeoPolygon, Catchment):
    pass


class CatchmentRevisionQuerySet(UserCreatedObjectQuerySet):
    def valid_on(self, on_date):
        """Return revisions effective on a date using half-open periods."""
        return self.filter(
            Q(effective_from__lte=on_date) | Q(effective_from__isnull=True),
            Q(effective_to__gt=on_date) | Q(effective_to__isnull=True),
        )


class CatchmentRevisionManager(UserCreatedObjectManager):
    def get_queryset(self):
        return CatchmentRevisionQuerySet(self.model, using=self._db)

    def valid_on(self, on_date):
        return self.get_queryset().valid_on(on_date)

    def create_from_members(self, *, catchment, members, **kwargs):
        """Create a revision with a geometry snapshot dissolved from members."""
        from maps.validation import validate_region_composition

        members = list(members)
        validate_region_composition(members)
        geoms = [member.geom for member in members if member.geom is not None]
        if not geoms:
            raise ValidationError("At least one component must have geometry.")

        geom = geoms[0].clone()
        for member_geom in geoms[1:]:
            geom = geom.union(member_geom)
        geom.normalize()
        if not isinstance(geom, MultiPolygon):
            geom = MultiPolygon(geom, srid=geom.srid)

        with transaction.atomic():
            revision = self.create(catchment=catchment, geom=geom, **kwargs)
            revision.members.set(members)
        return revision


class CatchmentRevision(NamedUserCreatedObject):
    """Immutable, effective-dated geometry snapshot for a logical catchment."""

    CHANGE_REASON_CHOICES = (
        ("initial", "Initial snapshot"),
        ("addition", "Territory added"),
        ("removal", "Territory removed"),
        ("transfer", "Territory transferred"),
        ("split", "Catchment split"),
        ("merge", "Catchments merged"),
        ("administrative", "Administrative boundary revision"),
        ("correction", "Data correction"),
    )
    IMMUTABLE_STATUSES = ("published", "archived")
    IMMUTABLE_FIELDS = (
        "catchment_id",
        "effective_from",
        "effective_to",
        "geom",
    )

    catchment = models.ForeignKey(
        Catchment, on_delete=models.CASCADE, related_name="revisions"
    )
    effective_from = models.DateField(blank=True, null=True)
    effective_to = models.DateField(blank=True, null=True)
    geom = MultiPolygonField(srid=4326)
    geom_hash = models.CharField(max_length=64, editable=False)
    members = models.ManyToManyField(
        Region, blank=True, related_name="catchment_revisions"
    )
    predecessors = models.ManyToManyField(
        "self", blank=True, symmetrical=False, related_name="successors"
    )
    change_reason = models.CharField(
        max_length=20, choices=CHANGE_REASON_CHOICES, default="initial"
    )
    sources = models.ManyToManyField(Source, blank=True)

    objects = CatchmentRevisionManager()

    class Meta(NamedUserCreatedObject.Meta):
        ordering = ["catchment_id", "effective_from", "id"]
        indexes = [models.Index(fields=["catchment", "effective_from", "effective_to"])]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(effective_from__isnull=True)
                    | Q(effective_to__isnull=True)
                    | Q(effective_from__lt=F("effective_to"))
                ),
                name="catchment_revision_effective_period_valid",
            ),
            ExclusionConstraint(
                name="catchment_revision_no_public_period_overlap",
                expressions=[
                    ("catchment", RangeOperators.EQUAL),
                    (
                        Func(
                            F("effective_from"),
                            F("effective_to"),
                            function="DATERANGE",
                            output_field=DateRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(publication_status__in=("published", "archived")),
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        immutable_error = self._immutable_change_error()
        if immutable_error:
            errors["__all__"] = immutable_error
        if (
            self.effective_from
            and self.effective_to
            and self.effective_from >= self.effective_to
        ):
            errors["effective_to"] = "Effective to must be later than effective from."
        if self.geom is None or self.geom.empty:
            errors["geom"] = "A non-empty boundary geometry is required."
        elif not self.geom.valid:
            errors["geom"] = "Boundary geometry must be valid."
        if errors:
            raise ValidationError(errors)

    def _immutable_change_error(self):
        """Return the immutability message when a locked snapshot is edited."""
        if not self.pk:
            return None
        previous = type(self).objects.filter(pk=self.pk).first()
        if (
            previous is None
            or previous.publication_status not in self.IMMUTABLE_STATUSES
        ):
            return None
        changed = any(
            getattr(previous, field_name) != getattr(self, field_name)
            for field_name in self.IMMUTABLE_FIELDS
        )
        if not changed:
            return None
        return (
            "Published catchment revisions are immutable; create a successor revision."
        )

    def save(self, *args, **kwargs):
        immutable_error = self._immutable_change_error()
        if immutable_error:
            raise ValidationError(immutable_error)
        if self.geom:
            self.geom_hash = hashlib.sha256(bytes(self.geom.ewkb)).hexdigest()
        super().save(*args, **kwargs)

    def validate_components(self):
        """Ensure recorded provenance composes exactly to the snapshot geometry."""
        from maps.validation import validate_region_composition

        members = list(self.members.all())
        if not members:
            return
        validate_region_composition(members)
        member_geoms = [member.geom for member in members if member.geom is not None]
        if len(member_geoms) != len(members):
            raise ValidationError("Every catchment revision member needs geometry.")
        union = member_geoms[0].clone()
        for member_geom in member_geoms[1:]:
            union = union.union(member_geom)
        if not self.geom.equals(union):
            raise ValidationError(
                "Catchment revision geometry must equal the union of its members."
            )

    def approve(self, user=None):
        with transaction.atomic():
            self.full_clean()
            self.validate_components()
            self._close_superseded_boundary()
            self._validate_public_period_available()
            return super().approve(user=user)

    def _validate_public_period_available(self):
        overlapping = (
            type(self)
            .objects.filter(
                catchment_id=self.catchment_id,
                publication_status__in=self.IMMUTABLE_STATUSES,
            )
            .exclude(pk=self.pk)
        )
        if self.effective_from is not None:
            overlapping = overlapping.filter(
                Q(effective_to__gt=self.effective_from) | Q(effective_to__isnull=True)
            )
        if self.effective_to is not None:
            overlapping = overlapping.filter(
                Q(effective_from__lt=self.effective_to) | Q(effective_from__isnull=True)
            )
        if overlapping.exists():
            raise ValidationError(
                "This catchment revision overlaps a published period. Link the "
                "current revision as its predecessor or correct the effective dates."
            )

    def _close_superseded_boundary(self):
        """End same-catchment predecessors immediately before publication.

        Cross-catchment predecessors record lineage for transfers, splits, and
        merges but do not imply that the source catchment ceases to exist.
        """
        predecessors = (
            type(self)
            .objects.select_for_update()
            .filter(
                successors=self,
                catchment_id=self.catchment_id,
                publication_status__in=self.IMMUTABLE_STATUSES,
            )
        )
        if not predecessors.exists():
            return
        if self.effective_from is None:
            raise ValidationError(
                {"effective_from": "A successor revision needs an effective date."}
            )

        for predecessor in predecessors:
            if (
                predecessor.effective_from is not None
                and predecessor.effective_from >= self.effective_from
            ):
                raise ValidationError(
                    {
                        "effective_from": (
                            "A successor must start after its predecessor."
                        )
                    }
                )
            if (
                predecessor.effective_to is not None
                and predecessor.effective_to <= self.effective_from
            ):
                continue
            type(self).objects.filter(pk=predecessor.pk).update(
                effective_to=self.effective_from,
                publication_status=self.STATUS_ARCHIVED,
                lastmodified_at=timezone.now(),
            )


@receiver(m2m_changed, sender=CatchmentRevision.members.through)
def protect_published_catchment_revision_members(
    sender, instance, action, reverse=False, pk_set=None, **kwargs
):
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return

    if reverse:
        revisions = CatchmentRevision.objects.filter(
            publication_status__in=CatchmentRevision.IMMUTABLE_STATUSES
        )
        if pk_set is None:
            revisions = revisions.filter(members=instance)
        else:
            revisions = revisions.filter(pk__in=pk_set)
        locked = revisions.exists()
    else:
        locked = bool(instance.pk) and (
            instance.publication_status in instance.IMMUTABLE_STATUSES
        )

    if locked:
        raise ValidationError(
            "Published catchment revisions are immutable; create a successor revision."
        )


@receiver(post_delete, sender=Catchment)
def delete_unused_custom_region(sender, instance, **kwargs):
    if not instance.region.catchment_set.exists() and instance.type == "custom":
        instance.region.delete()


class RegionBoundaryQuerySet(UserCreatedObjectQuerySet):
    def valid_on(self, on_date):
        """Return boundaries whose half-open period contains ``on_date``."""
        return self.filter(
            Q(valid_from__lte=on_date) | Q(valid_from__isnull=True),
            Q(valid_to__gt=on_date) | Q(valid_to__isnull=True),
        )


class RegionBoundaryManager(UserCreatedObjectManager):
    def get_queryset(self):
        return RegionBoundaryQuerySet(self.model, using=self._db)

    def valid_on(self, on_date):
        return self.get_queryset().valid_on(on_date)


class RegionBoundary(NamedUserCreatedObject):
    """Effective-dated boundary for a :class:`Region`.

    Regions without visible boundary rows keep drawing their timeless
    ``borders`` geometry. Once a region has published or archived boundary
    rows, map layers resolve the row whose half-open ``[valid_from,
    valid_to)`` period contains the requested date; when no row is valid the
    region resolves to no geometry at all, which is how dissolved
    municipalities stop rendering after their dissolution date.

    Published and archived rows are immutable snapshots, like
    :class:`CatchmentRevision`. Replacing a boundary requires a successor
    row linked through ``predecessors``; approving it transactionally closes
    the linked predecessor's period instead of violating the overlap
    constraint.
    """

    IMMUTABLE_STATUSES = ("published", "archived")
    IMMUTABLE_FIELDS = (
        "region_id",
        "valid_from",
        "valid_to",
        "geom",
        "is_dissolution",
    )

    region = models.ForeignKey(
        Region, on_delete=models.CASCADE, related_name="boundaries"
    )
    valid_from = models.DateField(blank=True, null=True)
    valid_to = models.DateField(blank=True, null=True)
    is_dissolution = models.BooleanField(
        default=False,
        help_text="Record the end of a municipality. Set valid from to its dissolution date, leave geometry empty, and link the preceding boundary.",
    )
    geom = MultiPolygonField(srid=4326, null=True, blank=True)
    predecessors = models.ManyToManyField(
        "self", blank=True, symmetrical=False, related_name="successors"
    )
    sources = models.ManyToManyField(Source, blank=True)

    objects = RegionBoundaryManager()

    class Meta(NamedUserCreatedObject.Meta):
        ordering = ["region_id", "valid_from", "id"]
        indexes = [models.Index(fields=["region", "valid_from", "valid_to"])]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(is_dissolution=False, geom__isnull=False)
                    | Q(
                        is_dissolution=True, geom__isnull=True, valid_from__isnull=False
                    )
                ),
                name="region_boundary_geometry_or_dissolution",
            ),
            models.CheckConstraint(
                condition=(
                    Q(valid_from__isnull=True)
                    | Q(valid_to__isnull=True)
                    | Q(valid_from__lt=F("valid_to"))
                ),
                name="region_boundary_valid_period_valid",
            ),
            ExclusionConstraint(
                name="region_boundary_no_public_period_overlap",
                expressions=[
                    ("region", RangeOperators.EQUAL),
                    (
                        Func(
                            F("valid_from"),
                            F("valid_to"),
                            function="DATERANGE",
                            output_field=DateRangeField(),
                        ),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(publication_status__in=("published", "archived")),
            ),
        ]

    def clean(self):
        super().clean()
        errors = {}
        immutable_error = self._immutable_change_error()
        if immutable_error:
            errors["__all__"] = immutable_error
        if self.valid_from and self.valid_to and self.valid_from >= self.valid_to:
            errors["valid_to"] = "Valid to must be later than valid from."
        if self.is_dissolution:
            if self.valid_from is None:
                errors["valid_from"] = "A dissolution date is required."
            if self.geom is not None:
                errors["geom"] = "Leave geometry empty for a dissolution."
        elif self.geom is None or self.geom.empty:
            errors["geom"] = "A non-empty boundary geometry is required."
        elif not self.geom.valid:
            errors["geom"] = "Boundary geometry must be valid."
        if errors:
            raise ValidationError(errors)

    def _immutable_change_error(self):
        """Return the immutability message when a locked snapshot is edited."""
        if not self.pk:
            return None
        previous = type(self).objects.filter(pk=self.pk).first()
        if (
            previous is None
            or previous.publication_status not in self.IMMUTABLE_STATUSES
        ):
            return None
        changed = any(
            getattr(previous, field_name) != getattr(self, field_name)
            for field_name in self.IMMUTABLE_FIELDS
        )
        if not changed:
            return None
        return "Published region boundaries are immutable; create a successor."

    def save(self, *args, **kwargs):
        immutable_error = self._immutable_change_error()
        if immutable_error:
            raise ValidationError(immutable_error)
        super().save(*args, **kwargs)

    def _lock_review_dependencies(self, action):
        if action == "approve":
            # Serialize competing approvals even when there is no predecessor yet.
            Region.objects.select_for_update(no_key=True).only("pk").get(
                pk=self.region_id
            )

    def approve(self, user=None):
        with transaction.atomic():
            self._lock_and_validate_transition(
                (self.STATUS_REVIEW,), "Only objects in review can be approved."
            )
            self._lock_review_dependencies("approve")
            self.full_clean()
            if (
                self.is_dissolution
                and not self.predecessors.filter(
                    Q(valid_from__lt=self.valid_from) | Q(valid_from__isnull=True),
                    Q(valid_to__gte=self.valid_from) | Q(valid_to__isnull=True),
                    region_id=self.region_id,
                    publication_status__in=self.IMMUTABLE_STATUSES,
                    is_dissolution=False,
                ).exists()
            ):
                raise ValidationError(
                    "Link the boundary in effect immediately before dissolution."
                )
            self._close_superseded_boundaries(user)
            self._validate_public_period_available()
            return super().approve(user=user)

    def _validate_public_period_available(self):
        overlapping = (
            type(self)
            .objects.filter(
                region_id=self.region_id,
                publication_status__in=self.IMMUTABLE_STATUSES,
            )
            .exclude(pk=self.pk)
        )
        if self.valid_from is not None:
            overlapping = overlapping.filter(
                Q(valid_to__gt=self.valid_from) | Q(valid_to__isnull=True)
            )
        if self.valid_to is not None:
            overlapping = overlapping.filter(
                Q(valid_from__lt=self.valid_to) | Q(valid_from__isnull=True)
            )
        if overlapping.exists():
            raise ValidationError(
                "This region boundary overlaps a published period. Link the "
                "current boundary as its predecessor or correct the dates."
            )

    def _close_superseded_boundaries(self, user):
        """End same-region predecessors immediately before publication.

        Cross-region predecessors record lineage for municipal transfers,
        splits, and mergers but do not imply that the source region's own
        boundary history changes.
        """
        from utils.object_management.services import perform_transition

        predecessors = (
            self.predecessors.select_for_update()
            .filter(region_id=self.region_id, publication_status=self.STATUS_PUBLISHED)
            .order_by("pk")
        )
        for predecessor in predecessors:
            if self.valid_from is None:
                raise ValidationError(
                    {"valid_from": "A successor boundary needs a valid-from date."}
                )
            if (
                predecessor.valid_from is not None
                and predecessor.valid_from >= self.valid_from
            ):
                raise ValidationError(
                    {"valid_from": "A successor must start after its predecessor."}
                )
            if (
                predecessor.valid_to is not None
                and predecessor.valid_to <= self.valid_from
            ):
                continue
            archived = perform_transition(
                user,
                predecessor,
                "archive",
                expected_revision=predecessor.content_revision,
                comment=f"Superseded by boundary {self.pk} on {self.valid_from}.",
            )
            # This governed closure is the sole edit allowed to a frozen period.
            type(self).objects.filter(pk=archived.pk).update(
                valid_to=self.valid_from, lastmodified_at=timezone.now()
            )

    def __str__(self):
        return self.name if self.name else f"Boundary of {self.region}"


def dated_region_geom_expression(on_date, region_path=""):
    """ORM expression resolving a region's geometry valid on ``on_date``.

    ``region_path`` is the relation path from the queryset's model to the
    region (empty for ``Region`` itself, ``"region"`` for ``Catchment``).
    Yields the visible boundary valid on the date when the region has
    published/archived boundaries, else its timeless ``borders`` geometry.
    """

    region_ref = OuterRef(region_path or "pk")
    borders_path = f"{region_path}__borders__geom" if region_path else "borders__geom"
    boundaries = RegionBoundary.objects.filter(
        region=region_ref,
        publication_status__in=("published", "archived"),
    )
    dated = boundaries.valid_on(on_date).order_by(
        F("valid_from").desc(nulls_last=True), "-pk"
    )
    return Case(
        When(
            Exists(boundaries),
            then=Subquery(
                dated.values("geom")[:1],
                output_field=MultiPolygonField(srid=4326),
            ),
        ),
        default=F(borders_path),
        output_field=MultiPolygonField(srid=4326),
    )


def dated_catchment_revisions(on_date, visibility):
    """Return ordered revisions for a correlated Catchment queryset."""
    return (
        CatchmentRevision.objects.valid_on(on_date)
        .filter(visibility, catchment_id=OuterRef("pk"))
        .order_by(F("effective_from").desc(nulls_last=True), "-pk")
    )


def dated_catchment_geom_expression(on_date, revisions):
    """Prefer an effective catchment revision, falling back to its Region."""
    return Coalesce(
        Subquery(
            revisions.values("geom")[:1], output_field=MultiPolygonField(srid=4326)
        ),
        dated_region_geom_expression(on_date, region_path="region"),
        output_field=MultiPolygonField(srid=4326),
    )


class GeoDataset(NamedUserCreatedObject):
    """
    Holds meta information about datasets from the core module or scenario extensions.
    """

    @classmethod
    def with_map_relations(cls):
        return cls.objects.select_related(
            "region", "map_configuration", "runtime_configuration"
        ).prefetch_related("sources", "column_policies")

    DEFAULT_PREVIEW = "generic_map.png"
    preview = models.ImageField(upload_to="maps_geodataset/", default=DEFAULT_PREVIEW)
    display_attribution = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Short source notices required next to the data display.",
    )
    publish = models.BooleanField(default=False)
    region = models.ForeignKey(
        Region, on_delete=models.CASCADE, null=False, related_name="geodatasets"
    )
    model_name = models.CharField(
        max_length=56, choices=get_legacy_dataset_choices, blank=True, null=True
    )  # TODO remove when switch to generic view is done
    sources = models.ManyToManyField(Source, related_name="geodatasets")
    data_content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, null=True
    )
    data_object_id = models.PositiveIntegerField(null=True)
    data_object = GenericForeignKey("data_content_type", "data_object_id")
    map_configuration = models.ForeignKey(
        MapConfiguration,
        on_delete=models.PROTECT,
        null=True,
        related_name="geodatasets",
    )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if self.pk is None or (
            update_fields is not None and "model_name" not in update_fields
        ):
            return super().save(*args, **kwargs)
        with transaction.atomic():
            persisted_model_name = (
                type(self)
                .objects.select_for_update()
                .filter(pk=self.pk)
                .values_list("model_name", flat=True)
                .first()
            )
            if (
                persisted_model_name != self.model_name
                and GeoDatasetSnapshot.objects.filter(dataset_id=self.pk).exists()
            ):
                raise ValidationError(
                    {
                        "model_name": (
                            "Model name is fixed once a snapshot is registered; "
                            "create a new dataset and snapshot instead."
                        )
                    }
                )
            return super().save(*args, **kwargs)

    def get_runtime_configuration(self):
        try:
            return self.runtime_configuration
        except ObjectDoesNotExist:
            return None

    def get_credits_url(self):
        """Link to reviewed public citation text, even for private source records."""
        from .point_import import SCHEMA

        runtime = self.get_runtime_configuration()
        if self.description and runtime and runtime.schema_name == SCHEMA:
            return f"{self.get_absolute_url()}#sources-and-reuse"
        return None

    def get_runtime_model_name(self):
        runtime_configuration = self.get_runtime_configuration()
        if runtime_configuration and runtime_configuration.runtime_model_name:
            return runtime_configuration.runtime_model_name
        if self.model_name:
            return self.model_name
        return ""

    @property
    def has_unregistered_model_name(self):
        """The saved selection can outlive the app that declares the choice."""
        return bool(self.model_name) and self.model_name not in dict(
            get_legacy_dataset_choices()
        )

    @property
    def uses_local_relation(self):
        runtime = self.get_runtime_configuration()
        return runtime is not None and runtime.backend_type == "local_relation"

    @property
    def has_runtime(self):
        """A saved dataset can outlive the app providing its feature model."""
        return self.uses_local_relation or (
            get_dataset_runtime_compatibility(self.get_runtime_model_name()) is not None
        )

    def get_features_api_basename(self):
        runtime_configuration = self.get_runtime_configuration()
        if runtime_configuration and runtime_configuration.features_api_basename:
            return runtime_configuration.features_api_basename
        compatibility = get_dataset_runtime_compatibility(self.get_runtime_model_name())
        return compatibility.features_api_basename if compatibility else ""

    def get_visible_columns(self):
        return list(
            self.column_policies.filter(is_visible=True).values_list(
                "column_name", flat=True
            )
        )

    def get_filterable_columns(self):
        return list(
            self.column_policies.filter(is_filterable=True).values_list(
                "column_name", flat=True
            )
        )

    def get_searchable_columns(self):
        return list(
            self.column_policies.filter(is_searchable=True).values_list(
                "column_name", flat=True
            )
        )

    def get_exportable_columns(self):
        return list(
            self.column_policies.filter(is_exportable=True).values_list(
                "column_name", flat=True
            )
        )

    def get_preview_url(self):
        if not self.preview or self.preview.name == self.DEFAULT_PREVIEW:
            return static(f"img/{self.DEFAULT_PREVIEW}")
        return self.preview.url

    def get_map_url(self):
        try:
            return reverse("geodataset-map", kwargs={"pk": self.pk})
        except NoReverseMatch:
            return self.get_absolute_url()

    def get_absolute_url(self):
        try:
            return reverse("geodataset-detail", kwargs={"pk": self.pk})
        except NoReverseMatch:
            if self.model_name:
                return reverse(f"{self.model_name}")
            return reverse("geodataset-list")


def _lock_geodataset_rows(dataset_ids, using=None):
    for dataset_id in sorted({pk for pk in dataset_ids if pk is not None}):
        GeoDataset.objects.using(using).select_for_update().filter(
            pk=dataset_id
        ).exists()


class GeoDatasetRuntimeConfiguration(models.Model):
    IDENTITY_FIELDS = (
        "dataset",
        "backend_type",
        "runtime_model_name",
        "schema_name",
        "relation_name",
        "geometry_column",
        "primary_key_column",
        "features_api_basename",
    )

    dataset = models.OneToOneField(
        GeoDataset,
        on_delete=models.CASCADE,
        related_name="runtime_configuration",
    )
    backend_type = models.CharField(
        max_length=32, choices=BACKEND_TYPE_CHOICES, default="legacy_model"
    )
    runtime_model_name = models.CharField(max_length=100, blank=True)
    schema_name = models.CharField(max_length=100, blank=True)
    relation_name = models.CharField(max_length=255, blank=True)
    geometry_column = models.CharField(max_length=100, blank=True)
    primary_key_column = models.CharField(max_length=100, blank=True)
    label_field = models.CharField(max_length=100, blank=True)
    features_api_basename = models.CharField(max_length=100, blank=True)

    def __str__(self):
        return f"Runtime config for {self.dataset}"

    def clean(self):
        super().clean()
        persisted = None
        if self.pk:
            persisted = type(self).objects.filter(pk=self.pk).first()
        errors = self._snapshot_identity_errors(persisted)
        if errors:
            raise ValidationError(errors)

    def _snapshot_identity_errors(self, persisted):
        if persisted is None:
            if (
                self.dataset_id is not None
                and GeoDatasetSnapshot.objects.filter(
                    dataset_id=self.dataset_id
                ).exists()
            ):
                return {
                    "dataset": (
                        "A snapshotted dataset's runtime identity cannot be "
                        "replaced; create a new dataset and snapshot instead."
                    )
                }
            return {}
        dataset_ids = {persisted.dataset_id, self.dataset_id}
        if not GeoDatasetSnapshot.objects.filter(dataset_id__in=dataset_ids).exists():
            return {}
        changed = [
            field_name
            for field_name in self.IDENTITY_FIELDS
            if getattr(persisted, self._meta.get_field(field_name).attname)
            != getattr(self, self._meta.get_field(field_name).attname)
        ]
        return dict.fromkeys(
            changed,
            "Runtime identity is fixed once a snapshot is registered; "
            "create a new dataset and snapshot instead.",
        )

    def save(self, *args, **kwargs):
        with transaction.atomic():
            persisted_dataset_id = None
            if self.pk:
                persisted_dataset_id = (
                    type(self)
                    .objects.filter(pk=self.pk)
                    .values_list("dataset_id", flat=True)
                    .first()
                )
            locked_ids = {self.dataset_id, persisted_dataset_id}
            _lock_geodataset_rows(locked_ids)
            persisted = None
            if self.pk:
                persisted = (
                    type(self).objects.select_for_update().filter(pk=self.pk).first()
                )
                if persisted is None:
                    if persisted_dataset_id is not None:
                        raise ValidationError(
                            {
                                "dataset": (
                                    "Runtime configuration changed concurrently; "
                                    "reload and retry."
                                )
                            }
                        )
                elif persisted.dataset_id not in locked_ids:
                    raise ValidationError(
                        {
                            "dataset": (
                                "Runtime configuration was reassigned concurrently; "
                                "reload and retry."
                            )
                        }
                    )
            errors = self._snapshot_identity_errors(persisted)
            if errors:
                raise ValidationError(errors)
            super().save(*args, **kwargs)


class GeoDatasetColumnPolicy(models.Model):
    dataset = models.ForeignKey(
        GeoDataset,
        on_delete=models.CASCADE,
        related_name="column_policies",
    )
    column_name = models.CharField(max_length=100)
    display_label = models.CharField(max_length=100, blank=True)
    is_visible = models.BooleanField(default=False)
    is_filterable = models.BooleanField(default=False)
    is_searchable = models.BooleanField(default=False)
    is_exportable = models.BooleanField(default=False)
    is_orderable = models.BooleanField(default=False)
    is_popup = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["dataset", "column_name"],
                name="maps_geodatasetcolumnpolicy_dataset_column_unique",
            )
        ]
        ordering = ["column_name"]
        verbose_name_plural = "geo dataset column policies"

    def __str__(self):
        return f"{self.dataset}: {self.column_name}"


class GeoDatasetSource(models.Model):
    """Operator-managed metadata for an external geodata provider.

    Records where versioned dataset snapshots originate. Enabling a source
    marks it usable but never schedules fetches by itself.
    """

    class ConnectorType(models.TextChoices):
        WFS = "wfs", "WFS"
        DOWNLOAD = "download", "File download"
        ARCGIS_REST = "arcgis_rest", "ArcGIS REST"
        LOCAL_RELATION = "local_relation", "Local relation"

    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=255)
    connector_type = models.CharField(
        max_length=32, choices=ConnectorType.choices, default=ConnectorType.WFS
    )
    endpoint_url = models.URLField(max_length=2048)
    feature_type = models.CharField(max_length=255)
    bibliography_source = models.ForeignKey(
        Source, on_delete=models.PROTECT, related_name="geodataset_sources"
    )
    attribution = models.TextField()
    license_url = models.URLField(max_length=2048, blank=True)
    is_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name", "pk"]

    def clean(self):
        super().clean()
        source = (
            Source.objects.filter(pk=self.bibliography_source_id)
            .values("licence_id", "licence__reference_url")
            .first()
        )
        if source and source["licence_id"] is None:
            return
        if not self.license_url:
            raise ValidationError(
                {"license_url": "A licensed source needs a licence URL."}
            )
        if (
            source
            and source["licence__reference_url"]
            and (self.license_url != source["licence__reference_url"])
        ):
            raise ValidationError(
                {"license_url": "Use the licence URL from the bibliography source."}
            )

    def __str__(self):
        return self.name


class GeoDatasetImportRun(models.Model):
    """Provenance record for one operator-recorded import of a source.

    The source configuration is captured from the persisted source row on
    insert, so later metadata edits cannot rewrite a run's provenance.
    """

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    PROVENANCE_FIELDS = (
        "source_id",
        "bibliography_source_id",
        "source_configuration",
        "extraction_specification",
        "started_at",
    )
    STATE_FIELDS = ("status", "finished_at", "error_message")
    TERMINAL_STATUSES = (Status.SUCCEEDED, Status.FAILED)

    source = models.ForeignKey(
        GeoDatasetSource, on_delete=models.PROTECT, related_name="import_runs"
    )
    bibliography_source = models.ForeignKey(
        Source,
        on_delete=models.PROTECT,
        related_name="geodataset_import_runs",
        editable=False,
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.RUNNING
    )
    source_configuration = models.JSONField(default=dict, editable=False)
    extraction_specification = models.JSONField(default=dict, blank=True)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-started_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(status="running", finished_at__isnull=True, error_message="")
                    | Q(
                        status="succeeded",
                        finished_at__isnull=False,
                        error_message="",
                    )
                    | (
                        Q(status="failed", finished_at__isnull=False)
                        & ~Q(error_message="")
                    )
                ),
                name="geodataset_import_run_status_state_consistent",
            ),
            models.CheckConstraint(
                condition=(
                    Q(finished_at__isnull=True) | Q(finished_at__gte=F("started_at"))
                ),
                name="geodataset_import_run_finished_after_started",
            ),
        ]

    def __str__(self):
        return f"{self.source.name if self.source_id else '?'} ({self.status})"

    def clean(self):
        super().clean()
        errors = {}
        if self.status == self.Status.RUNNING:
            if self.finished_at is not None:
                errors["finished_at"] = "A running import cannot be finished."
            if self.error_message:
                errors["error_message"] = (
                    "A running import cannot carry an error message."
                )
        elif self.status == self.Status.SUCCEEDED:
            if self.finished_at is None:
                errors["finished_at"] = "A succeeded import needs a finish timestamp."
            if self.error_message:
                errors["error_message"] = (
                    "A succeeded import cannot carry an error message."
                )
        elif self.status == self.Status.FAILED:
            if self.finished_at is None:
                errors["finished_at"] = "A failed import needs a finish timestamp."
            if not (self.error_message or "").strip():
                errors["error_message"] = "A failed import needs an error message."
        if (
            self.finished_at is not None
            and self.started_at is not None
            and self.finished_at < self.started_at
        ):
            errors["finished_at"] = "Finish timestamp cannot precede start timestamp."
        if not isinstance(self.extraction_specification, dict):
            errors["extraction_specification"] = (
                "Extraction specification must be a JSON object."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self._state.adding:
                self._meta.get_field("source").clean(self.source_id, self)
                self._capture_source_configuration()
                self.full_clean()
            else:
                self._validate_against_persisted_row()
                self.full_clean()
            super().save(*args, **kwargs)

    def _capture_source_configuration(self):
        persisted_source = GeoDatasetSource.objects.get(pk=self.source_id)
        self.bibliography_source_id = persisted_source.bibliography_source_id
        self.source_configuration = {
            "connector_type": persisted_source.connector_type,
            "endpoint_url": persisted_source.endpoint_url,
            "feature_type": persisted_source.feature_type,
            "bibliography_source_id": persisted_source.bibliography_source_id,
            "license_url": persisted_source.license_url,
            "attribution": persisted_source.attribution,
        }

    def _validate_against_persisted_row(self):
        persisted = type(self).objects.select_for_update().get(pk=self.pk)
        if persisted.status in self.TERMINAL_STATUSES:
            locked_fields = (*self.PROVENANCE_FIELDS, *self.STATE_FIELDS)
            message = "A finished import run is immutable."
        else:
            locked_fields = self.PROVENANCE_FIELDS
            message = "Import run provenance is frozen once recorded."
        errors = {
            field: message
            for field in locked_fields
            if getattr(persisted, field) != getattr(self, field)
        }
        if errors:
            raise ValidationError(errors)


class GeoDatasetSnapshot(models.Model):
    """Links a GeoDataset to the successful import run that produced it.

    The source identity is derived through the import run; snapshot links are
    immutable so the historical provenance chain stays intact.
    """

    LINK_FIELDS = ("dataset_id", "import_run_id")

    dataset = models.OneToOneField(
        GeoDataset, on_delete=models.PROTECT, related_name="external_snapshot"
    )
    import_run = models.OneToOneField(
        GeoDatasetImportRun, on_delete=models.PROTECT, related_name="snapshot"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.dataset_id} via run {self.import_run_id}"

    def clean(self):
        super().clean()
        errors = {}
        if self.import_run_id is not None:
            persisted_run = GeoDatasetImportRun.objects.filter(
                pk=self.import_run_id
            ).first()
            if (
                persisted_run is not None
                and persisted_run.status != GeoDatasetImportRun.Status.SUCCEEDED
            ):
                errors["import_run"] = (
                    "A snapshot can only link a succeeded import run."
                )
        if self.dataset_id is not None:
            dataset = GeoDataset.objects.filter(pk=self.dataset_id).first()
            if dataset is not None:
                runtime_error = self._dataset_runtime_error(dataset)
                if runtime_error:
                    errors["dataset"] = runtime_error
        if errors:
            raise ValidationError(errors)

    @staticmethod
    def _dataset_runtime_error(dataset):
        from maps.runtime_adapters import (
            LocalRelationDatasetRuntimeAdapter,
            get_dataset_runtime_adapter,
        )

        try:
            adapter = get_dataset_runtime_adapter(dataset)
        except ImproperlyConfigured as error:
            return f"Dataset runtime is not a valid local relation: {error}"
        if not isinstance(adapter, LocalRelationDatasetRuntimeAdapter):
            return "Snapshots require a local_relation dataset runtime."
        return None

    def save(self, *args, **kwargs):
        with transaction.atomic():
            persisted = None
            if not self._state.adding:
                persisted = type(self).objects.select_for_update().get(pk=self.pk)
            _lock_geodataset_rows(
                {self.dataset_id, getattr(persisted, "dataset_id", None)}
            )
            if persisted is not None:
                self._validate_links_unchanged(persisted)
            self.full_clean()
            super().save(*args, **kwargs)

    def _validate_links_unchanged(self, persisted=None):
        if persisted is None:
            persisted = type(self).objects.select_for_update().get(pk=self.pk)
        errors = {
            field: "Snapshot links are frozen once recorded."
            for field in self.LINK_FIELDS
            if getattr(persisted, field) != getattr(self, field)
        }
        if errors:
            raise ValidationError(errors)


class RegionProperty(PropertyBase):
    """
    Maps-owned quantitative property definition for regional attributes.
    """

    allowed_units = models.ManyToManyField(
        Unit,
        blank=True,
        help_text="Units that are acceptable for this property.",
    )

    class Meta(PropertyBase.Meta):
        verbose_name_plural = "region properties"

    def __str__(self):
        if not self.pk:
            return self.name
        unit_labels = ", ".join(u.name for u in self.allowed_units.all())
        if unit_labels:
            return f"{self.name} [{unit_labels}]"
        return self.name


class CategoricalAttribute(NamedUserCreatedObject):
    def __str__(self):
        return self.name


class RegionAttributeValue(NumericMeasurementMixin, NamedUserCreatedObject):
    """
    Numeric regional measurement for the maps domain.
    """

    measurement_property_field = "property"
    measurement_value_field = "value"

    region = models.ForeignKey(Region, on_delete=models.PROTECT)
    property = models.ForeignKey(RegionProperty, on_delete=models.PROTECT)
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT, blank=True, null=True)
    sources = models.ManyToManyField(
        Source,
        blank=True,
        help_text="Sources or references for this property value.",
    )
    date = models.DateField(blank=True, null=True)
    value = models.FloatField(default=0.0)
    standard_deviation = models.FloatField(default=0.0, blank=True, null=True)

    def assign_default_unit(self):
        if self.unit_id is not None:
            return self.unit

        property_obj = getattr(self, "property", None)
        if property_obj is None:
            return None

        unit = property_obj.allowed_units.first()
        if unit is not None:
            self.unit = unit
        return self.unit

    def save(self, *args, **kwargs):
        self.assign_default_unit()
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse("region-detail", args=[self.region.pk])


class RegionAttributeTextValue(NamedUserCreatedObject):
    """
    Categorical regional value kept separate from numeric measurement storage.
    """

    region = models.ForeignKey(Region, on_delete=models.PROTECT)
    categorical_attribute = models.ForeignKey(
        CategoricalAttribute, on_delete=models.PROTECT
    )
    date = models.DateField(blank=True, null=True)
    value = models.CharField(max_length=511)


def region_for_point(geom):
    """
    Return the finest region covering ``geom`` (boundary included): a LAU
    region when one covers the point, otherwise the deepest NUTS level in the
    default vintage. Ties on shared borders resolve to the lowest pk.
    Returns None when no loaded region covers the point.
    """
    if geom is None:
        return None
    lau = (
        LauRegion.objects.filter(borders__geom__covers=geom)
        .order_by("-year", "pk")
        .first()
    )
    if lau is not None:
        return lau
    return (
        NutsRegion.objects.in_vintage()
        .filter(borders__geom__covers=geom)
        .order_by("-levl_code", "pk")
        .first()
    )
