from django import forms
from django.contrib import admin, messages
from django.contrib.gis.admin import GISModelAdmin
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils.html import format_html, format_html_join

from utils.object_management.admin import (
    PolicyAdminMixin,
    PolicyOwnedInlineMixin,
)
from utils.object_management.services import perform_transition

from .models import (
    Catchment,
    CatchmentRevision,
    CategoricalAttribute,
    GeoDataset,
    GeoDatasetColumnPolicy,
    GeoDatasetImportRun,
    GeoDatasetRuntimeConfiguration,
    GeoDatasetSnapshot,
    GeoDatasetSource,
    Location,
    MapConfiguration,
    MapLayerConfiguration,
    MapLayerStyle,
    ModelMapConfiguration,
    Region,
    RegionAttributeTextValue,
    RegionAttributeValue,
    RegionBoundary,
    RegionProperty,
)
from .runtime_adapters import get_dataset_runtime_adapter


class GeoDatasetRuntimeInlineFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        # The parent form can allow blank links based on the stored runtime.
        # Check the submitted inline before dropping that runtime.
        dataset = self.instance
        if None not in (
            dataset.data_content_type_id,
            dataset.data_object_id,
            dataset.map_configuration_id,
        ):
            return
        for form in self.initial_forms:
            if form.cleaned_data.get("DELETE") or (
                "backend_type" in form.changed_data
                and form.instance.backend_type != "local_relation"
            ):
                raise ValidationError(
                    "Provide the legacy dataset links (content type, object ID and "
                    "map configuration) before removing or switching the local relation."
                )


class GeoDatasetRuntimeConfigurationInline(PolicyOwnedInlineMixin, admin.StackedInline):
    model = GeoDatasetRuntimeConfiguration
    formset = GeoDatasetRuntimeInlineFormSet
    extra = 0
    max_num = 1
    policy_administrator_only = True

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if (
            obj is not None
            and GeoDatasetSnapshot.objects.filter(dataset_id=obj.pk).exists()
        ):
            readonly_fields.extend(
                field
                for field in GeoDatasetRuntimeConfiguration.IDENTITY_FIELDS
                if field != "dataset" and field not in readonly_fields
            )
        return readonly_fields

    def has_delete_permission(self, request, obj=None):
        if (
            obj is not None
            and GeoDatasetSnapshot.objects.filter(dataset_id=obj.pk).exists()
        ):
            return False
        return super().has_delete_permission(request, obj)


class GeoDatasetColumnPolicyInline(PolicyOwnedInlineMixin, admin.TabularInline):
    model = GeoDatasetColumnPolicy
    extra = 0
    policy_administrator_only = True


@admin.register(RegionProperty)
class RegionPropertyModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    search_fields = ("name",)
    filter_horizontal = ("allowed_units",)


@admin.register(CategoricalAttribute)
class CategoricalAttributeModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    search_fields = ("name",)


@admin.register(Catchment)
class CatchmentModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    autocomplete_fields = ("region", "parent_region", "parent")
    search_fields = ("name",)


@admin.register(CatchmentRevision)
class CatchmentRevisionModelAdmin(PolicyAdminMixin, GISModelAdmin):
    actions = ("submit_selected_for_review",)
    list_display = (
        "name",
        "catchment",
        "effective_from",
        "effective_to",
        "change_reason",
        "publication_status",
    )
    list_filter = ("publication_status", "change_reason")
    search_fields = ("name", "catchment__name", "description")
    autocomplete_fields = ("catchment", "members", "sources")
    filter_horizontal = ("predecessors",)
    readonly_fields = (
        "geom_hash",
        "publication_status",
        "submitted_at",
        "approved_at",
        "approved_by",
    )

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.publication_status in obj.IMMUTABLE_STATUSES:
            readonly_fields.extend(
                field
                for field in (
                    "catchment",
                    "effective_from",
                    "effective_to",
                    "geom",
                    "members",
                )
                if field not in readonly_fields
            )
        return readonly_fields

    @admin.action(description="Submit selected revisions for review")
    def submit_selected_for_review(self, request, queryset):
        completed = 0
        for revision in queryset.order_by("effective_from", "pk"):
            try:
                perform_transition(request.user, revision, "submit")
            except PermissionDenied as error:
                self.message_user(
                    request,
                    f"{revision}: {error}",
                    level=messages.ERROR,
                )
            except ValidationError as error:
                self.message_user(
                    request,
                    f"{revision}: {'; '.join(error.messages)}",
                    level=messages.ERROR,
                )
            else:
                completed += 1
        if completed:
            self.message_user(
                request,
                f"Updated {completed} catchment revision(s).",
                level=messages.SUCCESS,
            )


@admin.register(RegionBoundary)
class RegionBoundaryModelAdmin(PolicyAdminMixin, GISModelAdmin):
    actions = ("submit_selected_for_review",)
    list_display = (
        "name",
        "region",
        "is_dissolution",
        "valid_from",
        "valid_to",
        "publication_status",
    )
    list_filter = ("publication_status",)
    search_fields = ("name", "region__name", "description")
    autocomplete_fields = ("region", "sources")
    filter_horizontal = ("predecessors",)
    readonly_fields = (
        "publication_status",
        "submitted_at",
        "approved_at",
        "approved_by",
    )

    @admin.action(description="Submit selected boundaries for review")
    def submit_selected_for_review(self, request, queryset):
        completed = 0
        for boundary in queryset.order_by("valid_from", "pk"):
            try:
                perform_transition(request.user, boundary, "submit")
            except PermissionDenied as error:
                self.message_user(
                    request,
                    f"{boundary}: {error}",
                    level=messages.ERROR,
                )
            except ValidationError as error:
                self.message_user(
                    request,
                    f"{boundary}: {'; '.join(error.messages)}",
                    level=messages.ERROR,
                )
            else:
                completed += 1
        if completed:
            self.message_user(
                request,
                f"Updated {completed} region boundary/boundaries.",
                level=messages.SUCCESS,
            )


class GeoDatasetAdminForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            return
        runtime = self.instance.get_runtime_configuration()
        if not runtime or runtime.backend_type != "local_relation":
            return

        # Imported points use the runtime relation and can lack all three
        # legacy links. Preserve required validation for existing links.
        for name in ("data_content_type", "data_object_id", "map_configuration"):
            if name in self.fields and self.initial.get(name) is None:
                self.fields[name].required = False

    def clean(self):
        cleaned = super().clean()
        if "data_content_type" in cleaned and "data_object_id" in cleaned:
            content_type = cleaned["data_content_type"]
            object_id = cleaned["data_object_id"]
            if content_type is None and object_id is not None:
                self.add_error(
                    "data_content_type", "Select a content type for this object ID."
                )
            elif content_type is not None and object_id is None:
                self.add_error(
                    "data_object_id", "Enter an object ID for this content type."
                )
        return cleaned


@admin.register(GeoDataset)
class GeoDatasetModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    form = GeoDatasetAdminForm
    autocomplete_fields = ("region",)
    list_display = ("name", "model_name", "region")
    readonly_fields = ("relation_column_review",)
    search_fields = ("name", "model_name", "region__name")
    inlines = (GeoDatasetRuntimeConfigurationInline, GeoDatasetColumnPolicyInline)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if (
            obj is not None
            and "model_name" not in readonly_fields
            and (
                obj.has_unregistered_model_name
                or GeoDatasetSnapshot.objects.filter(dataset_id=obj.pk).exists()
            )
        ):
            readonly_fields.append("model_name")
        return readonly_fields

    @admin.display(description="Local relation column review")
    def relation_column_review(self, obj):
        if not obj or not obj.pk:
            return "-"
        runtime_configuration = obj.get_runtime_configuration()
        if (
            not runtime_configuration
            or runtime_configuration.backend_type != "local_relation"
        ):
            return "Only available for local relation datasets."
        try:
            columns = get_dataset_runtime_adapter(obj).get_relation_columns()
        except Exception as exc:
            return format_html("Introspection failed: {}", exc)
        if not columns:
            return "No columns found."
        return format_html(
            "<table><thead><tr><th>Column</th><th>Type</th><th>Flags</th></tr></thead>"
            "<tbody>{}</tbody></table>",
            format_html_join(
                "",
                "<tr><td>{}</td><td>{}</td><td>{}</td></tr>",
                (
                    (
                        column["name"],
                        column["data_type"],
                        ", ".join(
                            flag
                            for flag, enabled in [
                                ("primary key", column["is_primary_key"]),
                                ("geometry", column["is_geometry"]),
                                ("label", column["is_label"]),
                                ("configured", column["is_configured"]),
                                ("visible", column["is_visible"]),
                                ("filterable", column["is_filterable"]),
                                ("searchable", column["is_searchable"]),
                                ("exportable", column["is_exportable"]),
                            ]
                            if enabled
                        )
                        or "-",
                    )
                    for column in columns
                ),
            ),
        )


@admin.register(GeoDatasetRuntimeConfiguration)
class GeoDatasetRuntimeConfigurationAdmin(PolicyAdminMixin, admin.ModelAdmin):
    policy_administrator_only = True
    autocomplete_fields = ("dataset",)
    list_display = (
        "dataset",
        "backend_type",
        "runtime_model_name",
        "schema_name",
        "relation_name",
    )
    search_fields = (
        "dataset__name",
        "runtime_model_name",
        "schema_name",
        "relation_name",
    )

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if (
            obj is not None
            and GeoDatasetSnapshot.objects.filter(dataset_id=obj.dataset_id).exists()
        ):
            readonly_fields.extend(
                field
                for field in GeoDatasetRuntimeConfiguration.IDENTITY_FIELDS
                if field not in readonly_fields
            )
        return readonly_fields

    def has_delete_permission(self, request, obj=None):
        if (
            obj is not None
            and GeoDatasetSnapshot.objects.filter(dataset_id=obj.dataset_id).exists()
        ):
            return False
        return super().has_delete_permission(request, obj)


@admin.register(GeoDatasetColumnPolicy)
class GeoDatasetColumnPolicyAdmin(PolicyAdminMixin, admin.ModelAdmin):
    policy_administrator_only = True
    autocomplete_fields = ("dataset",)
    list_display = (
        "dataset",
        "column_name",
        "is_visible",
        "is_filterable",
        "is_searchable",
        "is_exportable",
    )
    search_fields = ("dataset__name", "column_name", "display_label")


@admin.register(Location)
class LocationModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    search_fields = ("name",)


@admin.register(MapLayerStyle)
class LayerStyleModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    search_fields = ("name",)


@admin.register(MapLayerConfiguration)
class LayerModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    autocomplete_fields = ("style",)
    search_fields = ("name",)


@admin.register(MapConfiguration)
class MapConfigurationModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    autocomplete_fields = ("layers",)
    search_fields = ("name",)


@admin.register(ModelMapConfiguration)
class ModelMapConfigurationModelAdmin(admin.ModelAdmin):
    autocomplete_fields = ("map_config",)  # TODO autocomplete for model_name


@admin.register(GeoDatasetSource)
class GeoDatasetSourceAdmin(admin.ModelAdmin):
    autocomplete_fields = ("bibliography_source",)
    list_display = ("name", "slug", "connector_type", "is_enabled")
    list_filter = ("connector_type", "is_enabled")
    search_fields = ("name", "slug", "endpoint_url", "feature_type")


@admin.register(GeoDatasetImportRun)
class GeoDatasetImportRunAdmin(admin.ModelAdmin):
    autocomplete_fields = ("source",)
    list_display = ("source", "status", "started_at", "finished_at")
    list_filter = ("status",)
    readonly_fields = ("source_configuration",)
    search_fields = ("source__name", "source__slug")

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if obj is None:
            return readonly_fields
        readonly_fields.extend(
            field
            for field in (
                "source",
                "bibliography_source",
                "source_configuration",
                "extraction_specification",
                "started_at",
            )
            if field not in readonly_fields
        )
        if obj.status in (
            GeoDatasetImportRun.Status.SUCCEEDED,
            GeoDatasetImportRun.Status.FAILED,
        ):
            readonly_fields.extend(
                field
                for field in ("status", "finished_at", "error_message")
                if field not in readonly_fields
            )
        return readonly_fields

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(GeoDatasetSnapshot)
class GeoDatasetSnapshotAdmin(admin.ModelAdmin):
    autocomplete_fields = ("dataset", "import_run")
    list_display = ("dataset", "import_run", "created_at")
    readonly_fields = ("created_at",)
    search_fields = ("dataset__name", "import_run__source__name")

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            readonly_fields.extend(
                field
                for field in ("dataset", "import_run")
                if field not in readonly_fields
            )
        return readonly_fields

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Region)
class RegionModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    autocomplete_fields = ("composed_of",)
    raw_id_fields = ("borders",)
    search_fields = ("name",)


@admin.register(RegionAttributeValue)
class RegionAttributeValueModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    autocomplete_fields = ("region", "property", "unit", "sources")


@admin.register(RegionAttributeTextValue)
class RegionAttributeTextValueModelAdmin(PolicyAdminMixin, admin.ModelAdmin):
    autocomplete_fields = ("region", "categorical_attribute")
