"""Database models for the processes module.

The first version of the :mod:`processes` app mirrored the mock templates with
just enough structure to display demo content.  The models in this module now
move beyond that baseline by introducing reusable entities that can capture
real-world process data:

* processes are organised by categories and descriptive metadata
* structured operating parameters are stored in :class:`ProcessOperatingParameter`
  records so editors can capture ranges for temperature, pressure, residence
  time, yield and custom metrics – each with explicit units
* material flows expose richer annotations such as stage/stream labels and
  optional quantity data
* literature references link directly to bibliography :class:`Source` records,
  while call-to-action links and
  supporting resources provide validated URLs or uploads.

The models continue to lean on the object management helpers that are shared
across the project (:class:`~utils.object_management.models.NamedUserCreatedObject`,
``get_default_owner`` …) so that moderation and attribution behave consistently
with the rest of BRIT.
"""

from __future__ import annotations

from decimal import Decimal
from urllib.parse import urlparse

from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator
from django.db import models
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from bibliography.models import Author, Source
from materials.models import Material
from utils.object_management.models import NamedUserCreatedObject
from utils.object_management.review_warnings import (
    format_private_linked_objects_warning,
    visible_private_objects,
)
from utils.properties.models import Unit


def format_decimal_for_display(value):
    if value is None:
        return ""
    normalized = value.normalize()
    if normalized == normalized.to_integral():
        return str(normalized.quantize(Decimal("1")))
    return format(normalized, "f")


def validate_internal_or_external_url(value: str) -> None:
    """Validate that ``value`` is either an absolute URL or a root-relative path."""

    if not value:
        return

    candidate = value.strip()
    parsed = urlparse(candidate)
    if parsed.scheme in {"http", "https"} and parsed.netloc:
        return
    if (
        not parsed.scheme
        and candidate.startswith("/")
        and not candidate.startswith("//")
        and " " not in candidate
    ):
        return
    raise ValidationError(
        _("Provide either an absolute http(s) URL or a root-relative path."),
    )


class AppPermission(models.Model):
    """Model that defines app specific permissions for processes."""

    class Meta:
        managed = False
        default_permissions = ()
        permissions = [
            ("access_app_feature", "Can access the app feature"),
        ]


class ProcessCategory(NamedUserCreatedObject):
    """High level grouping for processes (e.g. *Thermochemical*)."""

    url_format = "processes:{name_lower}-{action}{suffix}"
    supplementary_document = models.FileField(
        upload_to="processes/category_supplementary_documents/",
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=["pdf"])],
        help_text="Optional supplementary PDF document with combined information for related processes.",
    )

    class Meta:
        verbose_name = "Process category"
        verbose_name_plural = "Process categories"
        permissions = [
            ("can_moderate_processcategory", "Can moderate process categories"),
        ]

    @property
    def supplementary_document_download_url(self):
        return reverse(
            "processes:processcategory-supplementary-document", kwargs={"pk": self.pk}
        )


class Process(NamedUserCreatedObject):
    """Describes a process or process technology."""

    url_format = "processes:{name_lower}-{action}{suffix}"

    categories = models.ManyToManyField(
        ProcessCategory,
        blank=True,
        related_name="processes",
        help_text="High level categories such as thermochemical or biochemical.",
    )
    short_description = models.CharField(
        max_length=512,
        blank=True,
        help_text="One sentence summary used in cards and list views.",
    )
    authors = models.ManyToManyField(
        Author,
        blank=True,
        through="ProcessAuthor",
        related_name="processes",
        help_text="People who contributed to the process content.",
    )
    mechanism = models.CharField(
        max_length=255,
        blank=True,
        help_text="Dominant conversion mechanism (e.g. fermentation, pyrolysis).",
    )
    process_technology = models.TextField(
        blank=True,
        help_text="Technology description, equipment, and process conditions.",
    )
    materials = models.ManyToManyField(
        Material,
        through="ProcessMaterial",
        related_name="processes",
        blank=True,
    )
    sources = models.ManyToManyField(
        Source,
        blank=True,
        through="ProcessSource",
        related_name="processes",
        help_text="Bibliography sources used by this process.",
    )
    image = models.ImageField(
        upload_to="processes/process_images/",
        blank=True,
        null=True,
        help_text="Optional illustrative image for cards or detail views.",
    )
    image_alt_text = models.CharField(
        max_length=255,
        blank=True,
        verbose_name="image alt text",
        help_text="Accessible description of the image.",
    )
    image_caption = models.CharField(
        max_length=255,
        blank=True,
        help_text="Caption displayed with the image.",
    )
    image_rights_notice = models.CharField(
        max_length=255,
        blank=True,
        help_text="Copyright, license, or attribution notice for the image.",
    )
    supplementary_document = models.FileField(
        upload_to="processes/supplementary_documents/",
        blank=True,
        null=True,
        validators=[FileExtensionValidator(allowed_extensions=["pdf"])],
        help_text="Optional supplementary PDF document, such as a process flow sheet.",
    )

    class Meta:
        ordering = ["name", "id"]
        permissions = [
            ("can_moderate_process", "Can moderate processes"),
        ]
        verbose_name_plural = "Processes"

    @property
    def supplementary_document_download_url(self):
        return reverse(
            "processes:process-supplementary-document", kwargs={"pk": self.pk}
        )

    def _material_links_for_role(self, role: ProcessMaterial.Role):
        """Return prefetched material links for ``role`` if available."""

        links = None
        cache = getattr(self, "_prefetched_objects_cache", None)
        if cache and "process_materials" in cache:
            links = [link for link in cache["process_materials"] if link.role == role]
        if links is None:
            links = list(
                self.process_materials.select_related("material")
                .filter(role=role)
                .order_by("order", "id")
            )
        return links

    @property
    def input_materials(self):
        """Return material instances used as inputs."""

        return [
            link.material
            for link in self._material_links_for_role(ProcessMaterial.Role.INPUT)
        ]

    @property
    def output_materials(self):
        """Return material instances produced by the process."""

        return [
            link.material
            for link in self._material_links_for_role(ProcessMaterial.Role.OUTPUT)
        ]

    def operating_parameters_for(self, parameter: ProcessOperatingParameter.Parameter):
        """Convenience helper returning parameters of a specific type."""

        return self.operating_parameters.filter(parameter=parameter).order_by(
            "order", "id"
        )

    def ordered_authors(self):
        return self.process_authors.order_by(
            "position", "author_id", "id"
        ).select_related("author")

    def authors_ordered(self):
        return [process_author.author for process_author in self.ordered_authors()]

    def ordered_corresponding_authors(self):
        return self.ordered_authors().filter(is_corresponding=True)

    def corresponding_authors_ordered(self):
        return [
            process_author.author
            for process_author in self.ordered_corresponding_authors()
        ]

    def ordered_sources(self):
        return self.process_sources.order_by("order", "id").select_related("source")

    def sources_ordered(self):
        return [process_source.source for process_source in self.ordered_sources()]

    def get_submit_review_warning(self, user):
        private_authors = visible_private_objects(user, self.authors_ordered())
        private_sources = visible_private_objects(user, self.sources_ordered())
        linked_materials = self.input_materials + self.output_materials
        private_materials = visible_private_objects(user, linked_materials)
        return format_private_linked_objects_warning(
            [
                (private_authors, "author", "authors"),
                (private_sources, "source", "sources"),
                (private_materials, "material", "materials"),
            ]
        )


class ProcessAuthor(models.Model):
    """Ordered author/contributor assignment for a process."""

    process = models.ForeignKey(
        Process,
        on_delete=models.CASCADE,
        related_name="process_authors",
    )
    author = models.ForeignKey(
        Author,
        on_delete=models.PROTECT,
        related_name="process_author_links",
    )
    position = models.PositiveIntegerField(default=1)
    is_corresponding = models.BooleanField(
        default=False,
        verbose_name="corresponding author",
        help_text="Responsible contact whose contact data is shown publicly.",
    )

    class Meta:
        ordering = ["position", "author_id", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["process", "author"],
                name="processes_processauthor_unique_author",
            ),
        ]

    def __str__(self):
        return f"{self.process}: {self.author}"


class ProcessSource(models.Model):
    """Bibliography source assignment for a process."""

    process = models.ForeignKey(
        Process,
        on_delete=models.CASCADE,
        related_name="process_sources",
    )
    source = models.ForeignKey(
        Source,
        on_delete=models.PROTECT,
        related_name="process_source_links",
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["process", "source"],
                name="processes_processsource_unique_source",
            ),
        ]

    def __str__(self):
        return f"{self.process}: {self.source}"


class ProcessMaterial(models.Model):
    """Through model describing the role of a material in a process."""

    class Role(models.TextChoices):
        INPUT = "input", _("Input")
        OUTPUT = "output", _("Output")

    process = models.ForeignKey(
        Process,
        on_delete=models.CASCADE,
        related_name="process_materials",
    )
    material = models.ForeignKey(
        Material,
        on_delete=models.PROTECT,
        related_name="process_materials",
    )
    role = models.CharField(max_length=10, choices=Role.choices)
    order = models.PositiveIntegerField(
        default=0,
        help_text="Optional order for display purposes.",
    )
    stage = models.CharField(
        max_length=128,
        blank=True,
        help_text="Stage of the process where this material is relevant (e.g. preprocessing).",
    )
    stream_label = models.CharField(
        max_length=128,
        blank=True,
        help_text="Optional label to distinguish parallel streams for the same material.",
    )
    quantity_value = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        blank=True,
        null=True,
        help_text="Representative quantity for the material (e.g. 2.5).",
    )
    quantity_unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        help_text="Unit describing the quantity when provided.",
    )
    notes = models.TextField(
        blank=True,
        help_text="Additional context such as required pre-treatment or quality specs.",
    )
    optional = models.BooleanField(
        default=False,
        help_text="Flag inputs/outputs that are optional rather than mandatory.",
    )

    class Meta:
        ordering = ["role", "order", "id"]
        indexes = [
            models.Index(fields=["process", "role", "order"]),
        ]

    def __str__(self):
        return f"{self.material} ({self.get_role_display()})"

    def get_quantity_value_display(self):
        return format_decimal_for_display(self.quantity_value)

    def clean(self):
        super().clean()
        if self.quantity_value is not None and self.quantity_unit is None:
            raise ValidationError(
                {"quantity_unit": _("Select a unit for the provided quantity value.")}
            )
        if self.quantity_unit and self.quantity_value is None:
            raise ValidationError(
                {
                    "quantity_value": _(
                        "Provide a quantity value when a unit is selected."
                    )
                }
            )


class ProcessOperatingParameter(models.Model):
    """Structured representation of operating windows and performance metrics."""

    class Parameter(models.TextChoices):
        TEMPERATURE = "temperature", _("Temperature")
        PRESSURE = "pressure", _("Pressure")
        RESIDENCE_TIME = "residence_time", _("Residence time")
        THROUGHPUT = "throughput", _("Throughput")
        ENERGY_DEMAND = "energy_demand", _("Specific energy demand")
        YIELD = "yield", _("Yield")
        PH = "ph", _("pH")
        CUSTOM = "custom", _("Custom")

    process = models.ForeignKey(
        Process,
        on_delete=models.CASCADE,
        related_name="operating_parameters",
    )
    parameter = models.CharField(
        max_length=32,
        choices=Parameter.choices,
        help_text="Type of operating parameter (e.g. temperature, yield).",
    )
    name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Override label for the parameter (used for custom entries).",
    )
    unit = models.ForeignKey(
        Unit,
        on_delete=models.PROTECT,
        blank=True,
        null=True,
        help_text="Unit describing the parameter values.",
    )
    value_min = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        blank=True,
        null=True,
        help_text="Lower bound for the operating window.",
    )
    value_max = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        blank=True,
        null=True,
        help_text="Upper bound for the operating window.",
    )
    nominal_value = models.DecimalField(
        max_digits=12,
        decimal_places=4,
        blank=True,
        null=True,
        help_text="Single representative value when no range is required.",
    )
    basis = models.CharField(
        max_length=100,
        blank=True,
        help_text="Basis or conditions for the measurement (e.g. wet basis).",
    )
    notes = models.TextField(blank=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        indexes = [
            models.Index(fields=["process", "parameter", "order"]),
        ]

    def __str__(self):
        label = self.name or self.get_parameter_display()
        return f"{label} ({self.process})"

    def get_value_min_display(self):
        return format_decimal_for_display(self.value_min)

    def get_value_max_display(self):
        return format_decimal_for_display(self.value_max)

    def get_nominal_value_display(self):
        return format_decimal_for_display(self.nominal_value)

    def get_value_range_display(self):
        if self.value_min is not None and self.value_max is not None:
            return f"{self.get_value_min_display()} – {self.get_value_max_display()}"
        if self.value_min is not None:
            return f"at least {self.get_value_min_display()}"
        if self.value_max is not None:
            return f"at most {self.get_value_max_display()}"
        return ""

    def clean(self):
        super().clean()
        errors = {}
        if self.parameter == self.Parameter.CUSTOM and not self.name:
            errors["name"] = _("Provide a name for custom operating parameters.")
        if (
            self.value_min is not None
            and self.value_max is not None
            and self.value_min > self.value_max
        ):
            errors["value_min"] = _(
                "Minimum value must be less than or equal to the maximum."
            )
        if (
            self.nominal_value is None
            and self.value_min is None
            and self.value_max is None
        ):
            errors["nominal_value"] = _(
                "Provide at least one value for the operating parameter."
            )
        if self.parameter == self.Parameter.YIELD:
            for field_name in ("value_min", "value_max", "nominal_value"):
                value = getattr(self, field_name)
                if value is not None and not (0 <= value <= 100):
                    errors[field_name] = _("Yield values must be between 0 and 100%.")
        if errors:
            raise ValidationError(errors)


class ProcessLink(models.Model):
    """Call-to-action link displayed on process detail cards."""

    process = models.ForeignKey(
        Process,
        on_delete=models.CASCADE,
        related_name="links",
    )
    label = models.CharField(max_length=255)
    url = models.CharField(
        max_length=1023,
        validators=[validate_internal_or_external_url],
        help_text="Relative or absolute URL to navigate to.",
    )
    open_in_new_tab = models.BooleanField(
        default=False,
        help_text="Open the link in a new browser tab/window.",
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.label


class ProcessInfoResource(models.Model):
    """Supplementary material such as info charts linked to a process."""

    class ResourceType(models.TextChoices):
        INTERNAL = "internal", _("Internal page")
        DOCUMENT = "document", _("Document upload")
        EXTERNAL = "external", _("External link")

    process = models.ForeignKey(
        Process,
        on_delete=models.CASCADE,
        related_name="info_resources",
    )
    title = models.CharField(max_length=255)
    resource_type = models.CharField(
        max_length=20,
        choices=ResourceType.choices,
        default=ResourceType.EXTERNAL,
    )
    description = models.TextField(blank=True)
    url = models.CharField(
        max_length=1023,
        blank=True,
        validators=[validate_internal_or_external_url],
        help_text="Target URL for internal or external resources.",
    )
    document = models.FileField(
        upload_to="processes/info_resources/",
        blank=True,
        null=True,
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def clean(self):
        super().clean()
        errors = {}
        cleaned_url = (self.url or "").strip()
        if self.resource_type == self.ResourceType.DOCUMENT:
            if not self.document:
                errors["document"] = _("Upload a document for document resources.")
            if cleaned_url:
                errors["url"] = _(
                    "Remove the URL when uploading a document-based resource."
                )
        else:
            if not cleaned_url:
                errors["url"] = _("Provide a URL for the selected resource type.")
            else:
                parsed = urlparse(cleaned_url)
                if self.resource_type == self.ResourceType.INTERNAL and parsed.scheme:
                    errors["url"] = _(
                        "Internal resources must use a root-relative URL (starting with '/')."
                    )
                if (
                    self.resource_type == self.ResourceType.EXTERNAL
                    and not parsed.scheme
                ):
                    errors["url"] = _(
                        "External resources must use an absolute http(s) URL."
                    )
        if errors:
            raise ValidationError(errors)

    @property
    def document_download_url(self):
        return reverse(
            "processes:process-info-resource-document",
            kwargs={"pk": self.process_id, "resource_pk": self.pk},
        )

    @property
    def target_url(self):
        """Return the URL that should be used in templates."""

        if self.resource_type == self.ResourceType.DOCUMENT:
            return self.document_download_url
        return self.url

    def __str__(self):
        return self.title
