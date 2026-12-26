from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.generic import View

from distributions.models import Timestep
from materials.models import MaterialComponent
from utils.object_management.permissions import filter_queryset_for_user
from utils.object_management.policy import decide
from utils.object_management.services import content_mutation
from utils.object_management.views import (
    PrivateObjectFilterView,
    PublishedObjectFilterView,
    UserCreatedObjectAutocompleteView,
    UserCreatedObjectCreateView,
    UserCreatedObjectDetailView,
    UserCreatedObjectModalDeleteView,
    UserCreatedObjectUpdateView,
)

from .filters import (
    FactorLookupTableFilterSet,
    InventoryFactorFilterSet,
    StreamTemplateFilterSet,
    TemporalProfileFilterSet,
)
from .forms import (
    FactorLookupTableForm,
    InventoryFactorForm,
    StreamTemplateForm,
    TemporalProfileForm,
)
from .models import (
    FactorLookupEntry,
    FactorLookupTable,
    InventoryFactor,
    InventoryStream,
    Scenario,
    StreamTemplate,
    TemporalProfile,
    TemporalProfileShare,
)
from .views import ScenarioEditPermissionMixin


def _parse_float(raw, field_label, required=True):
    if raw in (None, ""):
        if required:
            raise ValueError(f"{field_label} is required.")
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{field_label} must be a number.") from None


# ----------- InventoryFactor (Factor Library) ------------------------------------------------------------------------


class PublishedInventoryFactorFilterView(PublishedObjectFilterView):
    model = InventoryFactor
    filterset_class = InventoryFactorFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class PrivateInventoryFactorFilterView(PrivateObjectFilterView):
    model = InventoryFactor
    filterset_class = InventoryFactorFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class InventoryFactorDetailView(UserCreatedObjectDetailView):
    model = InventoryFactor


class InventoryFactorCreateView(UserCreatedObjectCreateView):
    model = InventoryFactor
    form_class = InventoryFactorForm


class InventoryFactorUpdateView(UserCreatedObjectUpdateView):
    model = InventoryFactor
    form_class = InventoryFactorForm


class InventoryFactorModalDeleteView(UserCreatedObjectModalDeleteView):
    model = InventoryFactor


class InventoryFactorAutocompleteView(UserCreatedObjectAutocompleteView):
    model = InventoryFactor


# ----------- FactorLookupTable ---------------------------------------------------------------------------------------


class PublishedFactorLookupTableFilterView(PublishedObjectFilterView):
    model = FactorLookupTable
    filterset_class = FactorLookupTableFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class PrivateFactorLookupTableFilterView(PrivateObjectFilterView):
    model = FactorLookupTable
    filterset_class = FactorLookupTableFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class FactorLookupTableDetailView(UserCreatedObjectDetailView):
    model = FactorLookupTable

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["entries"] = self.object.entries.select_related(
            "timestep", "component"
        ).all()
        if self.object.temporal_distribution_id:
            context["available_timesteps"] = Timestep.objects.filter(
                distribution_id=self.object.temporal_distribution_id
            ).order_by("pk")
        else:
            context["available_timesteps"] = Timestep.objects.none()
        context["available_components"] = filter_queryset_for_user(
            MaterialComponent.objects.all(), self.request.user
        ).order_by("name")
        return context


class FactorLookupTableCreateView(UserCreatedObjectCreateView):
    model = FactorLookupTable
    form_class = FactorLookupTableForm


class FactorLookupTableUpdateView(UserCreatedObjectUpdateView):
    model = FactorLookupTable
    form_class = FactorLookupTableForm


class FactorLookupTableModalDeleteView(UserCreatedObjectModalDeleteView):
    model = FactorLookupTable


class FactorLookupTableAutocompleteView(UserCreatedObjectAutocompleteView):
    model = FactorLookupTable


class FactorLookupTableAddEntryView(LoginRequiredMixin, UserPassesTestMixin, View):
    table = None

    def test_func(self):
        self.table = get_object_or_404(FactorLookupTable, pk=self.kwargs["pk"])
        return decide(self.request.user, "edit", self.table).allowed

    def post(self, request, *args, **kwargs):
        table = self.table or get_object_or_404(FactorLookupTable, pk=kwargs["pk"])
        key_cols = list(table.key_columns or [])
        raw_keys = request.POST.get("key_values", "")
        parts = [p.strip() for p in raw_keys.split(",")]
        if len(parts) != len(key_cols) or any(not p for p in parts):
            return HttpResponseBadRequest(
                f"Provide {len(key_cols)} comma-separated key value(s) for {', '.join(key_cols)}."
            )
        try:
            value = _parse_float(request.POST.get("value"), "Value", required=True)
            std = _parse_float(
                request.POST.get("standard_deviation"),
                "Standard deviation",
                required=False,
            )
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))

        timestep = None
        raw_ts = request.POST.get("timestep")
        if raw_ts:
            if not table.temporal_distribution_id:
                return HttpResponseBadRequest(
                    "Set a temporal distribution on the table before adding timestep entries."
                )
            timestep = get_object_or_404(
                Timestep, pk=raw_ts, distribution_id=table.temporal_distribution_id
            )

        component = None
        raw_comp = request.POST.get("component")
        if raw_comp:
            component = get_object_or_404(
                filter_queryset_for_user(MaterialComponent.objects.all(), request.user),
                pk=raw_comp,
            )

        with content_mutation(request.user, table, action="edit") as locked_table:
            FactorLookupEntry.objects.create(
                table=locked_table,
                key=dict(zip(key_cols, parts, strict=True)),
                timestep=timestep,
                component=component,
                value=value,
                standard_deviation=std,
            )
        return redirect("factorlookuptable-detail", pk=table.pk)


class FactorLookupTableRemoveEntryView(LoginRequiredMixin, UserPassesTestMixin, View):
    table = None

    def test_func(self):
        self.table = get_object_or_404(FactorLookupTable, pk=self.kwargs["pk"])
        return decide(self.request.user, "edit", self.table).allowed

    def post(self, request, *args, **kwargs):
        table = self.table or get_object_or_404(FactorLookupTable, pk=kwargs["pk"])
        entry = get_object_or_404(FactorLookupEntry, pk=kwargs["entry_pk"], table=table)
        with content_mutation(request.user, table, action="edit"):
            entry.delete()
        return redirect("factorlookuptable-detail", pk=table.pk)


# ----------- TemporalProfile -----------------------------------------------------------------------------------------


class PublishedTemporalProfileFilterView(PublishedObjectFilterView):
    model = TemporalProfile
    filterset_class = TemporalProfileFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class PrivateTemporalProfileFilterView(PrivateObjectFilterView):
    model = TemporalProfile
    filterset_class = TemporalProfileFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class TemporalProfileDetailView(UserCreatedObjectDetailView):
    model = TemporalProfile

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["shares"] = self.object.shares.select_related("timestep").all()
        context["available_timesteps"] = Timestep.objects.filter(
            distribution_id=self.object.temporal_distribution_id
        ).order_by("pk")
        return context


class TemporalProfileCreateView(UserCreatedObjectCreateView):
    model = TemporalProfile
    form_class = TemporalProfileForm


class TemporalProfileUpdateView(UserCreatedObjectUpdateView):
    model = TemporalProfile
    form_class = TemporalProfileForm


class TemporalProfileModalDeleteView(UserCreatedObjectModalDeleteView):
    model = TemporalProfile


class TemporalProfileAutocompleteView(UserCreatedObjectAutocompleteView):
    model = TemporalProfile


class TemporalProfileAddShareView(LoginRequiredMixin, UserPassesTestMixin, View):
    profile = None

    def test_func(self):
        self.profile = get_object_or_404(TemporalProfile, pk=self.kwargs["pk"])
        return decide(self.request.user, "edit", self.profile).allowed

    def post(self, request, *args, **kwargs):
        profile = self.profile or get_object_or_404(TemporalProfile, pk=kwargs["pk"])
        timestep = get_object_or_404(
            Timestep,
            pk=request.POST.get("timestep"),
            distribution_id=profile.temporal_distribution_id,
        )
        try:
            share = _parse_float(request.POST.get("share"), "Share", required=True)
            std = _parse_float(
                request.POST.get("standard_deviation"),
                "Standard deviation",
                required=False,
            )
        except ValueError as exc:
            return HttpResponseBadRequest(str(exc))

        try:
            TemporalProfileShare(
                profile=profile,
                timestep=timestep,
                share=share,
                standard_deviation=std,
            ).full_clean(validate_unique=False, validate_constraints=False)
        except ValidationError as exc:
            return HttpResponseBadRequest(" ".join(exc.messages))

        with content_mutation(request.user, profile, action="edit") as locked_profile:
            TemporalProfileShare.objects.update_or_create(
                profile=locked_profile,
                timestep=timestep,
                defaults={"share": share, "standard_deviation": std},
            )
        return redirect("temporalprofile-detail", pk=profile.pk)


class TemporalProfileRemoveShareView(LoginRequiredMixin, UserPassesTestMixin, View):
    profile = None

    def test_func(self):
        self.profile = get_object_or_404(TemporalProfile, pk=self.kwargs["pk"])
        return decide(self.request.user, "edit", self.profile).allowed

    def post(self, request, *args, **kwargs):
        profile = self.profile or get_object_or_404(TemporalProfile, pk=kwargs["pk"])
        share = get_object_or_404(
            TemporalProfileShare, pk=kwargs["share_pk"], profile=profile
        )
        with content_mutation(request.user, profile, action="edit"):
            share.delete()
        return redirect("temporalprofile-detail", pk=profile.pk)


# ----------- StreamTemplate ------------------------------------------------------------------------------------------


class PublishedStreamTemplateFilterView(PublishedObjectFilterView):
    model = StreamTemplate
    filterset_class = StreamTemplateFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class PrivateStreamTemplateFilterView(PrivateObjectFilterView):
    model = StreamTemplate
    filterset_class = StreamTemplateFilterSet
    explorer_url = reverse_lazy("inventories-explorer")


class StreamTemplateDetailView(UserCreatedObjectDetailView):
    model = StreamTemplate

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        factors = list(
            self.object.factors.select_related(
                "library_factor",
                "lookup_table",
                "material_property_value",
                "component_measurement",
            ).all()
        )
        for factor in factors:
            ref = (
                factor.library_factor
                or factor.lookup_table
                or factor.material_property_value
                or factor.component_measurement
            )
            factor.reference_visible = (
                ref is None or decide(self.request.user, "read", ref).allowed
            )
        context["factors"] = factors
        context["filters"] = self.object.filters.all()
        context["temporal_profile_visible"] = (
            self.object.temporal_profile is not None
            and decide(self.request.user, "read", self.object.temporal_profile).allowed
        )
        context["geodataset_visible"] = (
            self.object.geodataset is not None
            and decide(self.request.user, "read", self.object.geodataset).allowed
        )
        return context


class StreamTemplateUpdateView(UserCreatedObjectUpdateView):
    model = StreamTemplate
    form_class = StreamTemplateForm


class StreamTemplateModalDeleteView(UserCreatedObjectModalDeleteView):
    model = StreamTemplate


class StreamTemplateAutocompleteView(UserCreatedObjectAutocompleteView):
    model = StreamTemplate


class ScenarioSaveStreamAsTemplateView(
    LoginRequiredMixin, ScenarioEditPermissionMixin, UserPassesTestMixin, View
):
    def test_func(self):
        return (
            super().test_func()
            and decide(self.request.user, "create", StreamTemplate).allowed
        )

    def post(self, request, *args, **kwargs):
        scenario = get_object_or_404(Scenario, pk=kwargs["scenario_pk"])
        stream = get_object_or_404(
            InventoryStream, pk=kwargs["stream_pk"], scenario=scenario
        )
        name = (
            request.POST.get("name") or f"{stream.material.name} ({stream.label})"
        ).strip()
        description = (request.POST.get("description") or "").strip()
        template = stream.save_as_template(
            owner=request.user,
            name=name[:255],
            description=description,
        )
        return redirect("streamtemplate-detail", pk=template.pk)


def _user_can_read_template_references(user, template):
    """Verify the user has read access to every referenced object on a template."""
    referenced = [
        template.material,
        template.geodataset,
        template.sample_series,
        template.composition_group,
        template.temporal_profile,
    ]
    for factor in template.factors.select_related(
        "library_factor",
        "lookup_table",
        "material_property_value",
        "component_measurement",
    ):
        referenced.extend(
            [
                factor.library_factor,
                factor.lookup_table,
                factor.material_property_value,
                factor.component_measurement,
            ]
        )
    for obj in referenced:
        if obj is not None and not decide(user, "read", obj).allowed:
            return False
    return True


class ScenarioInstantiateTemplateView(
    LoginRequiredMixin, ScenarioEditPermissionMixin, UserPassesTestMixin, View
):
    def post(self, request, *args, **kwargs):
        scenario = get_object_or_404(Scenario, pk=kwargs["scenario_pk"])
        visible_templates = filter_queryset_for_user(
            StreamTemplate.objects.select_related(
                "material",
                "geodataset",
                "sample_series",
                "composition_group",
                "temporal_profile",
            ),
            request.user,
        )
        try:
            template = visible_templates.get(pk=request.POST.get("template"))
        except (StreamTemplate.DoesNotExist, ValueError, TypeError):
            raise Http404 from None
        if not _user_can_read_template_references(request.user, template):
            return HttpResponseForbidden(
                "You do not have access to all datasets or factors referenced by this template."
            )
        if (
            template.geodataset_id
            and not scenario.compatible_geodatasets()
            .filter(pk=template.geodataset_id)
            .exists()
        ):
            return HttpResponseBadRequest(
                "The template's geodataset does not cover the scenario region."
            )
        with content_mutation(request.user, scenario, action="edit") as locked_scenario:
            template.instantiate(locked_scenario)
        return redirect("scenario-detail", pk=scenario.pk)
